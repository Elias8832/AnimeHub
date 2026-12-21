"""Discord status (Decision 126, opt-in): while an episode plays in mpv, the
Discord app on this computer shows "Watching <show>", the episode and the time
left to the user's friends.

Only the Discord app is spoken to, over its local socket (a named pipe on
Windows): each frame is a 4-byte opcode, a 4-byte length (little-endian) and
JSON. Discord drops the status by itself when the connection closes, so
switching off, quitting and a crash all clear it."""

import json
import os
import socket
import struct
import threading
import time
import uuid
from pathlib import Path

from . import anilist, database, franchise, peersync, player, settings, system, util

# AnimeHub's application at discord.com/developers: its name is what Discord
# writes after "Watching". Public by design, no secret. Without one the
# feature stays hidden. The variable is for testing with another one.
APP_ID = "1584703061153288214"

HANDSHAKE, FRAME, CLOSE, PING, PONG = range(5)
MAX_FRAME = 1 << 20      # a longer "length" is no Discord at the other end
TICK = 3                 # seconds between looks at the player
MIN_GAP = 4              # Discord takes 5 updates in 20 s
DRIFT = 6                # the end time moved this far: a seek, not the poll's own lag
PAUSE_CLEAR = 10 * 60    # paused this long: nobody is watching
IDLE_CLOSE = 15          # nothing playing this long (longer than the hop to the next episode)
RETRY = 15               # Discord not there, or AniList not answering: ask again after this
ANSWER = 5               # seconds Discord gets to answer
# Where Discord's sandboxed builds keep their socket, under the runtime dir.
SUBDIRS = ("", "app/com.discordapp.Discord", "app/com.discordapp.DiscordCanary", "app/dev.vencord.Vesktop",
           ".flatpak/com.discordapp.Discord/xdg-run", ".flatpak/dev.vencord.Vesktop/xdg-run",
           "snap.discord", "snap.discord-canary")


def app_id():
    return os.environ.get("ANIME_HUB_DISCORD_APP") or APP_ID


def available():
    """Whether this computer can have it at all (Android has no such socket)."""
    return bool(app_id()) and not system.ANDROID


def enabled():
    return available() and settings.automation_enabled("discord_status")


# ---------- the connection ----------

