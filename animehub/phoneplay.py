"""Watching on the phone (Decision 71): the phone's own player, for files in
the library (step 1) and online episodes through the PC (step 2, below). The PC sends the file as it is (the phone's <video>
asks for pieces with HTTP Range, so jumping is instant) and the phone
reports where it is; resume, the watched rule, the completion popup, AniList
and auto-next are mpv's (player.py), so both players count the same way.

Only files the library knows are served: the request names an episode id,
never a path. Playing on the phone stops mpv on the PC unless Settings →
Phone remote allows both at once."""

import http.client
import ipaddress
import json
import mimetypes
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import uuid
from http.client import HTTPException
from urllib.parse import quote, urljoin, urlparse
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener, urlopen

from . import anicli, database, library, lengths, player, prepare, progress, settings, skips, streaming, subread, subtitles, system, util
from .config import config

# A phone player still counts as playing this long after its last report
# (it reports every few seconds while playing).
ALIVE = 30
_lock = threading.Lock()
# The one phone session: {"ep_id", "version", "show", "label", "started",
# "seen", "pc"} — "pc" = the mpv session it found (and stopped), so a later
# one is known to be new.
_session = {}
_play_gen = 0
_pending_online = {}  # gen -> ep_id for in-flight start_online captures (S4-5)


def both_allowed():
    return settings.automation_enabled("phone_play_both")


def file_of(ep_id, version=0):
    """(path, show, episode) of a library file, or None. Only files inside
    a configured library folder."""
    if not isinstance(ep_id, str) or ep_id.startswith("stream:"):
        return None
    s, ep = library.episode_by_id(ep_id)
    if not ep or not ep.get("rel") and not ep.get("files"):
        return None
    files = ep.get("files") or [{"path": ep["rel"]}]
    version = max(0, min(version or 0, len(files) - 1))
    path = library.abs_path(files[version]["path"])
    if path is None or not path.is_file():
        return None
    return path, s, ep


# Subtitles beside a file that a phone's <track> can read once made WebVTT.
SUB_EXTS = (".vtt", ".srt", ".ass", ".ssa")
SUB_MAX = 8 * 1024 * 1024


def file_subs(path):
    """Subtitle files beside a video that share its name (`E01.vtt`,
    `E01.en.srt`; ani-cli downloads save `E01.vtt`), sorted, plain name first."""
    stem = path.stem.lower()
    try:
        found = [p for p in path.parent.iterdir()
                 if p.is_file() and p.suffix.lower() in SUB_EXTS
                 and (p.stem.lower() == stem or p.stem.lower().startswith(stem + "."))]
    except OSError:
        return []
    return sorted(found, key=lambda p: (p.stem.lower() != stem, p.name.lower()))


def file_subtitle(ep_id, version, n):
    """Subtitle file n beside a library file, as WebVTT, or None."""
    hit = file_of(ep_id, version)
    subs = file_subs(hit[0]) if hit else []
    if not 0 <= n < len(subs):
        return None
    with open(subs[n], "rb") as f:
        return to_vtt(_sub_text(f.read(SUB_MAX)), subs[n].suffix)


def _sub_text(raw):
    """Subtitle bytes as text: UTF-8, UTF-16 or CP1252 (subtitles.py's
    rules), so an old Windows .srt reads cleanly too."""
    try:
        return subtitles.decode_subtitle_bytes(raw)
    except subtitles.SubtitleError:
        return bytes(raw or b"").decode("utf-8-sig", "replace")


def _phone_sub_tracks(ep_id, builtin_tracks):
    """Custom subtitles first (so the user's attached track is selected by
    default on phones too), followed by built-in file/stream subtitles."""
    custom = [{
        "url": f"/api/subtitles/{c['id']}/vtt",
        "label": c["label"],
        "lang": c.get("lang") or "en",
        "custom": True,
        "id": c["id"],
        "delay": float(c.get("delay") or 0.0),
    } for c in subtitles.for_episode(ep_id)]
    tracks = custom + list(builtin_tracks)
    return [t["url"] for t in tracks], tracks


def _pc_proc():
    with player._active_lock:
        a = next(iter(player._active.values()), None)
        return a.get("proc") if a else None


def _bump_gen(pending_ep=None):
    """Advance the phone-playback generation so any in-flight start_online
    capture from an earlier pick won't take over the session or stop mpv
    when it finishes late (S4-5)."""
    global _play_gen
    with _lock:
        _play_gen += 1
        gen = _play_gen
        _pending_online.clear()
        if pending_ep is not None:
            _pending_online[gen] = pending_ep
        return gen


