"""Getting an online episode ready before the click (TODO 135, Decision 49).

ani-cli does its work, then starts the player. Here the player it starts is
a small script that waits for the click and only then runs the real mpv, so
ani-cli still starts mpv with its own referrer, subtitles and link, and the
hub never sees any of them (Decisions 1 and 12). The flags that depend on
the click (resume point, socket) reach mpv through the go file.

Two places (Decision 140): NEXT for the episode a page or the player expects
next, POINT for the one the mouse rests on, so pointing at an episode doesn't
throw the expected one away. A click takes the run that fits and ends the
other. A third place, KEPT, holds the player of an episode that was closed
before its end (Decision 141). Nothing here reaches the site unless settings.site_ok() allows it,
checked again at the click.

A run that ends by itself frees its place, and its caller hears why
(on_fail): an outdated link is renewed there, before the click.

Started ahead (TODO 214): a run made for one of the places also starts mpv the
moment ani-cli hands it the episode, paused and without a picture, reading
only a little ahead (ahead.lua). Opening the stream was most of the wait
after the click; the click now only shows the picture, over mpv's socket.
The player's Sub/Dub switch keeps the plain wait (spawn without `ahead`)."""

import json
import shutil
import subprocess
import threading
import time
import uuid

from . import anicli, settings, system
from .config import config, SKIP_CREDITS_LUA


# ani-cli picks how to run its player by the path: it has to contain "mpv"
# and must not contain "flatpak" (see usable()).
WAIT_SH = r"""#!/bin/sh
# Written by Anime Hub (hub.py), regenerated on demand, edits are lost.
[ -e "$HUB_ANICLI_GO.stop" ] && exit 0
: >"$HUB_ANICLI_GO.ready" 2>/dev/null
# Started ahead: mpv runs now with go.ahead's flags, paused and hidden, and the
# click shows it. "started" comes before the second look at the go file, so a
# click either finds it (and shows mpv) or left a go file this sees (below).
if [ -e "$HUB_ANICLI_GO.ahead" ] && [ ! -e "$HUB_ANICLI_GO" ]; then
    : >"$HUB_ANICLI_GO.started" 2>/dev/null
    if [ ! -e "$HUB_ANICLI_GO" ]; then
        orig=$#
        while IFS= read -r flag || [ -n "$flag" ]; do
            set -- "$@" "$flag"
        done <"$HUB_ANICLI_GO.ahead"
        while [ "$orig" -gt 0 ]; do
            a=$1; shift
            set -- "$@" "$a"
            orig=$((orig - 1))
        done
        exec "$HUB_ANICLI_MPV" "$@"
    fi
fi
n=0
while [ ! -e "$HUB_ANICLI_GO" ]; do
    n=$((n + 1))
    [ "$n" -gt "$HUB_ANICLI_WAIT" ] && exit 0
    [ -e "$HUB_ANICLI_GO.stop" ] && exit 0
    [ -d "${HUB_ANICLI_GO%/*}" ] || exit 0
    sleep 0.1
done
orig=$#
while IFS= read -r flag || [ -n "$flag" ]; do
    set -- "$@" "$flag"
done <"$HUB_ANICLI_GO"
while [ "$orig" -gt 0 ]; do
    a=$1; shift
    set -- "$@" "$a"
    orig=$((orig - 1))
done
exec "$HUB_ANICLI_MPV" "$@"
"""
AHEAD_LUA = r"""-- Written by Anime Hub (hub.py), regenerated on demand, edits are lost.
-- A prepared run's mpv, started before the click (TODO 214): paused, and its
-- picture goes nowhere (vo=null) until the click, so the stream is open and
-- the start already read when the click shows it. Until then it reads only a
-- little ahead. The click ("animehub-ahead-show") gives the user's own video
-- output and reading back, then plays: picture and sound start together.
-- Nobody clicked: it ends by itself.
local utils = require "mp.utils"
local o = { dir = "", ttl = 960, ahead = 30 }
require("mp.options").read_options(o, "animehub-ahead")
local keep, done = {}, false
for _, k in ipairs({ "cache-secs", "demuxer-readahead-secs" }) do
    keep[k] = mp.get_property_native(k)
    mp.set_property_native(k, o.ahead)
end
local vo = mp.get_property_native("vo")
mp.set_property("vo", "null")
local born = mp.get_time()
local watch = mp.add_periodic_timer(2, function()
    if (o.dir ~= "" and (not utils.file_info(o.dir) or utils.file_info(o.dir .. "/go.stop")))
            or mp.get_time() - born > o.ttl then
        mp.command("quit")
    end
end)
local function show()
    if done then return end
    done = true
    watch:kill()
    mp.set_property_native("vo", vo)
    for k, v in pairs(keep) do mp.set_property_native(k, v) end
    mp.set_property_native("pause", false)
end
mp.register_script_message("animehub-ahead-show", show)
mp.observe_property("pause", "bool", function(_, paused)
    if paused == false then show() end -- unpaused some other way: the same
end)
"""