def addresses():
    """Every socket or pipe Discord may be listening on right now."""
    if system.WINDOWS:
        try:
            names = [n for n in os.listdir(system.PIPE_PREFIX) if n.startswith("discord-ipc-")]
        except OSError:
            names = ["discord-ipc-%d" % i for i in range(10)]
        return [system.PIPE_PREFIX + n for n in sorted(names)]
    out, seen = [], set()
    for base in [os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP")] + ["/tmp"]:
        if not base or base in seen:
            continue
        seen.add(base)
        for sub in SUBDIRS:
            for i in range(10):
                p = Path(base) / sub / ("discord-ipc-%d" % i)
                try:
                    # /tmp is everyone's: only a socket of this user's own is Discord's.
                    if p.is_socket() and p.stat().st_uid == os.getuid():
                        out.append(str(p))
                except OSError:
                    pass
    return out


class _Socket:
    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(ANSWER)
        try:
            self.s.connect(path)
        except OSError:
            self.s.close()
            raise

    def write(self, data):
        self.s.sendall(data)

    def read(self, n):
        return self.s.recv(n)

    def waiting(self):
        """Bytes (or the end) to read without blocking."""
        self.s.setblocking(False)
        try:
            return self.s.recv(1, socket.MSG_PEEK) is not None
        except BlockingIOError:
            return False
        finally:
            self.s.settimeout(ANSWER)

    def close(self):
        self.s.close()


class _Pipe:
    """A pipe read blocks with no timeout, and holds up writes and close on
    the same handle, so nothing is read before PeekNamedPipe says it's there."""

    def __init__(self, path):
        import ctypes
        import msvcrt
        from ctypes import wintypes
        self.f = open(path, "r+b", buffering=0)
        self.h = msvcrt.get_osfhandle(self.f.fileno())
        self.ctypes = ctypes
        self.peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
        self.peek.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
        self.peek.restype = wintypes.BOOL
        self.dword = wintypes.DWORD

    def write(self, data):
        view = memoryview(data)
        while view:
            view = view[self.f.write(view):]

    def _there(self):
        n = self.dword(0)
        if not self.peek(self.h, None, 0, None, self.ctypes.byref(n), None):
            raise ConnectionResetError("Discord closed the pipe")
        return n.value

    def waiting(self):
        return self._there() > 0

    def read(self, n):
        end = time.monotonic() + ANSWER
        while True:
            there = self._there()
            if there:
                return self.f.read(min(n, there))
            if time.monotonic() >= end:
                raise TimeoutError("Discord did not answer")
            time.sleep(0.02)

    def close(self):
        self.f.close()


class Refused(Exception):
    """Discord answered, and said no (a wrong application id, a bad field)."""


class Client:
    """One connection. Every failure is an OSError ("not there"), except
    Refused."""

    def __init__(self, path):
        self.t = (_Pipe if system.WINDOWS else _Socket)(path)
        try:
            self._send(HANDSHAKE, {"v": 1, "client_id": app_id()})
            self._answer(lambda m: m.get("evt") == "READY")
        except BaseException:
            self.close()
            raise

    def _send(self, op, obj):
        body = json.dumps(obj).encode()
        self.t.write(struct.pack("<II", op, len(body)) + body)

    def _bytes(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.t.read(n - len(buf))
            if not chunk:
                raise ConnectionResetError("Discord closed the connection")
            buf += chunk
        return buf

    def _frame(self):
        """The next message, or None for one that isn't an answer (a ping)."""
        op, n = struct.unpack("<II", self._bytes(8))
        if n > MAX_FRAME:
            raise ConnectionError("not Discord's protocol")
        try:
            msg = json.loads(self._bytes(n) or b"{}")
        except ValueError:
            raise ConnectionError("not Discord's protocol")
        msg = msg if isinstance(msg, dict) else {}
        if op == CLOSE:
            raise Refused(str(msg.get("message") or "connection closed"))
        if op == PING:
            self._send(PONG, msg)
        return msg if op == FRAME else None

    def _answer(self, fits):
        end = time.monotonic() + ANSWER
        while time.monotonic() < end:
            msg = self._frame()
            if msg and msg.get("evt") == "ERROR":
                raise Refused(str((msg.get("data") or {}).get("message") or "unknown error"))
            if msg and fits(msg):
                return msg
        raise TimeoutError("Discord did not answer")

    def show(self, activity):
        nonce = uuid.uuid4().hex
        self._send(FRAME, {"cmd": "SET_ACTIVITY", "args": {"pid": os.getpid(), "activity": activity}, "nonce": nonce})
        self._answer(lambda m: m.get("nonce") == nonce)

    def pump(self):
        """Answer pings, and notice (OSError) that Discord has quit."""
        while self.t.waiting():
            self._frame()

    def close(self):
        try:
            self.t.close()
        except OSError:
            pass


def connect():
    """The first Discord that answers, or None when none runs."""
    refused = None
    for path in addresses():
        try:
            return Client(path)
        except Refused as e:
            refused = e
        except OSError:
            continue
    if refused:
        raise refused
    return None


# ---------- what friends see ----------

_shows = {}  # episode id → (when it was worked out, what)


def _clip(text):
    """Discord wants 2 to 128 characters."""
    text = " ".join(str(text or "").split())
    return (text if len(text) <= 128 else text[:127] + "…").ljust(2, "\u200b") if text else ""


def _entry(mid):
    """{"title", "format", "episodes", "poster", "genres"} of an AniList entry,
    from what the hub already holds: AniList may be out of requests for a
    minute, and the user is watching now. It is asked only for what's missing."""
    lists = anilist.anilist_cache_stale() or {}
    e = next((x for x in lists.get("entries") or [] if x.get("id") == mid), None)
    if e and e.get("genres"):
        return e
    with database.db() as c:
        row = c.execute("SELECT data FROM media WHERE id=?", (mid,)).fetchone()
    m = (json.loads(row[0]) if row else None) or franchise.media_entry(mid)
    about = (database.cache_get_ts(anilist.about_key(mid)) or [None])[0] or anilist.media_about(mid)
    if not m or not about:
        return None
    t = m.get("title") or {}
    return {"title": t.get("english") or t.get("romaji"), "format": m.get("format"), "episodes": m.get("episodes"),
            "poster": (m.get("coverImage") or {}).get("extraLarge"), "genres": about["genres"]}


def show_of(ep_id):
    """What may be said about an episode: {"title", "episode", "cover"}, or
    {"hidden": why}. Only entries known to AniList are shown: a folder it
    doesn't know is named whatever the user called it. 18+ entries never are,
    and neither is one whose genres couldn't be read."""
    slot = peersync.slot_of(ep_id)
    if not slot:
        return {"hidden": "unmatched"}
    mid, _, n = slot.partition(":")
    try:
        m = _entry(int(mid))
    except Exception as e:
        util.log("discord: no AniList data for %s: %s" % (slot, e))
        return {"hidden": "unknown"}
    if not m:
        return {"hidden": "unknown"}
    if "Hentai" in m["genres"]:  # AniList's genre for its 18+ entries
        return {"hidden": "adult"}
    title = _clip(m.get("title"))
    if not title:
        return {"hidden": "unknown"}
    total = m.get("episodes")
    episode = "" if m.get("format") == "MOVIE" or total == 1 else (
        "Episode %s of %d" % (n, total) if total else "Episode %s" % n)
    cover = m.get("poster")
    return {"title": title, "episode": episode,
            "cover": cover if isinstance(cover, str) and cover.startswith("https://") and len(cover) <= 256 else None}


def _show(ep_id, now):
    hit = _shows.get(ep_id)
    if hit and (hit[1].get("hidden") not in ("unknown", "unmatched") or now - hit[0] < RETRY):
        return hit[1]
    out = show_of(ep_id)
    _shows.clear()  # only the playing episode matters
    _shows[ep_id] = (now, out)
    return out


def activity(show, entry, now):
    """Discord's activity for a playing session. type 3 = "Watching",
    status_display_type 2 = the member list names the show, not the app."""
    paused = bool(entry.get("paused"))
    out = {"type": 3, "status_display_type": 2, "details": show["title"], "instance": False}
    state = " · ".join(x for x in ("Paused" if paused else "", show["episode"]) if x)
    if state:
        out["state"] = state
    if show["cover"]:
        out["assets"] = {"large_image": show["cover"], "large_text": show["title"]}
    pos, dur = entry.get("position") or 0, entry.get("duration") or 0
    if not paused and dur > pos:
        speed = entry.get("speed") or 1
        out["timestamps"] = {"start": int(now - pos / speed), "end": int(now + (dur - pos) / speed)}
    return out


def _same(a, b):
    """Whether b says nothing new. The times move a little on every look."""
    if not a or not b:
        return a == b
    ta, tb = a.get("timestamps"), b.get("timestamps")
    if {k: v for k, v in a.items() if k != "timestamps"} != {k: v for k, v in b.items() if k != "timestamps"}:
        return False
    if not ta or not tb:
        return ta == tb
    return all(abs(ta[k] - tb[k]) <= DRIFT for k in ("start", "end"))


# ---------- the worker ----------

class Status:
    """Follows the player and tells Discord. step() is one look; the thread
    below only repeats it."""

    def __init__(self):
        self.client = None
        self.sent = None         # the activity Discord has
        self.sent_at = 0.0
        self.retry_at = 0.0
        self.trouble = "missing"  # why it waits for retry_at: "missing" or "refused"
        self.paused_at = None
        self.idle_at = None
        self.state, self.text = "idle", ""

    def drop(self):
        if self.client:
            self.client.close()
        self.client = self.sent = None

    def _wait(self, why, until):
        self.drop()
        self.state = self.trouble = why
        self.retry_at = until

    def _want(self, now):
        """The activity to show, None for none, or the one it has (while the
        next episode loads)."""
        with player._active_lock:
            entry = dict(next(iter(player._active.values()), None) or {})
        if not entry or entry.get("loading") or not entry.get("duration"):
            self.paused_at = None
            if self.idle_at is None:
                self.idle_at = now
            if self.sent and now - self.idle_at < IDLE_CLOSE:
                return self.sent
            self.state = "idle"
            return None
        self.idle_at = None
        self.state = "unknown"  # until AniList answers, if it has to be asked
        show = _show(entry["ep_id"], now)
        if show.get("hidden"):
            self.state = show["hidden"]
            return None
        if not entry.get("paused"):
            self.paused_at = None
        elif self.paused_at is None:
            self.paused_at = now
        elif now - self.paused_at >= PAUSE_CLEAR:
            self.state = "idle"
            return None
        self.state = "showing"
        self.text = " · ".join(x for x in (show["title"], show["episode"]) if x)
        return activity(show, entry, now)

    def step(self, now=None):
        now = time.time() if now is None else now
        want = self._want(now)
        try:
            if want is None:
                self.drop()  # Discord clears the status with the connection
                return
            if self.client:
                self.client.pump()
            elif now < self.retry_at:
                self.state = self.trouble
                return
            else:
                self.client = connect()
                if not self.client:
                    self._wait("missing", now + RETRY)
                    return
            if not _same(self.sent, want) and now - self.sent_at >= MIN_GAP:
                self.client.show(want)
                self.sent, self.sent_at = want, now
        except OSError:
            self._wait("missing", now + RETRY)
        except Refused as e:
            util.log("discord refused: %s" % e)
            self._wait("refused", now + 4 * RETRY)


_lock = threading.Lock()
_worker = {"thread": None, "stop": None, "status": None}


def _run(status, stop):
    while not stop.is_set():
        try:
            status.step()
        except Exception as e:  # never lets a bug end the thread for good
            util.log("discord status: %r" % e)
            status.drop()
        stop.wait(TICK)
    status.drop()


def refresh():
    """Start or stop to match the setting: at start, and when it's switched."""
    with _lock:
        on, running = enabled(), _worker["thread"] is not None
        if on and not running:
            status, stop = Status(), threading.Event()
            t = threading.Thread(target=_run, args=(status, stop), daemon=True)
            _worker.update(thread=t, stop=stop, status=status)
            t.start()
        elif running and not on:
            _worker["stop"].set()
            _worker.update(thread=None, stop=None, status=None)


def payload():
    """For Settings: {"ok": this computer can have it, "on", "state", "text"}."""
    on = enabled()
    status = _worker["status"]
    state = "off" if not on else status.state if status else "idle"
    if state == "idle" and not addresses():
        state = "missing"
    return {"ok": available(), "on": on, "state": state,
            "text": status.text if status and state == "showing" else ""}