def _begin(ep_id, version, show, label, expected_gen=None):
    """The phone takes over: mpv on the PC stops (unless both may play),
    and this is the phone's one session. Returns False if superseded by a
    newer phone play/cancel while an online capture was in flight."""
    with _lock:
        if expected_gen is not None and expected_gen != _play_gen:
            return False
    player.dismiss_next_prompt()
    with player._active_lock:
        a = next(iter(player._active.values()), None)
        pc, sock = (a.get("proc"), a.get("sock")) if a else (None, None)
    if pc and not both_allowed():
        if sock:
            # Like the remote's stop, but no auto-play of the next episode on the PC.
            player.control("stop_after", True)
            player.control("stop")
        else:
            # Still loading (ani-cli searching or switching mirrors): no player
            # to ask yet, so supersede it, or it opens later beside the phone.
            player.retire_session(pc)
            pc = None
    with _lock:
        if expected_gen is not None and expected_gen != _play_gen:
            return False
        _pending_online.pop(expected_gen, None)
        _session.clear()
        _session.update(ep_id=ep_id, version=version, show=show, label=label,
                        started=time.time(), seen=time.time(), pc=pc, percent=0)
    return True


def _start_at(ep_id, from_start, at):
    """Where the phone's player starts: `at` (a Sub/Dub switch picks up
    where it was), else the resume rule."""
    if isinstance(at, (int, float)) and not isinstance(at, bool) and at >= 0:
        return float(at)
    return player.resume_seconds(ep_id, from_start)


def start(ep_id, version=0, from_start=False, at=None):
    """The phone is about to play a file: what its player needs."""
    hit = file_of(ep_id, version)
    if not hit:
        return {"error": "This episode's file isn't on the PC."}
    path, s, ep = hit
    label = _label(s, ep, ep_id)
    gen = _bump_gen()
    _begin(ep_id, version, s["title"], label, expected_gen=gen)
    fsubs = file_subs(path)
    builtin = [{"url": f"/api/phone/filesub?id={_q(ep_id)}&v={int(version or 0)}&n={i}",
                "label": subtitles.guess_label_and_lang(p.name)[0],
                "lang": subtitles.guess_label_and_lang(p.name)[1] or "en",
                "custom": False, "delay": 0.0}
               for i, p in enumerate(fsubs)]
    sub_urls, sub_tracks = _phone_sub_tracks(ep_id, builtin)
    return {"ok": True, "id": ep_id, "src": f"/api/phone/video?id={_q(ep_id)}&v={int(version or 0)}",
            "type": mimetypes.guess_type(path.name)[0] or "video/mp4", "hls": False,
            "subs": sub_urls, "sub_tracks": sub_tracks,
            "start": _start_at(ep_id, from_start, at), "show": s["title"], "label": label,
            # Sub/Dub (Decision 70's rules): each version's audio, the player switches between them.
            "versions": [player.file_mode(f) for f in (ep.get("files") or [])],
            "audio": player.audio_choice(ep_id, {"version": version}),
            "easy_read": settings.easy_read_prefs()}


def _label(s, ep, ep_id):
    sea = next((x for x in s.get("seasons") or () if any(e["id"] == ep_id for e in x["episodes"])), None)
    return streaming.session_label(sea, ep) if sea else ep.get("label") or ""


def _q(x):
    return quote(x, safe="")


def report(ep_id, position, duration, ended=False, stop=False):
    """The phone's player says where it is. `ended`: it reached the end;
    `stop`: it was closed. Answers what comes next, and whether the PC took
    over meanwhile."""
    global _play_gen
    with _lock:
        mine = _session.get("ep_id") == ep_id
        pc = _session.get("pc") if mine else None
        segs = _session.get("segments") if mine else None
        version = _session.get("version", 0) if mine else 0
        if mine:
            _session["seen"] = time.time()
            _session["percent"] = position / duration * 100 if duration else 0
        elif stop and ep_id in _pending_online.values():
            # Player closed while waiting for this online capture: cancel it
            # so a late finish can't take over the session or stop mpv (S4-5).
            _play_gen += 1
            _pending_online.clear()
    out = {"ok": True}
    now_pc = _pc_proc()
    if mine and now_pc and now_pc is not pc and not getattr(now_pc, "hub_retired", False) and not both_allowed():
        # Something started on the PC after the phone did: the PC wins.
        out["stopped"] = "Playing on the PC now."
        stop = True
    # Only the session that still owns playback writes the resume point: a
    # stale tab, or a late stop after the end, can't move it back.
    if mine and (position > 0 or duration > 0):
        player.save_position(ep_id, position, duration)
    if (ended or stop) and mine:
        done = ended or bool(duration and duration - position <= 3)
        before_comp = progress._pending_completion()
        player.finish_episode(ep_id, position, duration, done, segments=segs, version=version)
        after_comp = progress._pending_completion()
        with _lock:
            if _session.get("ep_id") == ep_id:
                _session.clear()
        if done and not out.get("stopped"):
            try:
                nxt = player.next_up(ep_id)
            except Exception as exc:
                util.log("phone next episode: %s" % exc)
                nxt = None
            if nxt and nxt.get("id") and not nxt.get("next_season"):
                out["next"] = {k: nxt.get(k) for k in ("id", "source", "label", "show")}
                # The AniSkip answer goes on to the next episode, as mpv's does.
                player.carry_aniskip(ep_id, nxt["id"])
                # The card's words, the same for a file and an online episode
                # (the franchise page's label already holds the show's name).
                s2, ep2 = library.episode_by_id(nxt["id"])
                if ep2:
                    out["next"].update(show=s2["title"], label=_label(s2, ep2, nxt["id"]))
            if after_comp and after_comp != before_comp:
                out["completed"] = progress.completion_payload(after_comp)
    return out