# A site's link doesn't last for ever, and the end of an episode can be a
# long way off from 80 %. A link that died anyway falls back to a normal start.
TTL = 15 * 60
POINT_TTL = 4 * 60  # pointed at and not clicked: a waiting mpv holds ~450 MB
KEPT_TTL = 5 * 60  # an episode closed midway, with all it had loaded
MEMORY_LOW = 1536 * 1024 ** 2  # less free than this: nothing waits hidden
PAGE_DELAY = 0.5  # opening a show and leaving at once prepares nothing
FAILED_WAIT = 3 * 60  # pages are read often: a run that failed isn't tried again at once
AHEAD = 30  # seconds of the episode mpv may read before the click (his mpv.conf reads all of it)
SHARP = "--script-opts-append=animehub_sharp-mode="  # player.sharp_args
SHOW_WAIT = 10  # a click while mpv is still starting: how long the click waits for its socket

_lock = threading.Lock()
_sweep_lock = threading.Lock()


class Place:
    """Room for one prepared run: the run, the key asked for and not started
    yet, and the two timers."""

    def __init__(self, ttl):
        self.ttl = ttl
        self.slot = self.want = self.timer = self.expiry = None

    def taken(self):
        return self.slot is not None or self.want is not None

    def clear(self):
        """Empty it (under _lock); hands back the run to end, if any."""
        slot, self.slot, self.want = self.slot, None, None
        for t in (self.timer, self.expiry):
            if t:
                t.cancel()
        self.timer = self.expiry = None
        return slot


NEXT, POINT, KEPT = Place(TTL), Place(POINT_TTL), Place(KEPT_TTL)
PLACES = (NEXT, POINT, KEPT)
_failed = {}  # key -> when its run failed
_swept = False  # folders a hub that quit left behind


def wait_script():
    """ani-cli's player setting for a prepared run, or None when ani-cli
    can't be given one (it splits this on whitespace)."""
    return player_script("anicli-mpv-wait.sh", WAIT_SH)


def hub_file(name, body):
    """A file the hub writes for its tools (written when it changed)."""
    path = config.DATA / name
    script = body.encode()
    try:
        current = path.read_bytes()
    except OSError:
        current = None
    if current != script:
        config.DATA.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(script)
        tmp.chmod(0o755)
        system.replace(tmp, path)
    return path


def player_script(name, body):
    """A hub script ani-cli runs as its player (written when it changed),
    as ani-cli's player setting; None when ani-cli can't be given it. The
    name must contain "mpv" (ani-cli's mpv branch passes the referrer)."""
    path = hub_file(name, body)
    spelled = system.space_free_path(path)
    if not spelled or "flatpak" in spelled:
        return None
    return system.shell_path(spelled)


def end(slot):
    """End a prepared run nobody will use. The stop file comes first: on
    Windows a process that is just starting can slip past taskkill, and the
    wait script then ends by itself."""
    try:
        (slot["dir"] / "go.stop").touch()
    except OSError:
        pass
    if slot.get("ahead") is not None and (slot.get("kept") or (slot["dir"] / "go.started").exists()):
        # An mpv that started ahead quits first: the user's own scripts end what
        # they started (thumbfast's helper player outlives a kill).
        try:
            _ipc(slot["sock"], ["quit"])
            slot["proc"].wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
    anicli.stop_process_group(slot["proc"], system.SIGKILL)
    try:
        slot["proc"].wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    anicli.anicli_release(slot["proc"])
    sock = slot.get("sock")
    if sock:
        for p in (system.ipc_eof(sock), system.ipc_played(sock), system.ipc_tried(sock),
                  system.ipc_kept(sock), system.ipc_opened(sock), system.ipc_shown(sock)):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    clean(slot)