def now():
    """The phone session for /api/now (additive), or None."""
    with _lock:
        if not _session or time.time() - _session["seen"] > ALIVE:
            return None
        return {k: _session[k] for k in ("ep_id", "show", "label", "percent")}


def _chapters(path):
    """The file's chapters as mpv names them ([{title, time}]), via ffprobe,
    else mpv itself, as lengths.py reads lengths: a PC set up by the app's
    tools (Decision 87) has mpv and no ffprobe."""
    tool = lengths.find_tool()
    if not tool:
        return []
    name, exe = tool
    try:
        if name == "ffprobe":
            out = subprocess.run([exe, "-v", "error", "-show_chapters", "-of", "json", str(path)],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                                 timeout=15, **system.quiet()).stdout
            data = json.loads(out or "{}")
            return [{"title": (c.get("tags") or {}).get("title"), "time": float(c["start_time"])}
                    for c in data.get("chapters") or [] if c.get("start_time") is not None]
        # mpv prints its own chapter list (JSON, raw property) once the first
        # frame is decoded; nothing is shown or heard.
        out = subprocess.run([exe, "--no-config", "--vo=null", "--ao=null", "--aid=no", "--sid=no", "--frames=1",
                              "--term-playing-msg=CH=${=chapter-list}", str(path)],
                             stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
                             timeout=15, **system.quiet()).stdout
        m = re.search(r"^CH=(\[.*\])\s*$", out or "", re.M)
        data = json.loads(m.group(1)) if m else []
        return [{"title": c.get("title"), "time": float(c["time"])}
                for c in data if isinstance(c, dict) and isinstance(c.get("time"), (int, float))]
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return []


def segments(ep_id, duration, version=0):
    """Opening/ending ranges for the phone (Decision 39's rules: chapters,
    then AniSkip where it's allowed), the same ranges mpv gets."""
    prefs = settings.skip_prefs()
    if all(mode == "off" for mode in prefs.values()):
        return []
    if not duration:
        return []
    if ep_id.startswith("stream:"):
        segs = []  # an online episode has no file to read chapters from
    else:
        hit = file_of(ep_id, version)
        if not hit:
            return []
        segs = skips.chapter_segments(_chapters(hit[0]), duration, prefs)
    missing = [k for k in ("op", "ed") if prefs[k] != "off" and all(x["kind"] != k for x in segs)]
    entry = player.entry_of_episode(ep_id) if missing and player.aniskip_allowed(ep_id) else None
    if entry and isinstance(entry[1], int):
        mal = skips.mal_id(entry[0])
        segs = segs + skips.aniskip_segments(skips.aniskip_times(mal, entry[1], duration) if mal else None,
                                             duration, prefs, missing)
    out = [{k: x[k] for k in ("kind", "start", "end", "auto", "finish") if k in x} for x in segs]
    with _lock:
        if _session.get("ep_id") == ep_id:
            _session["segments"] = out
    return out


def byte_range(header, size):
    """An HTTP Range header → (start, end) inclusive, or None for the whole
    file; "bad" when it can't be met (416)."""
    if not header:
        return None
    unit, _, spec = header.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:
        return None
    if size <= 0:
        return "bad"  # an empty file has no byte to send
    a, _, b = spec.strip().partition("-")
    try:
        if not a:  # the last n bytes
            n = int(b)
            if n <= 0:
                return "bad"
            return max(0, size - n), size - 1
        start = int(a)
        end = int(b) if b else size - 1
    except ValueError:
        return None
    if start >= size or end < start:
        return "bad"
    return start, min(end, size - 1)


# --- step 2: online episodes through the PC --------------------------------
# ani-cli finds the episode as always, and hands its player the link, the
# referrer and the subtitle file. For the phone that player is this script:
# it writes them down and plays nothing. The PC then fetches the video with
# that referrer and passes it on (the relay), only for links handed over
# this way, only to a paired phone (Decision 71). No provider knowledge here.
CAPTURE_SH = r"""#!/bin/sh
# Written by Anime Hub (hub.py), regenerated on demand, edits are lost.
# ani-cli's player when an episode plays on the phone: keep what ani-cli
# hands mpv (referrer, subtitles, link) for the hub, and play nothing.
out="$HUB_ANICLI_PHONE_OUT"
if [ -n "$HUB_ANICLI_COLLECT" ]; then
    {
        printf '\036\n'
        for a in "$@"; do printf '%s\n' "$a"; done
    } >>"$out" || exit 1
    exit 0
fi
: >"$out.tmp" || exit 1
for a in "$@"; do printf '%s\n' "$a" >>"$out.tmp"; done
mv -f "$out.tmp" "$out"
"""
LINK_TTL = 6 * 3600  # a long movie, paused for a while
PLAYLIST_MAX = 5_000_000
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
_links = {}  # token → {"ep_id", "url", "referrer", "origin", "audio", "subs", "allowed", "playlists", "ts"}
MASTER_KEY = "master"
_URL_RE = re.compile(r"https?://", re.I)
_URI_ATTR = re.compile(r'URI="([^"]+)"')