def clean(slot):
    """Remove a run's folder. Windows refuses while the ending run still
    holds its log open, so the rest happens in the background; never in the
    way of a click. A folder that outlasts this goes at the next start.
    A failed removal still takes the stop file with it, and a wait script
    that missed it would hold the log for good: it goes back every time."""
    folder = slot["dir"]

    def stay_stopped():
        try:
            (folder / "go.stop").touch()
        except OSError:
            pass

    def sweep():
        for _ in range(50):
            time.sleep(0.1)
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                return
            stay_stopped()

    shutil.rmtree(folder, ignore_errors=True)
    if folder.exists():
        stay_stopped()
        threading.Thread(target=sweep, daemon=True).start()


def discard():
    with _lock:
        slots = [p.clear() for p in PLACES]
    for slot in slots:
        if slot:
            end(slot)


def _expire(place, slot):
    with _lock:
        if place.slot is not slot:
            return
        place.clear()
    end(slot)


def spawn(key, link, token, mode, sock, mpv_env, ahead=None):
    """Start a prepared run and hand it back, without taking a place:
    the player's Sub/Dub switch (TODO 153) gets the other language ready
    while the episode keeps playing. None when it can't be. `ahead`: the
    flags the click would give mpv now; mpv then starts as soon as it can,
    paused and hidden (TODO 214). Its ani-cli may use answers the site gave
    a moment ago (anicli.kept_env)."""
    global _swept
    exe, script = system.find_program("mpv"), wait_script()
    if not exe or not script:
        return None
    with _sweep_lock:
        if not _swept:
            _swept = True
            shutil.rmtree(config.DATA / "prepared", ignore_errors=True)
        folder = config.DATA / "prepared" / uuid.uuid4().hex
        folder.mkdir(parents=True)
    if ahead is not None:
        hidden = ["--pause", "--force-window=no", f"--script={hub_file('anicli-mpv-ahead.lua', AHEAD_LUA)}",
                  f"--script-opts-append=animehub-ahead-dir={folder}",
                  f"--script-opts-append=animehub-ahead-ttl={TTL + 60}",
                  f"--script-opts-append=animehub-ahead-ahead={AHEAD}"]
        (folder / "go.ahead").write_bytes("".join(f + "\n" for f in [*ahead, *hidden]).encode())
    use_fallback = anicli.can_fallback() and SKIP_CREDITS_LUA.exists() and bool(system.space_free_path(SKIP_CREDITS_LUA))
    extra = anicli.fallback_env(sock) if use_fallback else {}
    env = anicli.anicli_env(link, ANI_CLI_PLAYER=script, ANI_CLI_MODE=mode, ANI_CLI_LOG="0",
                            HUB_ANICLI_GO=system.shell_path(folder / "go"), HUB_ANICLI_MPV=system.shell_path(exe),
                            HUB_ANICLI_WAIT=(TTL + 60) * 10, **mpv_env, **extra, **anicli.kept_env())
    err = folder / "stderr.log"
    try:
        run_flag = "--no-detach" if use_fallback else "--exit-after-play"
        with open(err, "ab") as f:
            proc = anicli.anicli_spawn([run_flag, "-e", token, link["query"]], env, subprocess.DEVNULL, f)
    except (OSError, anicli.AniCliError):
        shutil.rmtree(folder, ignore_errors=True)
        return None
    return {"key": key, "proc": proc, "dir": folder, "err": err, "sock": sock, "ts": time.time(),
            "ahead": None if ahead is None else list(ahead)}


def adopt(proc, sock, err, offset):
    """A session that started the normal way, as a run that can wait (keep)."""
    folder = config.DATA / "prepared" / uuid.uuid4().hex
    try:
        folder.mkdir(parents=True)
    except OSError:
        return None
    return {"proc": proc, "dir": folder, "err": err, "offset": offset, "sock": sock, "shared_log": True}


def ready(slot):
    """ani-cli has the episode's link and waits for the go: its player
    script has started."""
    return (slot["dir"] / "go.ready").exists()


def _memory_low():
    free = system.memory_free()
    return free is not None and free < MEMORY_LOW


def _put(place, slot, on_fail=None):
    """Put a waiting run in its (empty) place, under _lock."""
    place.slot = slot
    place.expiry = threading.Timer(place.ttl, _expire, (place, slot))
    place.expiry.daemon = True
    place.expiry.start()
    threading.Thread(target=_mind, args=(place, slot, on_fail), daemon=True).start()


def keep(slot):
    """An episode closed before its end: its player hid (keep-ready.lua) and
    waits here with all it had loaded. False when it can't stay: the caller
    ends it."""
    if _memory_low() or not settings.site_ok():
        return False
    try:
        if _ipc(slot["sock"], ["script-message", "anime-hub-kept", str(KEPT_TTL + 30)])[0]:
            return False
    except OSError:
        return False
    system.ipc_kept(slot["sock"]).unlink(missing_ok=True)  # it said so once; its next session starts clean
    with _lock:
        old = KEPT.clear()
        _put(KEPT, slot)
    if old:
        end(old)
    return True


def _spawn(place, key, link, token, mode, sock, mpv_env, ahead=None, on_fail=None):
    slot = spawn(key, link, token, mode, sock, mpv_env, ahead)
    if slot:
        _put(place, slot, on_fail)


def _mind(place, slot, on_fail):
    """A run that ends while it still waits for its click: free the place, so
    it can be prepared again, and say why it ended. Memory running low ends
    it too."""
    while True:
        try:
            slot["proc"].wait(timeout=15)
            break
        except subprocess.TimeoutExpired:
            if place.slot is not slot:
                return
            if _memory_low():
                _expire(place, slot)
                return
    with _lock:
        if place.slot is not slot:
            return  # clicked, replaced or expired
        place.clear()
        now = time.time()
        for k in [k for k, ts in _failed.items() if now - ts > FAILED_WAIT]:
            del _failed[k]
        if not slot.get("kept"):
            _failed[slot["key"]] = now
    if slot.get("kept"):
        end(slot)
        return
    try:
        text = slot["err"].read_text(errors="replace")
    except OSError:
        text = ""
    end(slot)
    anicli.forget_kept()
    if on_fail:
        on_fail(text)


def _fire(place, key, args):
    with _lock:
        if place.want != key:
            return
        place.want = place.timer = None
        if not settings.site_ok() or _memory_low():
            return
        old = place.clear()
        _spawn(place, key, *args)
    if old:
        end(old)


def request(key, link, token, mode, sock, mpv_env, delay=0.0, ahead=None, place=NEXT, on_fail=None):
    """Prepare this episode, in place of whatever `place` held. Asking for
    the same one again does nothing: pages are read often. `ahead`: see
    spawn. `on_fail` gets ani-cli's words when the run ends by itself.
    Android has no mpv to prepare (Decision 88): the phone player asks when
    played."""
    if system.ANDROID:
        return
    with _lock:
        if any(key == p.want or (p.slot and p.slot["key"] == key) for p in PLACES):
            return
        if time.time() - _failed.get(key, 0) < FAILED_WAIT:
            return
        if place.timer:
            place.timer.cancel()
        place.want = key
        place.timer = threading.Timer(delay, _fire, (place, key, (link, token, mode, sock, mpv_env, ahead, on_fail)))
        place.timer.daemon = True
        place.timer.start()


def take(key):
    """The click: the prepared run for this episode, or None. Anything else
    that is prepared ends here, but not an episode closed a moment ago. A
    run that isn't done yet still counts: it is ahead of a new one, and mpv
    starts the moment it gets there."""
    fits, rest = None, []
    with _lock:
        for p in PLACES:
            if p is KEPT and p.slot and p.slot["key"] != key:
                continue
            slot = p.clear()
            if slot is None:
                continue
            if (fits is None and slot["key"] == key and slot["proc"].poll() is None
                    and time.time() - slot["ts"] < TTL and settings.site_ok()):
                fits = slot
            else:
                rest.append(slot)
    # What nobody will use goes in the background when there is something to
    # show: ending an mpv takes up to a second.
    if fits and rest:
        threading.Thread(target=lambda: [end(slot) for slot in rest], daemon=True).start()
    else:
        for slot in rest:
            end(slot)
    return fits