def player_args(lines):
    """What ani-cli handed its player → {"url", "referrer", "subs", ...}, or None.
    ani-cli 5.2+ may also pass --http-header-fields=Origin: …, --audio-file=…
    and --demuxer-lavf-format=hls; those are included when present."""
    lines = [x for x in lines if x]
    urls = [x for x in lines if _URL_RE.match(x)]
    if not urls:
        return None
    ref = next((x.split("=", 1)[1] for x in lines if x.startswith("--referrer=")), "")
    origin = ""
    audio = ""
    hls = False
    subs = []
    for x in lines:
        if x.startswith("--sub-file="):
            subs += [u for u in (p.strip() for p in re.split(r"(?<!\\):(?=https?://)", x.split("=", 1)[1]))
                     if u and _URL_RE.match(u)]
        elif x.startswith("--audio-file="):
            v = x.split("=", 1)[1].strip()
            if _URL_RE.match(v):
                audio = v
        elif x.startswith("--http-header-fields="):
            for field in x.split("=", 1)[1].split(","):
                name, sep, val = field.partition(":")
                if sep and name.strip().lower() == "origin" and val.strip():
                    origin = val.strip()
        elif x == "--demuxer-lavf-format=hls":
            hls = True
    out = {"url": urls[-1], "referrer": ref, "subs": subs}
    if origin:
        out["origin"] = origin
    if audio:
        out["audio"] = audio
    if hls:
        out["hls"] = True
    return out


def parse_captured(text):
    """Parse one or more captured ani-cli player invocations (single plain
    block, or \\x1e-delimited blocks in collect mode), deduplicated by video
    and audio URL."""
    chunks = text.split("\x1e")[1:] if "\x1e" in text else [text]
    seen, out = set(), []
    for chunk in chunks:
        got = player_args(chunk.splitlines())
        if not got:
            continue
        key = (got["url"], got.get("audio") or "")
        if key not in seen:
            seen.add(key)
            out.append(got)
    return out


def _probe_candidate(cand, timeout=8):
    """Quick reachability check for one captured candidate before handing it
    to the phone player. Uses the same SSRF rules and headers as the relay."""
    url = cand["url"]
    if not relay_may_fetch(url, url) or _inside(urlparse(url).hostname):
        return False
    headers = {"User-Agent": UA}
    if cand.get("referrer"):
        headers["Referer"] = cand["referrer"]
    if cand.get("origin"):
        headers["Origin"] = cand["origin"]
    urls = [url]
    audio = cand.get("audio") or ""
    if audio and relay_may_fetch(url, audio):
        urls.append(audio)
    for target in urls:
        try:
            with _relay_open_url(url, Request(target, headers=headers), timeout=timeout) as r:
                status = getattr(r, "status", 200)
                if status and not (200 <= status < 300):
                    return False
                r.read(1)
        except (OSError, RelayRefused, HTTPException, ValueError):
            return False
    return True


def _pick_candidate(cands):
    """Pick the first reachable candidate when ani-cli offered several
    mirrors; single-candidate runs return directly with no extra request."""
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    for cand in cands:
        if _probe_candidate(cand):
            return cand
    return cands[0]


def _run_capture(link, token, mode):
    """What ani-cli hands the player for one episode: (args dict, None) or
    (None, ani-cli's error text). "others": the subtitles of its other servers."""
    cands, msg = _captures(link, token, mode)
    got = _pick_candidate(cands)
    if not got:
        return None, msg
    others = _offers(cands, got["subs"])
    return ({**got, "others": others} if others else got), None


def _offers(cands, but=()):
    """[(subtitle address, referrer, origin)] of ani-cli's servers, each once."""
    out = {}
    for c in cands:
        for u in c["subs"][:1]:
            if u not in but and relay_may_fetch(c["url"], u):
                out.setdefault(u, (u, c["referrer"], c.get("origin") or ""))
    return list(out.values())


def sub_offers(ep_id, mode, but=()):
    """Another server's subtitles for an episode the PC plays or has
    downloaded: ani-cli is asked once more, and nothing plays."""
    mid = streaming.stream_media_id(ep_id)
    link = streaming.stream_link_get(mid) if mid else None
    if not link:
        return []
    cands, _ = _captures(link, ep_id.split(":", 2)[2], mode, **anicli.kept_env())
    return _offers(cands, but)