def drop(key):
    """This episode plays now: a run asked for meanwhile has no use."""
    with _lock:
        slots = [p.clear() for p in PLACES if p.want == key or (p.slot and p.slot["key"] == key)]
    for slot in slots:
        if slot:
            end(slot)


def go(slot, flags):
    """Let a prepared run start mpv with these flags. False when it can't
    (the caller ends it and starts the episode afresh). A run whose mpv
    started ahead is shown instead; it must have the click's flags but for
    where it starts and the volume."""
    ahead = slot.get("ahead")
    if slot.get("kept"):
        return same_settings(flags, ahead) and show(slot, flags)
    if ahead is not None and _but_start(flags) != _but_start(ahead):
        return False  # a setting changed since: mpv can't take it any more
    tmp = slot["dir"] / "go.tmp"
    try:
        tmp.write_bytes("".join(f + "\n" for f in flags).encode())
        system.replace(tmp, slot["dir"] / "go")
    except OSError:
        return False
    if ahead is None or not (slot["dir"] / "go.started").exists():
        return True  # mpv isn't running yet: the wait script finds the go file
    return show(slot, flags)


def show(slot, flags):
    """The click for an mpv that started ahead: where it starts, then
    AHEAD_LUA shows the picture and plays. Waits for its socket while mpv
    is still starting."""
    sock, end = slot["sock"], time.time() + SHOW_WAIT
    while True:
        try:
            if system.ipc_ready(sock):
                start = _start(flags)
                kept = slot.get("kept")
                # A kept one is at its spot already (--start says it in whole seconds).
                moved = abs(start - slot["pos"]) > 2 if kept else start != _start(slot["ahead"])
                if moved and _ipc(sock, ["seek", start, "absolute"])[0]:
                    _ipc(sock, ["set_property", "start", "%.2f" % start])  # not open yet: it starts there
                volume = _volume(flags)
                if volume is not None and volume != _volume(slot["ahead"]):
                    _ipc(sock, ["set_property", "volume", volume])  # changed since it was prepared
                sharp = _sharp(flags)
                if sharp and (kept or sharp != _sharp(slot["ahead"])):  # the menu of a kept one can have changed it, too
                    _ipc(sock, ["script-message", "anime-hub-sharp", sharp])
                _ipc(sock, ["script-message", "anime-hub-back" if kept else "animehub-ahead-show"])
                _playing(sock)
                return True
        except OSError:
            pass
        if slot["proc"].poll() is not None or time.time() > end:
            return False
        time.sleep(0.02)


def _playing(sock, wait=1.5):
    """The script plays it; should it not have (its mpv runs no scripts), play here."""
    end = time.time() + wait
    while time.time() < end:
        if _ipc(sock, ["get_property", "pause"]) == (None, False):
            return
        time.sleep(0.05)
    _ipc(sock, ["set_property", "pause", False])


def _ipc(sock, command):
    """One command to mpv: (its error or None, its answer)."""
    buf = system.ipc_exchange(sock, (json.dumps({"command": command}) + "\n").encode(), 2.0)
    for line in buf.decode(errors="replace").splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if "error" in msg:
            return (None if msg["error"] == "success" else msg["error"]), msg.get("data")
    return None, None


def same_settings(a, b):
    """Whether two starts differ only in what the player itself changes (its
    volume, Easy-read, "Sharper video") and where they start."""
    own = ("--start=", "--volume=", SHARP, "--script-opts-append=animehub_easyread-on=", "--script-opts-append=animehub_easyread-anchors=")
    return [f for f in a if not f.startswith(own)] == [f for f in b if not f.startswith(own)]


def _sharp(flags):
    return next((f[len(SHARP):] for f in flags if f.startswith(SHARP)), None)


def _volume(flags):
    return next((float(f.split("=", 1)[1]) for f in flags if f.startswith("--volume=")), None)


def _but_start(flags):
    """What an mpv that runs already can't take any more."""
    return [f for f in flags if not f.startswith(("--start=", "--volume=", SHARP))]


def _start(flags):
    """--start in seconds (m:s or seconds), 0 without one."""
    for f in flags:
        if f.startswith("--start="):
            secs = 0.0
            for part in f.split("=", 1)[1].split(":"):
                secs = secs * 60 + float(part)
            return secs
    return 0.0