def fetch_sub(url, referrer="", origin="", base=None):
    """A subtitle file ani-cli handed over, as bytes."""
    base = base or url
    if not relay_may_fetch(base, url):
        raise RelayRefused(url)
    headers = {"User-Agent": UA}
    if referrer:
        headers["Referer"] = referrer
    if origin:
        headers["Origin"] = origin
    with _relay_open_url(base, Request(url, headers=headers), timeout=20) as r:
        return r.read(PLAYLIST_MAX)


def fetch_offer(offer):
    return _sub_text(fetch_sub(*offer))


def _captures(link, token, mode, **more):
    """Run ani-cli for one episode with the capture script as its player:
    ([args dict per server], None) or ([], ani-cli's error text)."""
    script = prepare.player_script("anicli-mpv-phone.sh", CAPTURE_SH)
    if not script:
        return [], "ani-cli can't be given the hub's player here (a space in the data folder's path)."
    _sweep_once()
    folder = config.DATA / "phone" / uuid.uuid4().hex
    folder.mkdir(parents=True)
    out = folder / "args"
    collect = anicli.can_fallback()
    extra = dict(more)
    if collect:
        extra.update(HUB_ANICLI_COLLECT=str(anicli.STREAM_FALLBACK_MAX),
                     HUB_ANICLI_TRIED=system.shell_path(folder / "tried"))
    env = anicli.anicli_env(link, ANI_CLI_PLAYER=script, ANI_CLI_MODE=mode, ANI_CLI_LOG="0",
                            HUB_ANICLI_PHONE_OUT=system.shell_path(out), **extra)
    err = folder / "stderr.log"
    try:
        run_flag = "--no-detach" if collect else "--exit-after-play"
        try:
            with open(err, "ab") as f:
                proc = anicli.anicli_spawn([run_flag, "-e", token, link["query"]], env, subprocess.DEVNULL, f)
        except anicli.AniCliError as e:
            return [], e
        deadline = time.time() + anicli.STREAM_STARTUP_TIMEOUT
        while time.time() < deadline and (collect or not out.exists()) and proc.poll() is None:
            time.sleep(0.2)
        if proc.poll() is None:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                anicli.stop_process_group(proc, system.SIGKILL)
                proc.wait()
        anicli.anicli_release(proc)
        try:
            cands = parse_captured(out.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            cands = []
        if cands:
            return cands, None
        try:
            text = err.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        return [], anicli.anicli_message(text) or "ani-cli found nothing to play"
    finally:
        _remove_dir(folder)


_swept = []  # whether the folders a hub that quit left behind are gone


def _sweep_once():
    """The first capture of this run clears <DATA>/phone of the folders an
    earlier hub left behind (killed mid-capture), as prepare.py does."""
    with _lock:
        if _swept:
            return
        _swept.append(1)
        shutil.rmtree(config.DATA / "phone", ignore_errors=True)


def _remove_dir(folder):
    """Remove a capture folder. Windows: ani-cli's shell may hold a file a
    moment after it ends, so it tries a few times."""
    for _ in range(10 if system.WINDOWS else 1):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return
        time.sleep(0.1)


def _relist(mid):
    try:
        streaming.relist(mid)
    except Exception as exc:
        util.log("phone sub/dub relist: %s" % exc)


def start_online(ep_id, mode=None, from_start=False, at=None, switch=False, rematched=False, expected_gen=None):
    """The phone plays an online episode: ani-cli finds it (up to 90 s),
    then the phone's player gets the relay's address. `switch`: the
    player's Sub/Dub pick: no falling back to the sub, and the pick only
    becomes the show's Sub/Dub once it was found (Decision 70)."""
    if expected_gen is None:
        expected_gen = _bump_gen(pending_ep=ep_id)
    mid = streaming.stream_media_id(ep_id)
    parts = ep_id.split(":", 2)
    token = parts[2] if mid and len(parts) == 3 else ""
    if not mid or not anicli.STREAM_EP_RE.match(token):
        return {"error": "unknown episode"}
    try:
        link = streaming.stream_autolink(mid)
    except anicli.AniCliError as e:
        return anicli.error_dict(e, streaming.reach_error(str(e)))
    want = mode if mode in anicli.STREAM_MODES else None
    if want and want != link["mode"] and not switch:
        streaming.stream_set_mode(mid, want)
        link["mode"] = want
    if token not in link["episodes"] and time.time() - link["episodes_ts"] > 60:
        try:
            streaming.stream_refresh(mid)
            link = streaming.stream_link_get(mid)
        except anicli.AniCliError:
            pass
    code = f"E{token}"
    play_mode = want or link["mode"]
    if token not in link["episodes"]:
        return {"error": f"{code} isn't out yet."}
    s, ep = library.episode_by_id(ep_id)
    if not ep:
        return {"error": "unknown episode"}
    label = _label(s, ep, ep_id)
    got, msg = _run_capture(link, token, play_mode)
    msg_text = str(msg or "")
    if not got and not rematched and "invalid anime selection" in msg_text.lower():
        try:
            streaming.stream_autolink(mid, rematch=True)
        except anicli.AniCliError as e:
            return anicli.error_dict(e, streaming.reach_error(str(e)))
        return start_online(ep_id, mode, from_start, at, switch, rematched=True, expected_gen=expected_gen)
    note = None
    nodub = not got and play_mode == "dub" and "no sources found for dub" in msg_text.lower()
    if nodub and switch:
        return {"error": f"{code} has no English dub yet."}
    if nodub:
        got, msg = _run_capture(link, token, "sub")
        msg_text = str(msg or "")
        play_mode = "sub"
        note = f"{code} isn't dubbed yet — playing it subbed."
    if got and switch and play_mode != link["mode"]:
        streaming.stream_set_mode(mid, play_mode)  # the pick sticks, as on the PC
        # The episode list in the new language, as the PC's switch does.
        threading.Thread(target=_relist, args=(mid,), daemon=True).start()
    if not got:
        util.log("phone stream %s failed: %s" % (ep_id, msg_text))
        return anicli.error_dict(msg, streaming.friendly_stream_error(msg_text, code))
    if not relay_may_fetch(got["url"], got["url"]) or _inside(urlparse(got["url"]).hostname):
        util.log("phone stream %s refused url: %s" % (ep_id, got["url"]))
        return {"error": "Refused stream address."}
    with database.db() as c:
        # Identity stamp (TODO 25), as start_stream does.
        c.execute("INSERT INTO episodes(id,show_id,label) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE"
                  " SET show_id=excluded.show_id, label=excluded.label", (ep_id, s["id"], label))
    tok = secrets.token_urlsafe(16)
    now = time.time()
    audio = got.get("audio") or ""
    if audio and not relay_may_fetch(got["url"], audio):
        audio = ""
    safe_subs = [u for u in got["subs"] if relay_may_fetch(got["url"], u)]
    is_hls = bool(got.get("hls") or audio or _looks_hls(got["url"]))
    allowed = {got["url"]}
    playlists = set()
    if audio:
        allowed.add(audio)
        playlists.update((got["url"], audio))
    elif is_hls:
        playlists.add(got["url"])
    with _lock:
        for k in [k for k, v in _links.items() if now - v["ts"] > LINK_TTL]:
            _links.pop(k, None)
        _links[tok] = {"ep_id": ep_id, "url": got["url"], "referrer": got["referrer"],
                       "origin": got.get("origin") or "", "audio": audio, "subs": safe_subs,
                       "mode": play_mode, "others": got.get("others") or [],
                       "allowed": allowed, "playlists": playlists, "ts": now}
    if not _begin(ep_id, 0, s["title"], label, expected_gen=expected_gen):
        with _lock:
            _links.pop(tok, None)
        return {"error": "replaced", "replaced": True}
    builtin = [{"url": f"/api/phone/sub/{tok}/{i}",
                "label": f"English {i + 1}" if i else "English",
                "lang": "en", "custom": False, "delay": 0.0}
               for i in range(len(safe_subs))]
    sub_urls, sub_tracks = _phone_sub_tracks(ep_id, builtin)
    src = relay_url(tok, MASTER_KEY) if audio else relay_url(tok, got["url"])
    out = {"ok": True, "id": ep_id, "src": src, "hls": is_hls,
           "subs": sub_urls, "sub_tracks": sub_tracks,
           "start": _start_at(ep_id, from_start, at), "show": s["title"], "label": label,
           "audio": {"current": play_mode, "options": list(anicli.STREAM_MODES)},
           "easy_read": settings.easy_read_prefs()}
    if note:
        out["note"] = note
    return out


def _looks_hls(url):
    return urlparse(url).path.lower().endswith(".m3u8")


def relay_url(tok, url):
    return f"/api/phone/relay/{tok}?u={_q(url)}"


def _link(tok):
    with _lock:
        L = _links.get(tok)
        if L and time.time() - L["ts"] > LINK_TTL:
            _links.pop(tok, None)
            L = None
        return L


# Tailscale's addresses (shared address space, not "private" to Python):
# the tailnet is home too (Decision 101's firewall rule treats it so).
_TAILNET = ipaddress.ip_network("100.64.0.0/10")


def _is_internal_ip(addr):
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (addr.is_loopback or addr.is_private or addr.is_link_local
            or addr.is_reserved or addr.is_unspecified or addr.is_multicast
            or addr in _TAILNET)


def _inside(host):
    """A host name that means this PC or the home network: localhost, or a
    loopback, private, link-local, reserved or Tailscale address (literal
    or via DNS)."""
    host = (host or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return _is_internal_ip(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip_str = info[4][0].split("%", 1)[0]
        try:
            if _is_internal_ip(ipaddress.ip_address(ip_str)):
                return True
        except ValueError:
            continue
    return False


def _url_port(parsed):
    try:
        p = parsed.port
    except ValueError:
        return None
    if p is not None:
        return p
    return 443 if parsed.scheme.lower() == "https" else 80


def relay_may_fetch(base, url):
    """May a playlist at `base` name `url` for the relay? Web addresses only
    (no file: or data:), and none inside the PC or the home network unless
    the playlist itself came from there: a site's playlist must not turn
    the relay into a way in to the hub's PC-only routes or the router."""
    u, b = urlparse(url), urlparse(base)
    if u.scheme.lower() not in ("http", "https") or not u.hostname:
        return False
    if not _inside(u.hostname):
        return True
    if b.scheme.lower() not in ("http", "https") or not b.hostname:
        return False
    return ((u.hostname or "").lower().rstrip(".") == (b.hostname or "").lower().rstrip(".")
            and _url_port(u) == _url_port(b))


def master_playlist(tok, video_url, audio_url):
    """Synthetic HLS master playlist pairing ani-cli's split video and audio
    playlists (ani-cli 5.2+ passes --audio-file beside the video)."""
    return (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Audio",DEFAULT=YES,AUTOSELECT=YES,URI="{relay_url(tok, audio_url)}"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=2000000,AUDIO="audio"\n'
        f"{relay_url(tok, video_url)}\n"
    )


def rewrite_playlist(tok, base, text):
    """An HLS playlist with every address pointed back at the relay. Only
    addresses that appear here may be fetched through it later."""
    L = _link(tok)
    allowed = L["allowed"] if L else set()
    playlists = L.setdefault("playlists", set()) if L is not None else set()

    def to_relay(u, is_playlist=False):
        full = urljoin(base, u.strip())
        if relay_may_fetch(base, full):
            allowed.add(full)
            if is_playlist:
                playlists.add(full)
        return relay_url(tok, full)

    out = []
    next_is_playlist = False
    for line in text.splitlines():
        if line.startswith("#"):
            is_media = line.startswith("#EXT-X-MEDIA:")
            line = _URI_ATTR.sub(lambda m: 'URI="%s"' % to_relay(m.group(1), is_playlist=is_media), line)
            if line.startswith("#EXT-X-STREAM-INF:"):
                next_is_playlist = True
        elif line.strip():
            line = to_relay(line, is_playlist=next_is_playlist)
            next_is_playlist = False
        out.append(line)
    return "\n".join(out) + "\n"


class _PrefixedResponse:
    """An HTTP response with a few already-sniffed leading bytes put back."""

    def __init__(self, head, resp):
        self._head = head
        self._resp = resp
        self.status = resp.status
        self.headers = resp.headers

    def read(self, n=-1):
        if self._head:
            if n is None or n < 0:
                head, self._head = self._head, b""
                return head + self._resp.read()
            out, self._head = self._head[:n], self._head[n:]
            return out
        return self._resp.read(n)

    def close(self):
        self._resp.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class RelayRefused(Exception):
    """Not a link ani-cli handed over for the phone (or it ran out)."""


_REAL_URLOPEN = urlopen


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Check every redirect target against `relay_may_fetch` before following."""

    def __init__(self, base):
        super().__init__()
        self._base = base

    def http_error_302(self, req, fp, code, msg, headers):
        loc = headers.get("location") or headers.get("uri")
        if loc:
            target = urljoin(req.full_url, loc.strip())
            if not relay_may_fetch(self._base, target):
                if fp is not None:
                    fp.close()
                raise RelayRefused(target)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        if not relay_may_fetch(self._base, target):
            if fp is not None:
                fp.close()
            raise RelayRefused(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _pinned_connect(host, port, timeout, source_address, base):
    """Resolve `host` once, verify every address against the LAN/loopback guard,
    and connect directly to the vetted IP so DNS rebinding between check and
    connect cannot slip through. Only a literal IP address that is `base`'s
    own origin skips the guard: a host name is vetted even when it is the
    link's own, since start_online refused it inside, so inside now means
    its DNS changed (a rebind); a literal address can't change.
    Note (X4-5): when the PC uses a system HTTP(S) proxy, urllib connects to
    the proxy and the proxy resolves DNS itself, so IP pinning cannot apply
    there (the target hostname is still checked once before sending)."""
    b = urlparse(base)
    h = (host or "").lower().rstrip(".")
    bh = (b.hostname or "").lower().rstrip(".")
    own_origin = (b.scheme.lower() in ("http", "https") and bool(bh)
                  and h == bh and port == _url_port(b))
    try:
        ipaddress.ip_address(h.split("%", 1)[0])
        allow_inside = own_origin
    except ValueError:
        allow_inside = False
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        if not own_origin:
            raise RelayRefused(f"{host}:{port}")
        raise
    if not infos:
        raise RelayRefused(f"{host}:{port}")
    addrs = []
    for info in infos:
        ip_raw = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_raw.split("%", 1)[0])
        except ValueError:
            raise RelayRefused(f"{host}:{port}")
        if not allow_inside and _is_internal_ip(ip):
            raise RelayRefused(f"{host}:{port}")
        addrs.append((ip_raw, info[4][1]))
    last_err = None
    for ip_raw, p in addrs:
        try:
            return socket.create_connection((ip_raw, p), timeout, source_address)
        except OSError as e:
            last_err = e
    raise last_err or OSError(f"could not connect to {host}:{port}")


class _PinnedHTTPHandler(HTTPHandler):
    def __init__(self, base):
        super().__init__()
        self._base = base

    def http_open(self, req):
        base = self._base
        proxied = req.has_proxy()

        class _Conn(http.client.HTTPConnection):
            def connect(self):
                if proxied:
                    super().connect()
                    return
                self.sock = _pinned_connect(self.host, self.port, self.timeout, self.source_address, base)
                if self._tunnel_host:
                    self._tunnel()

        return self.do_open(_Conn, req)


class _PinnedHTTPSHandler(HTTPSHandler):
    def __init__(self, base):
        super().__init__()
        self._base = base

    def https_open(self, req):
        base = self._base
        proxied = req.has_proxy()

        class _Conn(http.client.HTTPSConnection):
            def connect(self):
                if proxied:
                    super().connect()
                    return
                sock = _pinned_connect(self.host, self.port, self.timeout, self.source_address, base)
                if self._tunnel_host:
                    self.sock = sock
                    self._tunnel()
                    server_hostname = self._tunnel_host
                else:
                    server_hostname = self.host
                self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)

        return self.do_open(_Conn, req, context=self._context)


def _relay_open_url(base, req, timeout=20):
    if not relay_may_fetch(base, req.full_url):
        raise RelayRefused(req.full_url)
    if urlopen is not _REAL_URLOPEN:
        return urlopen(req, timeout=timeout)
    return build_opener(
        _SafeRedirectHandler(base),
        _PinnedHTTPHandler(base),
        _PinnedHTTPSHandler(base),
    ).open(req, timeout=timeout)


def _is_m3u8_head(data):
    return data.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U")


def relay_open(tok, url, rng=None):
    """Fetch one address through the relay, with ani-cli's referrer and origin.
    ("playlist", text) for an HLS playlist (rewritten), else ("data",
    response) to pass on as it comes. HTTPError passes the site's answer on."""
    L = _link(tok)
    if not L:
        raise RelayRefused(url)
    if url == MASTER_KEY and L.get("audio"):
        if not relay_may_fetch(L["url"], L["url"]) or not relay_may_fetch(L["url"], L["audio"]):
            raise RelayRefused(url)
        return "playlist", master_playlist(tok, L["url"], L["audio"])
    if url not in L["allowed"] or not relay_may_fetch(L["url"], url):
        raise RelayRefused(url)
    headers = {"User-Agent": UA}
    if L["referrer"]:
        headers["Referer"] = L["referrer"]
    if L.get("origin"):
        headers["Origin"] = L["origin"]
    if rng:
        headers["Range"] = rng
    resp = _relay_open_url(L["url"], Request(url, headers=headers), timeout=20)
    ctype = (resp.headers.get("Content-Type") or "").lower()
    named = "mpegurl" in ctype or _looks_hls(url) or url in L.get("playlists", ())
    # Extensionless HLS URLs without --demuxer-lavf-format=hls (ani-cli omits
    # it when --sub-file is set) may arrive with a generic Content-Type.
    if named or url == L["url"] and not rng and not ctype.startswith("video/"):
        # Sniffed, not trusted: a "playlist" that turns out to be the video
        # itself streams on whole instead of stopping at PLAYLIST_MAX.
        try:
            head = resp.read(16)
        except BaseException:
            resp.close()
            raise
        if _is_m3u8_head(head):
            try:
                body = head + resp.read(PLAYLIST_MAX - len(head))
            finally:
                resp.close()
            return "playlist", rewrite_playlist(tok, resp.geturl() or url, body.decode("utf-8", "replace"))
        return "data", _PrefixedResponse(head, resp)
    return "data", resp


_SRT_TIME = re.compile(r"(\d\d:\d\d:\d\d),(\d\d\d)")


def subtitle(tok, n):
    """A subtitle file ani-cli handed over, as WebVTT (what <track> reads).
    Only signs, or the dub's script: another server's, if it has better ones."""
    L = _link(tok)
    if not L or not 0 <= n < len(L["subs"]):
        raise RelayRefused(n)
    text = _sub_text(fetch_sub(L["subs"][n], L["referrer"], L.get("origin"), base=L["url"]))
    if text.lstrip().startswith("WEBVTT"):
        try:
            full = subread.for_episode(L["ep_id"], L.get("mode"), subread.parse(text),
                                       lambda: (L.get("others") or [], fetch_offer))
        except Exception as exc:
            util.log("phone subtitles: %s" % exc)
            full = None
        if full:
            return subread.to_vtt(subread.easier(full))
    return to_vtt(text)


def to_vtt(text, ext=".srt"):
    return subtitles.to_vtt(text, ext)
