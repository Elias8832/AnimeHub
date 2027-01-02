"""Local playback in mpv: sessions, resume, auto-play next."""

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import anicli, database, fonts, gpu, library, mapping, pages, prepare, progress, settings, skips, streaming, subread, subtitles, system, tracks, util
from .config import config, PLAYER_FONTS, PLAYER_LOOKS, PLAYER_MOUSE_LUA, PLAYER_SHARP_LUA, PLAYER_THUMB_LUA, PLAYER_WAIT_LUA, SKIP_CREDITS_LUA, SUB_EASYREAD_LUA, SUB_RESTYLE_LUA


_active = {}
_active_lock = threading.Lock()
# Monotonic generation bumped on every start_play / start_stream under
# _launch_lock so delayed autoplay / pick / reconnect calls abort instead
# of killing a newer user session.
_play_gen = 0
# Launch/termination of playback sessions is one serialized transition
# (TODO 24): supersede the old mpv, spawn the new one, register the entry —
# never interleaved, so two concurrent play requests cannot leave two
# live mpv processes.
_launch_lock = threading.Lock()
# The most recent session that never started playing (died before the IPC
# socket appeared), surfaced additively in /api/now so the UI can explain
# a play click that produced nothing.
_session_error = {"ep_id": None, "error": None, "ts": 0.0, "seq": 0}


def play_gen():
    with _active_lock:
        return _play_gen


def _bump_play_gen():
    global _play_gen
    with _active_lock:
        _play_gen += 1
        return _play_gen


def ipc_socket_path():
    """A fresh mpv IPC address: a socket in the user's private runtime dir
    (TODO 52h), a named pipe on Windows (system.ipc_address)."""
    return system.ipc_address(f"anime-hub-{uuid.uuid4().hex[:8]}")


def mpv_env(sock_path):
    """mpv's environment: where skip-credits.lua leaves its "finished by
    the hotkey" marker (beside a socket, in the temp dir for a pipe)."""
    return {"ANIME_HUB_SKIP_MARKER": str(system.ipc_marker(sock_path))}


def mpv_ipc(sock_path, command, timeout=2.0):
    buf = system.ipc_exchange(sock_path, (json.dumps({"command": command}) + "\n").encode(), timeout)
    for line in buf.decode(errors="replace").splitlines():
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "data" in msg or ("error" in msg and msg.get("error") != "success"):
            return msg
    return None


def screenshots_folder(sock_path):
    """mpv saves screenshots where it was started, which is anywhere: send
    them to Pictures/AnimeHub (mpv makes the folder on the first one). A
    folder set in the user's mpv.conf stays. Over the socket, not a flag:
    this way it can read mpv.conf's value, and ani-cli's flags can't hold
    a path with a space. The older option name: new mpv still takes it,
    old mpv takes no other. Forward slashes, on Windows too: mpv makes a
    missing parent folder only between those."""
    error = None
    for _ in range(3):  # a pipe can be busy, or mpv not listening yet
        try:
            reply = mpv_ipc(sock_path, ["get_property", "screenshot-directory"])
            if reply and "data" in reply:
                if not reply["data"]:
                    folder = (system.pictures_dir() / "AnimeHub").as_posix()
                    mpv_ipc(sock_path, ["set_property", "screenshot-directory", folder])
                return
        except OSError as exc:
            error = exc
            time.sleep(0.25)
    if error:
        util.log("screenshot folder not set: %s" % error)


def season_rank(sea):
    """One authoritative season order (TODO 24) — the UI shows a folder's
    seasons in the order the scan gives them: main seasons first, parts
    continuing after them, then finales, movies, and everything else
    (Specials). The
    scanner's numeric key alone cannot express this — Part N without a
    Season parent shares Season 1's key, so autoplay chained parts before
    season 1 while the UI showed seasons first."""
    label = sea.get("label") or ""
    m = re.match(r"^Season (\d+)", label, re.I)
    if m:
        return (0, int(m.group(1)), 0)
    m = re.match(r"^Part (\d+)", label, re.I)
    if m:
        return (1, int(m.group(1)), 0)
    if re.search(r"final", label, re.I):
        return (2, 0, 0)
    if re.match(r"^movies?$", label, re.I):
        return (3, 0, 0)
    return (4, 0, 0)


def ordered_seasons(s):
    """Seasons in the authoritative order — the scanner now sorts them
    this way too, so autoplay and the UI agree by construction."""
    return sorted(s["seasons"], key=season_rank)


def entry_of_episode(ep_id):
    """(AniList entry, its own episode number) an episode is: an online id
    names it; a file is what its folder season maps to. None for a file
    that maps to no entry."""
    if ep_id.startswith("stream:"):
        mid = streaming.stream_media_id(ep_id)
        try:
            return (mid, streaming._stream_num(ep_id.split(":", 2)[2])) if mid else None
        except ValueError:
            return None
    s, ep = library.episode_by_id(ep_id)
    if not ep:
        return None
    unit, n = mapping.unit_of_episode(streaming.trackable(s), ep_id)
    return (unit["media_id"], n) if unit else None


def track_shows(ep_id):
    """Where an episode's remembered tracks live (tracks.py), first match
    wins: its AniList entry, so a file and the online episodes share them,
    then its library show, so a folder's next season starts with them."""
    try:
        hit = entry_of_episode(ep_id)
    except Exception:
        hit = None
    s, _ = library.episode_by_id(ep_id)
    keys = ["media:%s" % hit[0]] if hit else []
    if s and not str(s.get("id", "")).startswith("aid:"):
        keys.append("show:%s" % s["id"])
    return keys


def _is_custom_sub_track(track, custom_subs=None):
    """Whether an external subtitle track is one of the hub's managed custom
    subtitles (rather than a sidecar file or provider --sub-file)."""
    if not track.get("external"):
        return False
    ext_fn = track.get("external-filename")
    if not isinstance(ext_fn, str) or not ext_fn.strip():
        return False
    keys = _sub_path_keys(ext_fn)
    if custom_subs is not None:
        with _active_lock:
            cmap = custom_subs.get("map") or {}
            if any(k in cmap for k in keys):
                return True
    try:
        resolved = Path(ext_fn).resolve()
        managed = subtitles.sub_dir().resolve()
        return resolved == managed or managed in resolved.parents
    except OSError:
        return False


def follow_tracks(sock_path, ep_id, state, data, has_custom_sub=False, custom_subs=None):
    """Called on every poll once mpv plays, with mpv's track-list: the
    first time, pick the show's remembered tracks; after that, remember a
    track the user switched to (in mpv or on the phone remote). state
    carries the show keys and what mpv played last poll. When this episode
    has a custom subtitle attached, keep it selected on startup instead of
    overriding it with the show's general subtitle preference, and don't
    overwrite the show's general preference with a hub custom subtitle."""
    if not isinstance(data, list) or not data:
        return
    if "shows" not in state:
        state["shows"] = track_shows(ep_id)
        if not state["shows"]:
            return
        want = tracks.changes(data, tracks.load(state["shows"]))
        if has_custom_sub:
            want.pop("sid", None)
        for prop, val in want.items():
            mpv_ipc(sock_path, ["set_property", prop, val])
        data = (mpv_ipc(sock_path, ["get_property", "track-list"]) or {}).get("data") or data
    elif not state["shows"]:
        return
    now = tracks.selection(data)
    custom_sub = any(t.get("type") == "sub" and t.get("selected")
                     and _is_custom_sub_track(t, custom_subs) for t in data)
    for kind in tracks.KINDS:
        if kind == "sub" and custom_sub:
            continue
        if "seen" in state and now[kind] != state["seen"][kind] and now[kind]:
            tracks.save(state["shows"], kind, now[kind])
    state["seen"] = now


def _sub_path_keys(path):
    """Normalized path keys for matching mpv's external-filename across
    POSIX, Windows backslashes, and symlinks."""
    s = str(path or "").strip()
    if not s:
        return ()
    keys = {os.path.normcase(os.path.normpath(s))}
    try:
        keys.add(os.path.normcase(os.path.realpath(s)))
    except OSError:
        pass
    return tuple(keys)


def _local_video_path(ep_id, version=0):
    if not isinstance(ep_id, str) or ep_id.startswith("stream:"):
        return None
    _, ep = library.episode_by_id(ep_id)
    if not ep:
        return None
    files = ep.get("files") or ([{"path": ep["rel"]}] if ep.get("rel") else [])
    if not files:
        return None
    idx = max(0, min(int(version or 0), len(files) - 1))
    return library.abs_path(files[idx]["path"])


def load_custom_subs(sock_path, ep_id, state, look=False):
    """Attach this episode's stored custom subtitles over mpv IPC (`sub-add`)
    and apply the primary custom subtitle's remembered delay. Works identically
    for local files, online streams, and pre-warmed episodes."""
    items = subtitles.for_episode(ep_id)
    if not items:
        return False
    # `look`: a player that was kept (Decision 141) has them, and the pick is the user's.
    tracks_now = (mpv_ipc(sock_path, ["get_property", "track-list"]) or {}).get("data") if look else None
    there = {k for t in (tracks_now if isinstance(tracks_now, list) else ()) if t.get("external") and t.get("external-filename")
             for k in _sub_path_keys(t["external-filename"])}
    for i, item in enumerate(items):
        p = subtitles.for_mpv(item["path"])
        flag = "select" if i == 0 else "auto"
        cmd = ["sub-add", p.as_posix(), flag, item["label"]]
        if item.get("lang"):
            cmd.append(item["lang"])
        keys = _sub_path_keys(p) + _sub_path_keys(item["path"])
        with _active_lock:
            for k in keys:
                state["map"][k] = item["id"]
                state["seen_ext"].add(k)
            state["delays"][item["id"]] = float(item.get("delay") or 0.0)
        if not there.intersection(keys):
            mpv_ipc(sock_path, cmd)
    first = items[0]
    with _active_lock:
        state["active"] = first["id"]
    if there.intersection(_sub_path_keys(first["path"]) + _sub_path_keys(subtitles.for_mpv(first["path"]))):
        return True
    if first.get("delay"):
        mpv_ipc(sock_path, ["set_property", "sub-delay", float(first["delay"])])
    return True


def follow_custom_subs(sock_path, ep_id, state, track_list, sub_delay, video_path=None):
    """Watch mpv's track-list for:
    (1) Subtitle files dragged into mpv — automatically copy and keep them for
        this episode slot (ignoring URLs, managed files, and video sidecars).
    (2) Subtitle delay changes on any active custom subtitle — persist them so
        the next playback starts with the same timing offset."""
    if not isinstance(track_list, list):
        return
    if state.get("seeded") is False:
        # Seed with every external subtitle mpv already loaded at startup
        # (sidecars, sub-auto=fuzzy/all, sub-file-paths=Subs, --sub-file) so
        # only files dropped into mpv during playback are captured.
        with _active_lock:
            for t in track_list:
                if t.get("type") == "sub" and t.get("external"):
                    ext_fn = t.get("external-filename")
                    if isinstance(ext_fn, str) and ext_fn.strip():
                        for k in _sub_path_keys(ext_fn):
                            state["seen_ext"].add(k)
        state["seeded"] = True
    for t in track_list:
        if t.get("type") != "sub" or not t.get("external"):
            continue
        ext_fn = t.get("external-filename")
        if not isinstance(ext_fn, str) or not ext_fn.strip():
            continue
        keys = _sub_path_keys(ext_fn)
        if not keys:
            continue
        with _active_lock:
            if any(k in state["seen_ext"] for k in keys):
                continue
            for k in keys:
                state["seen_ext"].add(k)
        saved = subtitles.capture_mpv_external(
            ep_id, ext_fn, title=t.get("title"), lang=t.get("lang"), video_path=video_path,
        )
        if not saved:
            continue
        stored = subtitles.file_path(saved["id"])
        stored_keys = _sub_path_keys(stored) if stored else ()
        with _active_lock:
            for k in keys:
                state["map"][k] = saved["id"]
            for k in stored_keys:
                state["map"][k] = saved["id"]
                state["seen_ext"].add(k)
            state["delays"][saved["id"]] = float(saved.get("delay") or 0.0)
        if not saved.get("deduped"):
            try:
                mpv_ipc(sock_path, ["show-text", f"Saved subtitle: {saved['label']}", 2500])
            except OSError:
                pass
    # Track active custom subtitle and persist any user delay adjustments.
    sel = next((t for t in track_list if t.get("type") == "sub" and t.get("selected")), None)
    sel_keys = _sub_path_keys(sel["external-filename"]) if (sel and sel.get("external") and sel.get("external-filename")) else ()
    cur_id = None
    want_delay = None
    save_delay = None
    with _active_lock:
        for k in sel_keys:
            if k in state["map"]:
                cur_id = state["map"][k]
                break
        prev_id = state.get("active")
        if cur_id and cur_id != prev_id:
            # Switched to another custom subtitle: apply its saved delay (including 0.0).
            state["active"] = cur_id
            want_delay = state["delays"].get(cur_id, 0.0)
        else:
            state["active"] = cur_id
            if cur_id and isinstance(sub_delay, (int, float)):
                val = round(float(sub_delay), 2)
                if abs(val - state["delays"].get(cur_id, 0.0)) >= 0.01:
                    state["delays"][cur_id] = val
                    save_delay = (cur_id, val)
    if want_delay is not None:
        if not isinstance(sub_delay, (int, float)) or abs(sub_delay - want_delay) >= 0.01:
            try:
                mpv_ipc(sock_path, ["set_property", "sub-delay", want_delay])
            except OSError:
                pass
        return
    if save_delay is not None:
        subtitles.set_delay(*save_delay)


def _read_sub(sock_path, name):
    """A subtitle mpv has open, as bytes: a file, or the link ani-cli gave it
    (asked for with the same referrer and origin)."""
    if not re.match(r"https?://", name, re.I):
        with open(name, "rb") as f:
            return f.read(subtitles.MAX_SUB_BYTES)
    from . import phoneplay  # local import avoids import cycle
    ref = (mpv_ipc(sock_path, ["get_property", "referrer"]) or {}).get("data")
    fields = (mpv_ipc(sock_path, ["get_property", "http-header-fields"]) or {}).get("data") or ()
    origin = next((str(h).partition(":")[2].strip() for h in fields if str(h).lower().startswith("origin:")), "")
    return phoneplay.fetch_sub(name, ref, origin)


def _look_at_sub(sock_path, found, ep_id, name):
    """Beside the polls: what place_subs should give mpv instead of `name`.
    Online, subtitles without the speech (or the dub's script) also get
    another server's, a few seconds later."""
    try:
        raw = _read_sub(sock_path, name)
        found[name] = placed = subtitles.placed_copy(raw)
        if not ep_id.startswith("stream:") or not re.match(r"https?://", name, re.I):
            return
        from . import phoneplay  # local import avoids import cycle
        with _active_lock:
            mode = (_active.get(ep_id) or {}).get("mode")
        full = subread.for_episode(ep_id, mode, subread.parse(subtitles.decode_subtitle_bytes(raw)),
                                   lambda: (phoneplay.sub_offers(ep_id, mode, (name,)), phoneplay.fetch_offer))
        if full:
            found[placed.as_posix() if placed else name] = subtitles.placed_copy(None, full)
    except Exception as exc:
        util.log("subtitle check: %s" % exc)


def place_subs(sock_path, state, track_list, ep_id=""):
    """Called on every poll: give mpv a better file for each WebVTT track
    (_look_at_sub), under the same name. Finding it runs beside the poll; the
    swap waits for the next one."""
    found = state.setdefault("placed", {})  # mpv's name for the track -> None, or its better file
    for t in track_list if isinstance(track_list, list) else ():
        name = t.get("external-filename")
        if t.get("type") != "sub" or not isinstance(name, str) or not name:
            continue
        if name not in found:
            if t.get("codec") == "webvtt":
                found[name] = None
                threading.Thread(target=_look_at_sub, args=(sock_path, found, ep_id, name), daemon=True).start()
        elif found[name] and t.get("main-selection") != 1:  # 1: shown as the second subtitle, left alone
            placed, found[name] = found[name], None
            keys = _sub_path_keys(placed)
            with _active_lock:
                state["seen_ext"].update(keys)
                own = next((state["map"][k] for k in _sub_path_keys(name) if k in state["map"]), None)
                if own:
                    state["map"].update(dict.fromkeys(keys, own))
            mpv_ipc(sock_path, ["script-message", "anime-hub-hud", "mute-subs"])
            cmd = ["sub-add", placed.as_posix(), "select" if t.get("selected") else "auto", t.get("title") or ""]
            if t.get("lang"):
                cmd.append(t["lang"])
            if (mpv_ipc(sock_path, cmd) or {"error": "success"}).get("error") == "success":
                mpv_ipc(sock_path, ["sub-remove", t["id"]])


def attach_live_sub(slot, sub_record):
    """If the episode matching `slot` is currently playing in mpv, hot-load the
    newly added custom subtitle right away."""
    with _active_lock:
        a = next(iter(_active.values()), None)
        ep_id = a.get("ep_id") if a else None
        sock = a.get("sock") if a else None
        cstate = a.get("custom_subs") if a else None
    if not sock or not ep_id or slot not in subtitles.slot_keys_for_episode(ep_id):
        return False
    p = subtitles.file_path(sub_record["id"])
    if not p:
        return False
    p = subtitles.for_mpv(p)
    cmd = ["sub-add", p.as_posix(), "select", sub_record["label"]]
    if sub_record.get("lang"):
        cmd.append(sub_record["lang"])
    keys = _sub_path_keys(p)
    delay = float(sub_record.get("delay") or 0.0)
    prev_active = None
    prev_delay = None
    added_seen = []
    prev_map = {}
    if isinstance(cstate, dict):
        with _active_lock:
            prev_active = cstate.get("active")
            had_delay = sub_record["id"] in cstate["delays"]
            prev_delay = cstate["delays"].get(sub_record["id"]) if had_delay else None
            for k in keys:
                if k in cstate["map"]:
                    prev_map[k] = cstate["map"][k]
                cstate["map"][k] = sub_record["id"]
                if k not in cstate["seen_ext"]:
                    cstate["seen_ext"].add(k)
                    added_seen.append(k)
            cstate["delays"][sub_record["id"]] = delay
            cstate["active"] = sub_record["id"]
    try:
        mpv_ipc(sock, cmd)
        mpv_ipc(sock, ["set_property", "sub-delay", delay])
    except OSError:
        if isinstance(cstate, dict):
            with _active_lock:
                for k in keys:
                    if k in prev_map:
                        cstate["map"][k] = prev_map[k]
                    else:
                        cstate["map"].pop(k, None)
                for k in added_seen:
                    cstate["seen_ext"].discard(k)
                if prev_delay is None:
                    cstate["delays"].pop(sub_record["id"], None)
                else:
                    cstate["delays"][sub_record["id"]] = prev_delay
                cstate["active"] = prev_active
        return False
    return True


def remove_live_subs(removed_records):
    """If any removed custom subtitle is currently loaded in mpv, remove its
    track immediately."""
    if not removed_records:
        return
    gone_ids = {r["id"] for r in removed_records}
    gone_keys = {k for r in removed_records for k in _sub_path_keys(r.get("path") or "")}
    with _active_lock:
        a = next(iter(_active.values()), None)
        sock = a.get("sock") if a else None
        cstate = a.get("custom_subs") if a else None
        if sock and isinstance(cstate, dict):
            for k, sid in list(cstate["map"].items()):
                if sid in gone_ids:
                    gone_keys.add(k)
                    cstate["map"].pop(k, None)
            for sid in gone_ids:
                cstate["delays"].pop(sid, None)
            if cstate.get("active") in gone_ids:
                cstate["active"] = None
    if not sock:
        return
    try:
        tlist = (mpv_ipc(sock, ["get_property", "track-list"]) or {}).get("data") or []
        for t in tlist:
            if t.get("type") == "sub" and t.get("external") and t.get("external-filename"):
                if any(k in gone_keys for k in _sub_path_keys(t["external-filename"])):
                    mpv_ipc(sock, ["sub-remove", t["id"]])
    except OSError:
        pass


def track_menu(data):
    """The remote's track picker: {"audio": [...], "sub": [...]}, each
    {id, lang, title, selected}."""
    out = {"audio": [], "sub": []}
    for t in data if isinstance(data, list) else ():
        if t.get("type") in out and not t.get("image"):
            out[t["type"]].append({"id": t.get("id"), "lang": t.get("lang"), "title": t.get("title"),
                                   "selected": bool(t.get("selected"))})
    return out


def read_live(sock_path, position=True):
    """What the phone remote shows: position and length (unless the
    caller has them), paused, volume and the tracks."""
    get = lambda prop: (mpv_ipc(sock_path, ["get_property", prop]) or {}).get("data")
    live = {"paused": get("pause"), "volume": get("volume"), "speed": get("speed"), "sub_delay": get("sub-delay")}
    if position:
        live.update(position=get("time-pos"), duration=get("duration"))
    data = get("track-list")
    live = {k: v for k, v in live.items() if isinstance(v, (int, float, bool))}
    return live, data


# The phone remote's buttons (Decision 43): action → how it checks its value.
CONTROLS = {"toggle": None, "seek": "number", "seek_to": "number", "volume": "number",
            "audio": "track", "sub": "track", "stop": None, "next": None,
            "skip": None, "speed": "number", "sub_delay": "number", "stop_after": "bool"}
# The last speed picked on the remote: later episodes start with it until
# it is changed again (kept while the hub runs).
_speed = {"value": 1.0}


def _segment_now(a, sock):
    """The opening/ending the session is inside right now, or None."""
    pos = (mpv_ipc(sock, ["get_property", "time-pos"]) or {}).get("data")
    if not isinstance(pos, (int, float)):
        return None
    return next((x for x in a.get("segments") or () if x["start"] - 1 <= pos < x["end"] - 1), None)


def control(action, value=None):
    """One remote button on the playing session (a file or an online
    episode — the same mpv socket either way). "next" finishes the episode
    the way the skip-credits hotkey does: watched, then auto-play next."""
    if action not in CONTROLS:
        return {"error": "unknown action — one of: %s" % ", ".join(CONTROLS)}
    kind = CONTROLS[action]
    if kind == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
        return {"error": "'value' must be a number"}
    if kind == "bool" and not isinstance(value, bool):
        return {"error": "'value' must be true or false"}
    if kind == "track" and not (value == "no" or (isinstance(value, int) and not isinstance(value, bool))):
        return {"error": "'value' must be a track id or \"no\""}
    with _active_lock:
        a = next(iter(_active.values()), None)
        sock = a.get("sock") if a else None
    if not sock:
        return {"error": "nothing is playing"}
    if action == "audio" and value == "no":
        return {"error": "audio can't be switched off"}
    if action == "stop_after":
        # Finish this episode, then no auto-play (checked when it ends).
        with _active_lock:
            a["stop_after"] = value
        return {"ok": True, "stop_after": value}
    if action == "skip":
        try:
            seg = _segment_now(a, sock)
        except OSError:
            return {"error": "mpv stopped answering"}
        if not seg:
            return {"error": "no opening or ending playing right now"}
        if seg.get("finish"):
            action, value = "next", None  # nothing after this ending: finish it like Enter does
        else:
            action, value, kind = "seek_to", seg["end"], "number"
    if action == "speed":
        value = _speed["value"] = round(max(0.25, min(4.0, value)), 2)
    if action == "sub_delay":
        value = round(max(-30.0, min(30.0, value)), 2)
    if kind == "number":
        value = max(0, min(130, value)) if action == "volume" else max(0, value) if action == "seek_to" else value
    cmd = {"toggle": ["cycle", "pause"],
           "seek": ["seek", value, "relative+exact"],  # keyframe jumps lose a separate sound track (TODO 371)
           "seek_to": ["seek", value, "absolute"],
           "volume": ["set_property", "volume", value],
           "audio": ["set_property", "aid", value],
           "sub": ["set_property", "sid", value],
           "speed": ["set_property", "speed", value],
           "sub_delay": ["set_property", "sub-delay", value],
           "stop": ["quit"], "next": ["quit"]}[action]
    try:
        if action == "next":
            system.ipc_marker(sock).touch()
        if action == "stop":
            close_player(sock)
        else:
            mpv_ipc(sock, cmd)
        if action in ("stop", "next"):
            return {"ok": True}
        live, data = read_live(sock)
    except OSError:
        return {"error": "mpv stopped answering"}
    with _active_lock:
        if a is next(iter(_active.values()), None):
            a.update(live)
            a["tracks"] = track_menu(data)
    return {"ok": True, **live, "tracks": track_menu(data)}


def slot_play(entry, x, ep_id):
    """What a franchise page slot plays when the chain comes from ep_id:
    (id, online?), or (None, False). After an online episode the chain stays
    online (Decision 103); crossing into an entry set to Online (TODO 324)
    also plays online; otherwise a local file wins."""
    on = (x.get("online") or {}).get("id") if entry["online"]["available"] else None
    loc = (x["local"].get("id") if isinstance(x.get("local"), dict) else x.get("id")) if x.get("local") else None
    prefer_on = entry["online"].get("source") == "online"
    same_entry_local = (not ep_id.startswith("stream:")
                        and any((s["local"].get("id") if isinstance(s.get("local"), dict) else s.get("id")) == ep_id
                                for s in entry.get("slots") or () if s.get("local")))
    if on and (ep_id.startswith("stream:") or not loc or (prefer_on and not same_entry_local)):
        return on, True
    return (loc, False) if loc else (None, False)


def next_up(ep_id):
    """What plays after ep_id, on its franchise page: {"id", "source"} with
    source "local" / "online", "missing" when the next episode exists but
    can't play (not on disk, not available online — id None), or None at
    the end. The next episode of the same entry, else the first of the next
    main season. Files and online episodes chain into each other (the last
    file of a season → the first episode not on disk, played online). An
    episode that can't play ends the chain rather than skipping ahead. A
    file that maps to no entry walks its folder instead."""
    end = {"id": None, "source": None}
    at = entry_of_episode(ep_id)
    if at:
        mid, n = at
        page = pages.franchise_view(mid, background=False)
        entries = page["entries"]
        e = next((x for x in entries if x["id"] == mid), None)
        if e:
            missing = {"id": None, "source": "missing"}

            def playable(entry, x):
                pid, online = slot_play(entry, x, ep_id)
                if pid and online:
                    return {"id": pid, "source": "online",
                            "show": page.get("title"), "label": f'{entry["label"]} · E{x["number"]}'}
                return {"id": pid, "source": "local"} if pid else missing

            # Aired on AniList but no slot (no ani-cli, nothing on disk):
            # it exists, it just can't play. Never skip ahead over a gap.
            aired = e.get("aired") or 0
            nxt = next((x for x in e["slots"] if x["number"] > n), None)
            if nxt:
                if isinstance(n, int) and isinstance(nxt["number"], int) and nxt["number"] > n + 1 and (not aired or n + 1 <= aired):
                    return missing
                return playable(e, nxt)
            if isinstance(n, int) and n < aired:
                return missing
            if e["group"] != "main":
                return end
            mains = [x for x in entries if x["group"] == "main"]
            later = mains[mains.index(e) + 1:]
            if not later:
                return end
            if later[0]["slots"]:
                first = later[0]["slots"][0]
                if isinstance(first["number"], (int, float)) and first["number"] > 1:
                    return missing
                out = playable(later[0], first)
                if out.get("id"):
                    out["next_season"] = True
                return out
            return missing if later[0].get("aired") else end
    s, ep = library.episode_by_id(ep_id)
    if not ep:
        return end
    sea = next((x for x in s["seasons"] if any(e["id"] == ep_id for e in x["episodes"])), None)
    if not sea:
        return end
    after = [e for e in sea["episodes"] if e["number"] > ep["number"]]
    if after:
        return {"id": min(after, key=lambda e: e["number"])["id"], "source": "local"}
    seasons = ordered_seasons(s)
    for nxt in seasons[seasons.index(sea) + 1:]:
        eps = sorted(nxt["episodes"], key=lambda e: e["number"])
        if eps:
            return {"id": eps[0]["id"], "source": "local"}
    return end


def next_season_play(ep_id, version=0):
    """First playable episode of the next main season after ep_id, for the
    completion popup's Continue button. Follows slot_play's source parity
    (Decision 103/123), or returns None when there is no playable sequel."""
    at = entry_of_episode(ep_id)
    if not at:
        return None
    mid, _ = at
    page = pages.franchise_view(mid, background=False)
    entries = page["entries"]
    e = next((x for x in entries if x["id"] == mid), None)
    if not e or e["group"] != "main":
        return None
    mains = [x for x in entries if x["group"] == "main"]
    later = mains[mains.index(e) + 1:]
    if not later or not later[0]["slots"]:
        return None
    nxt_entry = later[0]
    first = nxt_entry["slots"][0]
    if isinstance(first["number"], (int, float)) and first["number"] > 1:
        return None
    pid, online = slot_play(nxt_entry, first, ep_id)
    if not pid:
        return None
    out = {
        "id": pid,
        "source": "online" if online else "local",
        "media_id": nxt_entry["id"],
        "title": nxt_entry.get("title") or nxt_entry.get("label") or page.get("title") or "",
        "label": nxt_entry.get("label") or "",
        "format_label": nxt_entry.get("format_label") or "",
        "number": first.get("number"),
    }
    if version and not online:
        out["version"] = int(version)
    return out


# Next-episode prompt (TODO 10, Decision 2): when a file finishes and the
# next episode is online only, autoplay waits — the hub asks (with the VPN
# state) instead of silently fetching through ani-cli. Answered by playing
# it (start_play clears it) or POST /api/next-prompt/dismiss; served
# additively in /api/now for NEXT_PROMPT_TTL seconds.
NEXT_PROMPT_TTL = 1800
_next_prompt = {"id": None}


def next_prompt():
    p = dict(_next_prompt)
    return p if p["id"] and time.time() - p["ts"] < NEXT_PROMPT_TTL else None


def dismiss_next_prompt():
    _next_prompt["id"] = None


def _osd_fonts_dir():
    """Directory passed to mpv's --osd-fonts-dir. Usually bundled PLAYER_FONTS;
    when a custom uploaded subtitle font (`u:...`) is selected, combines
    PLAYER_FONTS and the uploaded font files into `<data>/osd-fonts` so OSD
    overlays (Easy-read with font='keep', plus player looks) can resolve both."""
    sub_f = settings.sub_font()
    if not sub_f.startswith("u:"):
        return PLAYER_FONTS
    user_dir = fonts.font_dir()
    if not user_dir.is_dir():
        return PLAYER_FONTS
    out = config.DATA / "osd-fonts"
    try:
        out.mkdir(parents=True, exist_ok=True)
        sources = {}
        for folder in (PLAYER_FONTS, user_dir):
            if folder.is_dir():
                for p in folder.iterdir():
                    if p.is_file() and p.suffix.lower() in (".ttf", ".otf"):
                        sources[p.name] = p
        for existing in list(out.iterdir()):
            if existing.name not in sources:
                try:
                    existing.unlink()
                except OSError:
                    pass
        for name, src in sources.items():
            dst = out / name
            if dst.is_symlink():
                try:
                    if dst.resolve() == src.resolve():
                        continue
                except OSError:
                    pass
                dst.unlink(missing_ok=True)
            elif dst.exists():
                try:
                    st_s, st_d = src.stat(), dst.stat()
                    if st_s.st_size == st_d.st_size and int(st_s.st_mtime) == int(st_d.st_mtime):
                        continue
                except OSError:
                    pass
                dst.unlink(missing_ok=True)
            try:
                os.symlink(src, dst)
            except OSError:
                shutil.copy2(src, dst)
        return out
    except OSError:
        return PLAYER_FONTS


def design_args(path=str):
    """The hub's player controls and their fonts (Decision 52), when
    Settings → mpv has them on. `path` turns a file into what the flag may
    hold; None leaves that flag out (ani-cli's whitespace rule)."""
    look = PLAYER_LOOKS[settings.player_look()]
    if settings.mpv_mode("mpv_design") != "on" or not look.exists():
        return []
    scripts = [path(x) for x in (look, PLAYER_MOUSE_LUA) if x.exists()]
    thumb_mode = settings.mpv_choice("mpv_thumb")
    thumb_script = path(PLAYER_THUMB_LUA) if thumb_mode != "off" and PLAYER_THUMB_LUA.exists() else None
    if thumb_script:
        scripts.append(thumb_script)
    fonts_dir = path(_osd_fonts_dir())
    out = [*(f"--script={x}" for x in scripts if x), *([f"--osd-fonts-dir={fonts_dir}"] if fonts_dir else [])]
    if thumb_script:
        out.extend((f"--script-opts-append=animehub_thumb-mode={thumb_mode}",
                    "--script-opts-append=thumbfast-spawn_first=no"))
    return out


_MOUSE_CHOICE_KEYS = ("mpv_click", "mpv_click_windowed", "mpv_double", "mpv_right", "mpv_right_double", "mpv_wheel")


def mouse_args(path=str):
    """Load player-mouse.lua independently when mpv_design is not 'on' so
    'Plain mpv' (design='off') and customized 'My config' (design='own') keep
    configured mouse/key settings while an untouched 'My config' (all 'own'
    with no moved keys) still leaves input.conf alone (Decision 74)."""
    mode = settings.mpv_mode("mpv_design")
    if mode == "on" or not PLAYER_MOUSE_LUA.exists():
        return []
    if mode == "own":
        has_mouse = any(settings.mpv_choice(k) != "own" for k in _MOUSE_CHOICE_KEYS)
        has_keys = bool(settings.key_overrides() or settings.key2_overrides())
        if not (has_mouse or has_keys):
            return []
    script = path(PLAYER_MOUSE_LUA)
    return [f"--script={script}"] if script else []


def wait_args(path=str):
    """The ring that turns while the picture stands still and nobody paused it
    (Decision 162). mpv's plain controls show nothing then either; a skin of
    the user's own (My config) has its own way."""
    design = settings.mpv_mode("mpv_design")
    script = path(PLAYER_WAIT_LUA) if design != "own" and PLAYER_WAIT_LUA.exists() else None
    if not script:
        return []
    look = [f"--script-opts-append=animehub_wait-look={settings.player_look()}"] if design == "on" else []
    return [f"--script={script}", *look]


def easy_read_args(path=str):
    """mpv script and initial options for Easy-read subtitles. Loaded for both
    local files and online streams (even with mpv_design off) so it works
    everywhere and can toggle live from Settings or the player menu."""
    if not SUB_EASYREAD_LUA.exists():
        return []
    script = path(SUB_EASYREAD_LUA)
    if not script:
        return []
    er = settings.easy_read_prefs()
    out = [
        f"--script={script}",
        f"--script-opts-append=animehub_easyread-on={'yes' if er['on'] else 'no'}",
        f"--script-opts-append=animehub_easyread-anchors={er['anchors']}",
        f"--script-opts-append=animehub_easyread-dim={'yes' if er['dim'] else 'no'}",
        f"--script-opts-append=animehub_easyread-font={er['font']}",
        f"--script-opts-append=animehub_easyread-tracking={er['tracking']}",
        f"--script-opts-append=animehub_easyread-contrast={'yes' if er['contrast'] else 'no'}",
    ]
    # When mpv_design is not 'on', design_args() doesn't pass --osd-fonts-dir,
    # so pass OSD fonts here so live toggling to Lexend/Atkinson (or keeping a
    # custom uploaded font) works without restarting mpv.
    if settings.mpv_mode("mpv_design") != "on":
        fdir = path(_osd_fonts_dir())
        if fdir:
            out.append(f"--osd-fonts-dir={fdir}")
    return out


def restyle_args(path=str):
    """The script behind "Restyle, keep signs": mpv has no mode of its own that
    gives styled dialogue the hub's look and leaves signs and songs alone."""
    if settings.mpv_choice("mpv_sub_styled") != "style" or not SUB_RESTYLE_LUA.exists():
        return []
    script = path(SUB_RESTYLE_LUA)
    return [f"--script={script}"] if script else []


def sync_easy_read():
    """Push Easy-read subtitle settings live to any running mpv window."""
    _tell_mpv("anime-hub-easyread", json.dumps(settings.easy_read_prefs()))


def sharp_args(path=str):
    """The script behind "Sharper video" (Decision 147). It comes along when
    it's off too: the player's own menu can turn it on."""
    if not PLAYER_SHARP_LUA.exists():
        return []
    rest = time.time() < _sharp_rest
    mode = "none" if rest else settings.mpv_choice("mpv_sharp")
    return [f"--script={path(PLAYER_SHARP_LUA)}", f"--script-opts-append=animehub_sharp-mode={mode}"]


# mpv crashes when the graphics memory runs out under its shaders (a game open
# beside it): libplacebo trips over the buffer it couldn't make. Until then the
# player starts without any, the user's own from mpv.conf too.
SHARP_REST = 600
_sharp_rest = 0.0


def _crashed(rc):
    """Exit codes of a crash, not of someone ending mpv: a signal, the shell's
    128 + signal (ani-cli runs mpv), or Windows' 0xC0000005 and its kind."""
    return -rc in (4, 6, 7, 8, 11) or rc - 128 in (4, 6, 7, 8, 11) or rc & 0xF0000000 == 0xC0000000 and rc != 0xC000013A  # closed with its console


def _reopen_plain(ep_id, pos, duration, version, expected_gen):
    """After a crash with shaders on: the episode again where it was, without
    them. False when they weren't the cause, or it can't be reopened."""
    global _sharp_rest
    mode = settings.mpv_choice("mpv_sharp")
    if time.time() < _sharp_rest or mode == "none" or mode == "off" and not system.mpv_conf_sets("glsl-shaders"):
        return False
    stream = ep_id.startswith("stream:")
    if stream and not settings.site_ok():
        return False
    _sharp_rest = time.time() + SHARP_REST
    util.log("the player crashed at %ds of %s, reopened without shaders" % (int(pos), ep_id))
    if duration > 0:
        save_position(ep_id, pos, duration)
    kw = {"expected_gen": expected_gen} if expected_gen is not None else {}
    r = streaming.start_stream(ep_id, cold=True, start=pos, **kw) if stream else start_play(ep_id, version, **kw)
    if isinstance(r, dict) and r.get("error"):
        _record_session_error(ep_id, r["error"])
    else:
        streaming._session_notice.update(msg="The player crashed and is back without Sharper video. The graphics memory may be full, for example from a game.", ts=time.time())
    return True


def _sharp_again():
    """Someone picked a level: the pause after a crash is over."""
    global _sharp_rest
    _sharp_rest = 0.0


def sync_sharp():
    """"Sharper video" picked in Settings, live in any running mpv window."""
    _sharp_again()
    _tell_mpv("anime-hub-sharp", settings.mpv_choice("mpv_sharp"))


def _tell_mpv(message, arg):
    with _active_lock:
        socks = [e.get("sock") for e in _active.values() if e.get("sock")]
    for sock in socks:
        try:
            mpv_ipc(sock, ["script-message", message, arg])
        except Exception:
            pass


_ACCENT = re.compile(r"#[0-9a-fA-F]{6}\Z")
# The show's colour from the app, kept while the hub runs so episodes that
# chain on by themselves keep it. show id → "#rrggbb".
_accents = {}


def remember_accent(ep_id, accent):
    """The colour the app shows for this episode's show (additive `accent`
    on /api/play). Only the app samples art, so nothing else knows it."""
    show = _accent_key(ep_id)
    if show is not None and isinstance(accent, str) and _ACCENT.match(accent):
        _accents[show] = accent


def _accent_key(ep_id):
    at = entry_of_episode(ep_id)
    return at[0] if at else ep_id


def episode_menu(ep_id):
    """The Episodes button's list: what can play in this episode's season,
    oldest first. [{"id", "number", "title", "watched", "online", "thumb"}]
    ("thumb": the show page's still, kept back like the title under hide_spoilers)."""
    at = entry_of_episode(ep_id)
    if at:
        page = pages.franchise_view(at[0], background=False)
        e = next((x for x in page["entries"] if x["id"] == at[0]), None)
        if e:
            hide = settings.automation_enabled("hide_spoilers")
            def keep(x, pid):
                return not (hide and pid != ep_id and x["id"] != ep_id and _unseen(x))
            picks = ((x, *slot_play(e, x, ep_id)) for x in e["slots"])
            return [{"id": pid, "number": x["number"], "watched": bool(x.get("watched")),
                     "title": x.get("title") if keep(x, pid) else None,
                     "online": online, "thumb": x.get("thumb") if keep(x, pid) else None}
                    for x, pid, online in picks if pid]
    s, ep = library.episode_by_id(ep_id)
    sea = next((x for x in s["seasons"] if any(e["id"] == ep_id for e in x["episodes"])), None) if ep else None
    return [{"id": x["id"], "number": x["number"], "title": None, "watched": bool(x.get("watched")),
             "online": False, "thumb": None}
            for x in sorted(sea["episodes"], key=lambda x: x["number"])] if sea else []


def _unseen(x):
    """Not watched and not started: hide_spoilers keeps its title back
    (Decision 57; the page's `spoils`)."""
    if x.get("watched"):
        return False
    length = x.get("duration")
    return not length or (x.get("position") or 0) / length <= 0.01


def send_info(proc, ep_id, sock_path):
    """Tell the hub's controls what's playing. Own thread and best effort,
    like send_skips: without it they show mpv's media title."""
    threading.Thread(target=_send_info, args=(proc, ep_id, sock_path), daemon=True).start()


# The sleep timer from mpv's Playback tab (Decision 53). Kept here, not in
# mpv: every episode is its own mpv, and the time runs across them.
_sleep = {"at": None, "minutes": 0}


def set_sleep(minutes):
    _sleep.update(at=time.time() + minutes * 60 if minutes else None, minutes=minutes)


def sleep_info():
    left = _sleep["at"] - time.time() if _sleep["at"] else None
    return {"minutes": _sleep["minutes"], "left": left} if left and left > 0 else None


def sleep_due():
    """True once, when the timer has run out."""
    if _sleep["at"] and time.time() >= _sleep["at"]:
        set_sleep(0)
        return True
    return False


THUMB_CACHE_MAX_DAYS = 14
THUMB_CACHE_MAX_BYTES = 150 * 1024 * 1024
THUMB_CACHE_MAX_DIRS = 30


def _thumb_cache_path(ep_id):
    if not isinstance(ep_id, str) or not ep_id.startswith("stream:"):
        return None
    key = hashlib.sha1(ep_id.encode("utf-8")).hexdigest()[:16]
    return config.THUMBS / key


def prune_thumb_cache(max_age_days=THUMB_CACHE_MAX_DAYS, max_bytes=THUMB_CACHE_MAX_BYTES,
                      max_dirs=THUMB_CACHE_MAX_DIRS):
    """Bound the persistent online seek-preview cache by age, count, and total size."""
    root = getattr(config, "THUMBS", None)
    if not root or not root.is_dir():
        return
    cutoff = time.time() - max_age_days * 86400
    entries = []
    try:
        children = list(root.iterdir())
    except OSError:
        return
    for d in children:
        if not d.is_dir():
            continue
        try:
            mtime = d.stat().st_mtime
            size = 0
            for f in d.iterdir():
                try:
                    st = f.stat()
                    size += st.st_size
                    if st.st_mtime > mtime:
                        mtime = st.st_mtime
                except OSError:
                    pass
        except OSError:
            continue
        if mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)
        else:
            entries.append((mtime, size, d))
    entries.sort(key=lambda item: item[0])  # oldest first
    total = sum(s for _, s, _ in entries)
    while entries and (total > max_bytes or len(entries) > max_dirs):
        _, size, d = entries.pop(0)
        shutil.rmtree(d, ignore_errors=True)
        total -= size


def thumb_cache_dir(ep_id, create=False):
    """Per-episode folder for watched online seek previews, or None for local files."""
    path = _thumb_cache_path(ep_id)
    if not path:
        return None
    if create:
        try:
            path.mkdir(parents=True, exist_ok=True)
            os.utime(path, None)
            threading.Thread(target=prune_thumb_cache, daemon=True).start()
        except OSError:
            return None
    return path


def clear_thumb_cache(ep_id):
    """Remove an online episode's persistent preview cache once finished."""
    path = _thumb_cache_path(ep_id)
    if path and path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _with_stills(episodes):
    """The list for mpv, each episode with its picture as a file ("still"):
    player-menus.lua can't load "thumb", an address of the web app."""
    out = []
    for x in episodes:
        name = (x.get("thumb") or "").removeprefix("/epimg/")
        file = config.EPIMGS / name if name and "/" not in name and name != x.get("thumb") else None
        out.append({**x, "still": str(file) if file and file.is_file() else None})
    return out


def _send_info(proc, ep_id, sock_path):
    try:
        episodes = _with_stills(episode_menu(ep_id))
        with _active_lock:
            entry = dict(_active.get(ep_id) or {})
        audio = audio_choice(ep_id, entry)
        tcache = None
        if ep_id.startswith("stream:") and settings.mpv_choice("mpv_thumb") == "all":
            p = thumb_cache_dir(ep_id, create=True)
            if p:
                tcache = str(p)
        with _active_lock:
            entry = _active.get(ep_id)
            if entry is None or entry.get("proc") is not proc:
                return
            entry["menu"] = {x["id"]: x for x in episodes}
            entry["audio"] = audio
            info = {"title": entry.get("show_title"), "episode": entry.get("label"), "current": ep_id,
                    "accent": _accents.get(_accent_key(ep_id)), "episodes": episodes,
                    "prefs": settings.player_prefs(), "sleep": sleep_info(), "audio": audio,
                    "thumb_cache": tcache, "easy_read": settings.easy_read_prefs()}
        mpv_ipc(sock_path, ["script-message", "anime-hub-info", json.dumps(info)])
    except Exception as exc:
        util.log("player info not sent: %s" % exc)


def _picked_episode(sock_path, menu):
    """The episode chosen in mpv's list (or its Previous button), left by
    skip-credits.lua in a file. Only ids the hub offered count."""
    go = system.ipc_go(sock_path)
    try:
        picked = go.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    go.unlink(missing_ok=True)
    return picked if picked in (menu or ()) else None


def _chain_to(ep_id, nxt, version, expected_gen=None):
    """Start nxt ({"id", "source", ...}) after ep_id, asking first where a
    click on Play would: a file going online, or AniSkip without a VPN."""
    if expected_gen is not None and play_gen() != expected_gen:
        return
    if nxt["source"] == "online" and not ep_id.startswith("stream:"):
        _next_prompt.update(id=nxt["id"], label=nxt.get("label"), show=nxt.get("show"),
                            kind="online", ts=time.time())
    elif nxt["id"]:
        carry_aniskip(ep_id, nxt["id"])
        if aniskip_question(nxt["id"]):
            if expected_gen is not None and play_gen() != expected_gen:
                return
            # No VPN and nobody answered yet: wait and ask, as above.
            _next_prompt.update(id=nxt["id"], label=nxt.get("label"), show=nxt.get("show"),
                                kind="aniskip", ts=time.time())
        else:
            # Nobody clicked, so nobody sees start_play's answer: a failure
            # (file gone, ani-cli or AniList unreachable) goes to /api/now.
            kw = {"expected_gen": expected_gen} if expected_gen is not None else {}
            r = start_play(nxt["id"], version, **kw)
            if isinstance(r, dict) and r.get("error"):
                _record_session_error(nxt["id"], r["error"])


def autoplay_next(ep_id, version=0, expected_gen=None):
    """Chain into the episode after ep_id, carrying the chosen file version
    (TODO 24): the same index into the next episode's parallel file list
    keeps the user's picked variant instead of resetting to the first one;
    start_play clamps it to what exists. Files and online episodes chain
    into each other along the franchise page (next_up) — but a file
    chaining into an online episode waits for the user (next-episode
    prompt)."""
    try:
        if expected_gen is not None and play_gen() != expected_gen:
            return
        nxt = next_up(ep_id)
        if expected_gen is not None and play_gen() != expected_gen:
            return
        # End of a season/release: pause for the completion popup instead of
        # auto-playing the next season (the popup offers a Continue button).
        if nxt.get("next_season"):
            return
        _chain_to(ep_id, nxt, version, expected_gen=expected_gen)
    except Exception as e:
        print(f"Autoplay: {e}", file=sys.stderr, flush=True)


def _owns_session(ep_id, proc):
    """Whether proc is still the registered session for ep_id — the
    generation guard every watcher effect goes through (TODO 24)."""
    with _active_lock:
        return _active.get(ep_id, {}).get("proc") is proc


def _session_state(ep_id, proc):
    """"own" (the registered session), "handoff" (its Sub/Dub switch is
    pending: it waits, without effects, to be ended or given its session
    back — _await_takeover) or "gone". One look under the lock, so a
    restore can't fall between the two questions."""
    with _active_lock:
        if _active.get(ep_id, {}).get("proc") is proc:
            return "own"
        return "handoff" if getattr(proc, "hub_handoff", False) is True else "gone"


def _record_session_error(ep_id, msg):
    with _active_lock:
        _session_error.update(ep_id=ep_id, error=msg, ts=time.time(), seq=_session_error.get("seq", 0) + 1)


# AniSkip without a VPN (Decision 39): the hub asks before a play click
# uses it. The answer is kept per episode: a yes for a while at the start
# (an online episode can take 90 s to start), and autoplay passes it on
# down the chain, yes or no. A chain with no answer yet that finds no VPN
# waits for one (the next-episode prompt, kind "aniskip").
_aniskip_answers = {}
GRANT_TTL = 600
# How old an answer may be when its episode ends and autoplay carries it
# on (a long movie still counts).
CHAIN_TTL = 4 * 3600


def answer_aniskip(ep_id, yes):
    _aniskip_answers[ep_id] = (bool(yes), time.time())


def carry_aniskip(from_id, to_id):
    yes, ts = _aniskip_answers.get(from_id, (None, 0))
    if yes is not None and time.time() - ts < CHAIN_TTL:
        answer_aniskip(to_id, yes)


def _vpn_missing():
    vpn = settings.vpn_status()
    return vpn["known"] and not vpn["active"]


def aniskip_question(ep_id):
    """Whether playing ep_id now needs the user's AniSkip answer first: on,
    the question switched on, no VPN, and no answer for this episode."""
    if not settings.automation_enabled("aniskip") or not settings.automation_enabled("aniskip_vpn_warn"):
        return False
    yes, ts = _aniskip_answers.get(ep_id, (None, 0))
    return (yes is None or time.time() - ts >= GRANT_TTL) and _vpn_missing()


def aniskip_allowed(ep_id):
    if not settings.automation_enabled("aniskip"):
        return False
    if not settings.automation_enabled("aniskip_vpn_warn") or not _vpn_missing():
        return True
    yes, ts = _aniskip_answers.get(ep_id, (False, 0))
    return yes and time.time() - ts < GRANT_TTL


def send_skips(proc, ep_id, sock_path, duration):
    """Hand mpv's skip script this episode's opening/ending ranges
    (Decision 39). Runs on its own thread: reading chapters and asking
    AniSkip must never hold up tracking. Best effort: a failure only means
    no ranges, and Enter keeps finishing the episode."""
    prefs = settings.skip_prefs()
    if all(mode == "off" for mode in prefs.values()):
        return
    threading.Thread(target=_send_skips, args=(proc, ep_id, sock_path, duration, prefs), daemon=True).start()


def _send_skips(proc, ep_id, sock_path, duration, prefs):
    try:
        chapters = (mpv_ipc(sock_path, ["get_property", "chapter-list"]) or {}).get("data")
        segs = skips.chapter_segments(chapters, duration, prefs)
        missing = [k for k in ("op", "ed") if prefs[k] != "off" and all(x["kind"] != k for x in segs)]
        # AniSkip only when the user switched it on (and, without a VPN, said
        # yes for this play), and only for a kind the chapters don't cover.
        hit = entry_of_episode(ep_id) if missing and aniskip_allowed(ep_id) else None
        if hit and isinstance(hit[1], int):
            mal = skips.mal_id(hit[0])
            segs = segs + skips.aniskip_segments(skips.aniskip_times(mal, hit[1], duration) if mal else None,
                                                 duration, prefs, missing)
        # The session may have ended or been replaced while AniSkip answered.
        if segs and _owns_session(ep_id, proc):
            mpv_ipc(sock_path, ["script-message", "anime-hub-segments", json.dumps({"segments": segs, "marks": settings.automation_enabled("mpv_marks")})])
            with _active_lock:  # the phone remote's "Skip opening" (Decision 43)
                entry = _active.get(ep_id)
                if entry is not None and entry.get("proc") is proc:
                    entry["segments"] = [{k: x[k] for k in ("kind", "start", "end", "finish") if k in x} for x in segs]
    except Exception as exc:
        util.log("skip ranges not sent: %s" % exc)


# How far into an episode the next one gets ready (parity row 4).
PREPARE_AT = 0.8


def watch_process(proc, ep_id, sock_path, startup=15, failure=None, keep=None):
    """Track one playback session over mpv's IPC socket. `startup` bounds
    the wait for the socket; `failure(rc)` words a session that ended
    before playback (stream sessions report ani-cli's own error).
    `keep(position)`: takes over a player that hid instead of quitting
    (keep-ready.lua). True when it did: the player outlives its session.
    Whatever goes wrong in here (a database error, a bug), the session
    never outlives its player: a ghost entry in _active would read as
    "playing" for good, and stop autoplay, preparing and the upscaler."""
    kept, over = False, threading.Event()
    if system.WINDOWS:
        threading.Thread(target=_tend_window, args=(proc, sock_path, ep_id, over), daemon=True).start()
    try:
        kept = bool(_watch(proc, ep_id, sock_path, startup, failure, keep))
    except Exception as exc:
        util.log("playback watcher for %s stopped: %s" % (ep_id, exc))
        try:
            proc.wait()  # the player is still the user's until it ends
        except Exception:
            pass
    finally:
        over.set()
        if not kept:
            anicli.anicli_release(proc)
            with _active_lock:
                if _active.get(ep_id, {}).get("proc") is proc:
                    _active.pop(ep_id, None)
            _remove_ipc_files(sock_path)
        with _active_lock:
            _closing.discard(sock_path)
    return kept


def _remove_ipc_files(sock_path):
    try:
        system.ipc_remove(sock_path)
        system.ipc_marker(sock_path).unlink(missing_ok=True)
        system.ipc_go(sock_path).unlink(missing_ok=True)
        system.ipc_eof(sock_path).unlink(missing_ok=True)
        system.ipc_played(sock_path).unlink(missing_ok=True)
        system.ipc_tried(sock_path).unlink(missing_ok=True)
        system.ipc_kept(sock_path).unlink(missing_ok=True)
        forget_start(sock_path)
    except OSError:
        pass


# How far a start is, for the app's Play button (Decision 152). mpv's socket
# answers long before its window shows, and then not at all while the picture
# is set up, so skip-credits.lua leaves two files beside the socket instead.
_coming = {"ep_id": None, "sock": None}  # a prepared player being shown: not in _active yet


def forget_start(sock_path):
    for p in (system.ipc_opened(sock_path), system.ipc_shown(sock_path)):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def coming(ep_id, sock_path):
    """A prepared player is about to show. One that was closed and kept has
    had its window before: that doesn't count."""
    try:
        system.ipc_shown(sock_path).unlink(missing_ok=True)
    except OSError:
        pass
    with _active_lock:
        _coming.update(ep_id=ep_id, sock=sock_path)


def came(sock_path):
    """It is in _active now, or won't come."""
    with _active_lock:
        if _coming["sock"] == sock_path:
            _coming.update(ep_id=None, sock=None)


def _entry_step(entry):
    """"wait", "open" (the window is next) or "shown", for a session (under
    _active_lock). Should the window never be told (mpv runs no scripts, or
    shows none), having a position for a while counts: longer when the script
    does run, since a slow stream has one before its first picture."""
    sock = entry.get("starts")
    if not sock or entry.get("up"):
        return "wait" if entry.get("loading") else "shown"
    opened = system.ipc_opened(sock).exists()
    if system.ipc_shown(sock).exists() or time.monotonic() - entry.get("seen", float("inf")) > (10 if opened else 1):
        entry["up"] = True
        return "shown"
    return "open" if opened else "wait"


def is_loading(entry):
    """Nothing to see of this session yet (under _active_lock)."""
    return _entry_step(entry) != "shown"


def start_step(ep_id):
    """How far this episode's start is; "" when it isn't starting or playing."""
    with _active_lock:
        if ep_id and _coming["ep_id"] == ep_id:
            sock = _coming["sock"]
            return ("shown" if system.ipc_shown(sock).exists()
                    else "open" if system.ipc_opened(sock).exists() else "wait")
        entry = _active.get(ep_id)
        return _entry_step(entry) if entry else ""


# Automatic reconnect when an online stream cuts off mid-episode (premature
# HLS EOF or stream error). Bounded so a genuinely broken stream never loops.
PREMATURE_LEFT = 15.0
PREMATURE_LONG_LEFT = 90.0
RECONNECT_REWIND = 3.0
RECONNECT_MAX = 2
RECONNECT_MIN_GAP = 30.0
RECONNECT_COOLDOWN = 60.0
_reconnect = {"ep_id": None, "pos": 0.0, "count": 0, "ts": 0.0, "in_flight": False}


def _classify_eof(last_time, duration, eof):
    """Resolve (dur, pos, left, premature) from the last polled position and
    skip-credits.lua's end-file marker. Long videos (e.g. movies) dropping with
    more than PREMATURE_LONG_LEFT remaining still count as premature even past 90%."""
    dur = duration
    if eof and not dur and isinstance(eof.get("dur"), (int, float)) and eof["dur"] > 0:
        dur = float(eof["dur"])
    pos = last_time
    if eof and isinstance(eof.get("pos"), (int, float)) and eof["pos"] > pos and (not dur or eof["pos"] <= dur + 1):
        pos = min(float(eof["pos"]), dur) if dur else float(eof["pos"])
    left = (dur - pos) if dur and dur > pos else 0.0
    premature = bool(dur and (left > PREMATURE_LONG_LEFT or (pos / dur < 0.9 and left > PREMATURE_LEFT)))
    return dur, pos, left, premature


def _note_manual_start(ep_id):
    with _active_lock:
        if not _reconnect.get("in_flight"):
            _reconnect.update(ep_id=None, pos=0.0, count=0, ts=0.0)


def _eof_marker(sock_path):
    """The end-file reason skip-credits.lua wrote on EOF or error, or None."""
    path = system.ipc_eof(sock_path)
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    path.unlink(missing_ok=True)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("reason") in ("eof", "error") else None


def _fmt_left(seconds):
    m = round(seconds / 60)
    return f"{m} min" if m >= 1 else f"{max(1, round(seconds))} s"


def _take_reconnect(ep_id, pos):
    """Consume one auto-reconnect slot for ep_id at pos, or return False when
    the retry budget is spent or playback barely moved since the last try."""
    now = time.time()
    with _active_lock:
        if _reconnect["ep_id"] == ep_id:
            if (_reconnect["count"] >= RECONNECT_MAX
                    or abs(pos - _reconnect["pos"]) < RECONNECT_MIN_GAP
                    or now - _reconnect["ts"] < RECONNECT_COOLDOWN):
                return False
            _reconnect.update(pos=pos, count=_reconnect["count"] + 1, ts=now)
        else:
            _reconnect.update(ep_id=ep_id, pos=pos, count=1, ts=now)
        return True


def _handle_premature_exit(ep_id, last_time, duration, rc, seen, eof, expected_gen=None, version=0):
    """Handle an episode ending mid-way without the user quitting: auto-reconnect
    once (when VPN allows) on a dropped online stream, else surface a clear error."""
    if expected_gen is not None and play_gen() != expected_gen:
        return
    if eof:
        dur, pos, left, premature = _classify_eof(last_time, duration, eof)
        if premature or (eof["reason"] == "error" and seen):
            left_note = f" with {_fmt_left(left)} left" if left > 0 else ""
            if ep_id.startswith("stream:"):
                if not settings.site_ok():
                    _record_session_error(
                        ep_id, f"The stream cut off{left_note} — VPN is off, so AnimeHub didn't reconnect.",
                    )
                    return
                if expected_gen is not None and play_gen() != expected_gen:
                    return
                if _take_reconnect(ep_id, pos):
                    util.log("stream %s cut off at %d/%ds (%s) — reconnecting" % (ep_id, int(pos), int(dur), eof["reason"]))
                    resume_pos = max(0.0, pos - RECONNECT_REWIND)
                    if dur > 0:
                        save_position(ep_id, resume_pos, dur)
                    streaming._session_notice.update(msg="Stream cut off — reconnecting…", ts=time.time())
                    with _active_lock:
                        _reconnect["in_flight"] = True
                    try:
                        kw = {"expected_gen": expected_gen} if expected_gen is not None else {}
                        r = streaming.start_stream(ep_id, cold=True, start=resume_pos, **kw)
                    finally:
                        with _active_lock:
                            _reconnect["in_flight"] = False
                    if isinstance(r, dict) and r.get("error"):
                        _record_session_error(ep_id, r["error"])
                    return
                util.log("stream %s cut off again at %d/%ds (%s)" % (ep_id, int(pos), int(dur), eof["reason"]))
                _record_session_error(ep_id, f"The stream cut off{left_note} — try playing again.")
                return
            util.log("playback %s stopped early at %d/%ds (%s)" % (ep_id, int(pos), int(dur), eof["reason"]))
            _record_session_error(
                ep_id, f"Playback stopped early{left_note} — the file may be incomplete or damaged.",
            )
            return
    if seen and rc not in (0, 4):
        if _crashed(rc) and _reopen_plain(ep_id, last_time, duration, version, expected_gen):
            return
        log_name = "anicli-stderr.log" if ep_id.startswith("stream:") else "mpv-stderr.log"
        _record_session_error(ep_id, f"The player stopped unexpectedly (exit code {rc}). See {log_name} in the data dir.")


_closing = set()  # sockets of players that hid, until they are kept (or ended)


def _window_title(ep_id):
    """What the player's window is called: "Show · S1 E2", a film by its name."""
    with _active_lock:
        entry = dict(_active.get(ep_id) or {})
    show, label = (" ".join((entry.get(k) or "").split()) for k in ("show_title", "label"))
    s, _ = library.episode_by_id(ep_id) if show else (None, None)
    if s and (s.get("movie") or s.get("kind") == "movie") and len(list(library.eps_of(s))) == 1:
        label = ""
    return " · ".join(x for x in (show, label.replace(" · ", " ")) if x)


def _name_window(sock_path, title):
    """Give mpv's window this title. A title= of the user's own stays: only
    mpv's default goes, or one of ours (a player that was kept). "$>": mpv
    takes the rest as it is, "${" in a name too."""
    now, own = ((mpv_ipc(sock_path, ["get_property", name]) or {}).get("data")
                for name in ("title", "option-info/title/default-value"))
    if title and isinstance(now, str) and (now == own or now.startswith("$>")):
        mpv_ipc(sock_path, ["set_property", "title", "$>" + title])


def _tend_window(proc, sock_path, ep_id, over, seconds=120):
    """Windows, for as long as the session runs (`over` ends it): mpv's window
    is Anime Hub's (name, icon, place in the taskbar) and comes to the front
    when it opens. mpv makes a new one when it changes how it draws: that gets
    the same, and the front only if the old one had it. A focus-on=never in the
    user's mpv.conf wins. Nothing in here may ever cost the user the episode."""
    from . import update  # needs settings; only where its folder matters
    window, front, title, named = None, True, None, False
    end = time.time() + seconds
    while proc.poll() is None and not over.is_set():
        try:
            if window:
                there = system.window_in_front(window)
                if there is None:
                    window, end = None, time.time() + seconds
                else:
                    front = there
                    over.wait(0.25)
                continue
            if time.time() > end:
                return
            if title is None:
                title = _window_title(ep_id)
            if not named:
                _name_window(sock_path, title)  # before there is a window to read it on
                named = True
            got = (mpv_ipc(sock_path, ["get_property", "window-id"]) or {}).get("data")
            if isinstance(got, int) and got:
                _name_window(sock_path, title)  # ani-cli may have gone on to another mpv
                try:
                    if not system.dress_window(got, update.ROOT / "AnimeHub.exe"):
                        util.log("mpv's window kept its own icon or taskbar place")
                except (OSError, AttributeError, ValueError) as exc:
                    util.log("mpv's window kept its own look: %s" % exc)
                if front and (mpv_ipc(sock_path, ["get_property", "focus-on"]) or {}).get("data") != "never" \
                        and not system.bring_to_front(got):
                    util.log("mpv's window didn't come to the front")
                window = got  # only now: a busy pipe on the way here means all of it again
                continue
        except OSError:
            pass  # no pipe yet
        except Exception as exc:
            util.log("mpv's window left alone: %s" % exc)
            return
        over.wait(0.1)


def _hid(sock_path):
    return system.ipc_kept(sock_path).exists()


def _rest(proc, sock_path, seconds):
    """Wait out a poll's interval. True when mpv exited or hid meanwhile."""
    end = time.time() + seconds
    while True:
        try:
            proc.wait(timeout=min(0.1, seconds))
            return True
        except subprocess.TimeoutExpired:
            if _hid(sock_path):
                return True
            if time.time() >= end:
                return False


def await_closing(seconds=3):
    """A click right after closing: let the closed player get to its place first."""
    end = time.time() + seconds
    while time.time() < end:
        with _active_lock:
            busy = bool(_closing) or any(a.get("sock") and _hid(a["sock"]) for a in _active.values())
        if not busy:
            return
        time.sleep(0.02)


def close_player(sock):
    """The app's Stop: the way the player's own close button goes."""
    keeps = (mpv_ipc(sock, ["get_property", "user-data/anime-hub/keeps"]) or {}).get("data")
    mpv_ipc(sock, ["script-message", "anime-hub-close"] if keeps is True else ["quit"])


def _watch(proc, ep_id, sock_path, startup, failure, keep=None):
    last_time = 0.0
    duration = 0.0
    # No position write until mpv has reported one: a stream (or a slow
    # file) answers on the socket while still buffering, and writing the
    # initial 0 then would erase the resume point if the user quits early.
    seen = False
    skips_sent = False
    customs_loaded = False
    has_custom_sub = False
    custom_subs = {"map": {}, "seen_ext": set(), "delays": {}, "active": None, "seeded": False}
    picks = {} if tracks.enabled() else None
    speed_set = False
    last_volume = sleep_seen = audio_seen = easy_seen = sharp_seen = None
    hole_logged = False
    prepared = False
    video_path = None
    with _active_lock:
        entry = _active.get(ep_id)
        if entry is not None and entry.get("proc") is proc:
            entry["custom_subs"] = custom_subs
            video_path = _local_video_path(ep_id, entry.get("version", 0))
            my_gen = entry.get("gen", _play_gen)
        else:
            my_gen = _play_gen
    deadline = time.time() + startup
    connected = False
    while time.time() < deadline and proc.poll() is None:
        if not system.ipc_ready(sock_path):
            time.sleep(0.25)
            continue
        try:
            mpv_ipc(sock_path, ["set_property", "pause", "false"])
            connected = True
            with _active_lock:
                entry = _active.get(ep_id)
                if entry is not None and entry.get("proc") is proc:
                    entry["loading"] = False
                    entry["sock"] = sock_path  # the phone remote's way in
            break
        except (FileNotFoundError, ConnectionRefusedError, socket.error):
            time.sleep(0.25)
    if connected:
        screenshots_folder(sock_path)
        try:
            nxt = next_up(ep_id)
            with _active_lock:
                entry = _active.get(ep_id)
                if entry is not None and entry.get("proc") is proc:
                    entry["next"] = {"source": None if nxt.get("next_season") else nxt["source"]}
        except Exception as exc:
            util.log("next-episode check failed: %s" % exc)
    if not connected and proc.poll() is not None and _owns_session(ep_id, proc):
        # mpv died before playback started (bad file, missing decoder…):
        # record it so the UI can explain the dead play click (TODO 24).
        rc = proc.wait()
        # A stream's failure handler may retry (dub → sub, re-match) and
        # answer None: the replacement session owns the outcome then.
        msg = failure(rc) if failure else (f"mpv exited before playback started "
                                           f"(exit code {rc}). See mpv-stderr.log in the data dir.")
        if msg:
            _record_session_error(ep_id, msg)
    elif (not connected and proc.poll() is None and not getattr(proc, "hub_retired", False)
          and _owns_session(ep_id, proc)):
        # Still no socket after `startup` seconds (ani-cli still looking,
        # mpv stuck): it is ended below; say so instead of going quiet.
        anicli.stop_process_group(proc, system.SIGKILL)
        _record_session_error(ep_id, f"The episode didn't start within {startup} s — try again.")
    if connected:
        missed = 0  # polls in a row mpv didn't answer: one is no reason to end the session
        need_init = False  # True while ani-cli switches mirrors before playback starts
        while proc.poll() is None:
            try:
                if need_init:
                    if not system.ipc_ready(sock_path):
                        if time.time() >= deadline:
                            break
                        try:
                            proc.wait(timeout=0.25)
                            break
                        except subprocess.TimeoutExpired:
                            continue
                    mpv_ipc(sock_path, ["set_property", "pause", "false"])
                    with _active_lock:
                        entry = _active.get(ep_id)
                        if entry is not None and entry.get("proc") is proc:
                            entry["loading"] = False
                            entry["sock"] = sock_path
                    screenshots_folder(sock_path)
                    need_init = False
                t = mpv_ipc(sock_path, ["get_property", "time-pos"])
                d = mpv_ipc(sock_path, ["get_property", "duration"])
                missed = 0
                if t and isinstance(t.get("data"), (int, float)):
                    last_time = t["data"]
                    if not seen:
                        seen = True
                        with _active_lock:
                            entry = _active.get(ep_id)
                            if entry is not None and entry.get("proc") is proc:
                                entry["seen"] = time.monotonic()
                        if ep_id.startswith("stream:"):
                            try:
                                system.ipc_played(sock_path).touch()
                            except OSError:
                                pass
                if d and isinstance(d.get("data"), (int, float)):
                    duration = d["data"]
                # Generation guard (TODO 24): a retired watcher must not write
                # the DB or the replacement's percentage — check ownership
                # immediately before every effect, not only at cleanup.
                state = _session_state(ep_id, proc)
                if state == "handoff":
                    # The other language is loading: this player stays,
                    # paused, until it plays (then this one ends) or fails
                    # (then this session is this player's again).
                    try:
                        proc.wait(timeout=0.5)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if state != "own":
                    break
                if not seen:
                    try:
                        proc.wait(timeout=0.5)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if not skips_sent and duration:
                    skips_sent = True
                    send_skips(proc, ep_id, sock_path, duration)
                    send_info(proc, ep_id, sock_path)
                if not customs_loaded:
                    customs_loaded = True
                    try:
                        has_custom_sub = load_custom_subs(sock_path, ep_id, custom_subs, look=bool(keep))
                    except Exception as exc:
                        util.log("custom subtitles load: %s" % exc)
                # Paused, volume and tracks for the phone remote; the
                # track-list also feeds the track memory.
                live, track_list = read_live(sock_path, position=False)
                live.update(position=last_time, duration=duration)
                if not speed_set:
                    speed_set = True
                    if _speed["value"] != 1.0 and live.get("speed") == 1.0:
                        mpv_ipc(sock_path, ["set_property", "speed", _speed["value"]])
                        live["speed"] = _speed["value"]
                elif isinstance(live.get("speed"), (int, float)):
                    _speed["value"] = live["speed"]  # also what mpv's own panel picked
                if isinstance(live.get("volume"), (int, float)):
                    last_volume = live["volume"]
                asked = (mpv_ipc(sock_path, ["get_property", "user-data/anime-hub/sleep"]) or {}).get("data")
                if isinstance(asked, (int, float)) and asked != sleep_seen:
                    sleep_seen = asked
                    set_sleep(int(asked))
                audio = (mpv_ipc(sock_path, ["get_property", "user-data/anime-hub/audio"]) or {}).get("data")
                if isinstance(audio, str) and audio != audio_seen:
                    audio_seen = audio
                    switch_audio(ep_id, proc, sock_path, audio.split(" ")[0])
                easy = (mpv_ipc(sock_path, ["get_property", "user-data/anime-hub/easyread"]) or {}).get("data")
                if isinstance(easy, str) and easy != easy_seen:
                    easy_seen = easy
                    try:
                        er_obj = json.loads(easy)
                    except ValueError:
                        er_obj = None
                    if isinstance(er_obj, dict):
                        if isinstance(er_obj.get("on"), bool):
                            settings.set_setting("mpv_sub_easy_read", "on" if er_obj["on"] else "off")
                        anc = er_obj.get("anchors")
                        if anc in settings.MPV_CHOICES["mpv_sub_er_anchors"][1]:
                            settings.set_setting("mpv_sub_er_anchors", anc)
                sharp = (mpv_ipc(sock_path, ["get_property", "user-data/anime-hub/sharp"]) or {}).get("data")
                if isinstance(sharp, str) and sharp != sharp_seen:
                    sharp_seen = sharp  # "light 2": the number tells the same pick twice apart
                    if sharp.split(" ")[0] in settings.MPV_CHOICES["mpv_sharp"][1]:
                        _sharp_again()
                        settings.set_setting("mpv_sharp", sharp.split(" ")[0])
                if ep_id.startswith("stream:") and not hole_logged:
                    if (mpv_ipc(sock_path, ["get_property", "user-data/anime-hub/stream-hole"]) or {}).get("data") is True:
                        hole_logged = True
                        util.log("stream %s skipped HLS segments during playback (rate limit or CDN error)" % ep_id)
                if sleep_due():
                    with _active_lock:
                        entry = _active.get(ep_id)
                        if entry is not None and entry.get("proc") is proc:
                            entry["stop_after"] = True
                    mpv_ipc(sock_path, ["quit"])
                try:
                    follow_custom_subs(sock_path, ep_id, custom_subs, track_list, live.get("sub_delay"), video_path)
                except Exception as exc:
                    util.log("custom subtitles watch: %s" % exc)
                if picks is not None:
                    try:
                        follow_tracks(sock_path, ep_id, picks, track_list,
                                      has_custom_sub=has_custom_sub, custom_subs=custom_subs)
                    except Exception as exc:
                        util.log("track memory: %s" % exc)
                        picks = None
                try:
                    place_subs(sock_path, custom_subs, track_list, ep_id)
                except Exception as exc:
                    util.log("subtitle positions: %s" % exc)
                if not prepared and duration and last_time / duration >= PREPARE_AT:
                    prepared = True
                    if settings.automation_enabled("prepare_online"):
                        threading.Thread(target=streaming.prepare_after, args=(ep_id,), daemon=True).start()
                save_position(ep_id, last_time, duration)
                with _active_lock:
                    entry = _active.get(ep_id)
                    if entry is not None and entry.get("proc") is proc:
                        entry["percent"] = (last_time / duration * 100) if duration else 0
                        entry["position"] = last_time
                        entry["duration"] = duration
                        entry.update(live)
                        entry["tracks"] = track_menu(track_list)
            except (FileNotFoundError, ConnectionRefusedError, socket.error) as exc:
                if ep_id.startswith("stream:") and not seen and not isinstance(exc, TimeoutError):
                    if time.time() >= deadline:
                        break
                    need_init = True
                    forget_start(sock_path)  # the next mirror's player starts over
                    with _active_lock:
                        entry = _active.get(ep_id)
                        if entry is not None and entry.get("proc") is proc:
                            entry["loading"] = True
                            entry["up"] = False
                            entry["sock"] = None
                    try:
                        proc.wait(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                missed += 1
                if missed >= 3:
                    break
            # Wait out the interval, but wake the instant mpv exits —
            # sleeping through it would delay the next episode by up to 2s.
            if keep:
                if _rest(proc, sock_path, 2):
                    break
                continue
            try:
                proc.wait(timeout=2)
                break
            except subprocess.TimeoutExpired:
                pass
    hid = bool(keep and seen and _hid(sock_path) and proc.poll() is None and _session_state(ep_id, proc) == "own")
    if hid:
        with _active_lock:
            _closing.add(sock_path)
        try:
            t = mpv_ipc(sock_path, ["get_property", "time-pos"])
            if t and isinstance(t.get("data"), (int, float)):
                last_time = t["data"]
                save_position(ep_id, last_time, duration)
        except OSError:
            pass
    try:
        # A player handing over to the other language stays until the new
        # one plays (switch_audio ends it), and no longer than that.
        rc = 0 if hid else proc.wait(timeout=SWITCH_TIMEOUT + 30 if getattr(proc, "hub_handoff", False) else 10)
    except subprocess.TimeoutExpired:
        anicli.stop_process_group(proc, system.SIGKILL)
        rc = proc.wait()
    if not hid:
        anicli.anicli_release(proc)
    # Supersession (TODO 24): start_play terminates the replaced mpv with
    # SIGTERM, so returncode -SIGTERM means this watcher was retired — its
    # replacement owns tracking now, and this session must have no effects
    # at all (the old bug: a retired watcher marked the episode watched at
    # its own 80 % and overwrote the new session's position).
    with _active_lock:
        retired = rc == -signal.SIGTERM or getattr(proc, "hub_retired", False)
        owns_now = _active.get(ep_id, {}).get("proc") is proc
    if connected and not seen and not retired and rc not in (0, 4) and owns_now:
        # mpv opened its socket, then failed before playing (a bad file, a
        # stream link that died): the same explanation, or the stream's
        # retry, as when it died before the socket. Exit 0 is the user
        # quitting while it loaded; 4 is mpv quitting on a signal.
        msg = failure(rc) if failure else (f"mpv exited before playback started "
                                           f"(exit code {rc}). See mpv-stderr.log in the data dir.")
        if msg:
            _record_session_error(ep_id, msg)
    # "Done with this episode": the last position we saw (or skip-credits.lua's
    # exact EOF position, which handles 2x-4x speed where a 2s poll sits >3s
    # before EOF) was within ~3s of the end, or the skip-credits marker (hotkey
    # quit). A premature cutoff or stream error skips finish_episode so we
    # never falsely mark watched, sync AniList, or fire a completion popup.
    marker = system.ipc_marker(sock_path)
    with _active_lock:
        retired = retired or getattr(proc, "hub_retired", False)
        entry = _active.get(ep_id, {})
        mine_entry = entry if entry.get("proc") is proc else {}
        menu, show, segs = mine_entry.get("menu"), mine_entry.get("show_title"), mine_entry.get("segments")
    picked = None if retired else _picked_episode(sock_path, menu)
    eof = None if retired else _eof_marker(sock_path)
    settings.remember_volume(last_volume)
    eof_dur, eof_pos, _, premature_eof = _classify_eof(last_time, duration, eof)
    premature_exit = bool(
        not retired and not picked and not marker.exists()
        and eof and (premature_eof or (eof["reason"] == "error" and seen))
    )
    if not retired and not premature_exit and eof and eof["reason"] == "eof" and eof_dur and eof_dur - eof_pos <= 3:
        if not duration:
            duration = eof_dur
        last_time = max(last_time, eof_pos)
    done = False if premature_exit else bool((duration and duration - last_time <= 3) or marker.exists())
    version = 0
    with _active_lock:
        entry = _active.get(ep_id, {})
        if entry.get("proc") is proc:
            version = entry.get("version", 0)
    finished = False
    if not retired and not premature_exit:
        finished = finish_episode(ep_id, last_time, duration, done, segments=segs, version=version)
        if finished:
            clear_thumb_cache(ep_id)
        from . import peersync  # here: peersync reaches player through library
        peersync.touched()  # a paired phone hears of it at once (Decision 99)
    owned = False
    with _active_lock:
        # A same-episode replay inserts a fresh entry under the same id while
        # this watcher is winding down; only remove our own generation.
        retired = retired or getattr(proc, "hub_retired", False)
        entry = _active.get(ep_id, {})
        stop_after = False
        if entry.get("proc") is proc:
            owned = True
            version = entry.get("version", 0)
            stop_after = bool(entry.get("stop_after"))
            my_gen = entry.get("gen", my_gen)
            _active.pop(ep_id, None)
        idle = not _active and _play_gen == my_gen
        do_picked = bool(picked) and not retired and idle
        do_autoplay = owned and bool(done) and not retired and not stop_after and idle
        do_premature = owned and not retired and not done and not picked and idle
    if do_picked:
        try:
            _chain_to(ep_id, {"id": picked, "source": "online" if menu[picked]["online"] else "local", "show": show,
                              "label": f'E{menu[picked]["number"]}'}, version, expected_gen=my_gen)
        except Exception as e:
            print(f"Episode pick: {e}", file=sys.stderr, flush=True)
    elif do_autoplay:
        autoplay_next(ep_id, version, expected_gen=my_gen)
    elif do_premature:
        _handle_premature_exit(ep_id, last_time, duration, rc, seen, eof, expected_gen=my_gen, version=version)
    if hid:
        # Out of _active first: a click from here on takes the kept player.
        if owned and not retired and not finished and keep(last_time):
            return True
        _end_hidden(proc, sock_path)
    if (keep and seen and owned and not retired and not finished and not done and not picked and not eof
            and not stop_after and rc in (0, 4) and idle and settings.automation_enabled("prepare_online")):
        streaming.prepare_episode(ep_id, prepare.PAGE_DELAY)  # closed midway and not kept: ready again at that spot
    _remove_ipc_files(sock_path)
    return False


def _end_hidden(proc, sock_path):
    """A player that hid and won't be kept."""
    try:
        mpv_ipc(sock_path, ["quit"])
        proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        anicli.stop_process_group(proc, system.SIGKILL)


def warm(ep_id):
    """The mouse rests on an episode on disk: look at its format and read its
    first and last piece, so a slow drive is awake and has them at the click."""
    ep = library.episode_by_id(ep_id)[1]
    path = library.abs_path((ep.get("files") or [{"path": ep["rel"]}])[0]["path"]) if ep else None
    if path is None:
        return
    try:
        looking = gpu.look(path)
        with open(path, "rb") as f:
            f.read(WARM_BYTES)
            f.seek(max(0, os.fstat(f.fileno()).st_size - WARM_BYTES // 8))
            f.read()
        gpu.plain(looking)
    except OSError:
        pass


WARM_BYTES = 16 * 1024 ** 2


def save_position(ep_id, position, duration):
    """The resume point while an episode plays (mpv's poll, the phone player)."""
    with database.db() as c:
        c.execute(
            """INSERT INTO episodes(id,position,duration,last_played) VALUES(?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET position=excluded.position,
               duration=CASE WHEN excluded.duration>0 THEN excluded.duration ELSE episodes.duration END,
               last_played=excluded.last_played""",
            (ep_id, position, duration, util.utc_stamp()),
        )


WATCHED_RATIO = 0.85


def in_ending(position, duration, segments):
    """True when `position` sits at or past the start of a known ending
    segment (chapters or AniSkip) in the second half of the episode."""
    if not position or not duration or not segments:
        return False
    for seg in segments:
        if seg.get("kind") == "ed":
            start = seg.get("start")
            if isinstance(start, (int, float)) and start >= duration * 0.5 and position >= start:
                return True
    return False


def _is_watched(last_time, duration, done, segments=None):
    if not duration:
        return False
    return bool(done or last_time / duration >= WATCHED_RATIO or in_ending(last_time, duration, segments))


def finish_episode(ep_id, last_time, duration, done, segments=None, version=0):
    """An episode stopped playing (mpv or the phone player): the watched
    rule, the completion popup and AniList, one place for both players.
    `done` = it reached its end (or the finish gesture). True if watched."""
    if not _is_watched(last_time, duration, done, segments):
        return False
    # Save >= 92% (duration) when marked watched below the 92% resume cutoff
    # (e.g. quitting during a long outro at 86-88%) so resume_seconds doesn't
    # keep the finished episode in Continue watching.
    pos_save = duration if last_time / duration < 0.92 else last_time
    with database.db() as c:
        c.execute(
            """INSERT INTO episodes(id,watched,last_played,position,duration) VALUES(?,?,datetime('now'),?,?)
               ON CONFLICT(id) DO UPDATE SET watched=1, position=excluded.position,
               duration=excluded.duration, last_played=excluded.last_played""",
            (ep_id, 1, pos_save, duration),
        )
    # Active rewatch run: record this episode BEFORE AniList sync so auto-track
    # sees this run's progress (and flips Completed -> Rewatching on E01).
    rw = None
    try:
        rw = progress.rewatch_record_finish(ep_id)
    except Exception as exc:
        util.log("rewatch update failed: %s" % exc)
    # Show-completion event (TODO 9, Decision 25): playback finishing the
    # matched release's last episode — natural EOF or the skip-credits
    # gesture both land here; manual marks never do. Rewatch replays
    # fire again by design (each is a new popup event).
    try:
        progress.completion_for_episode(ep_id, version=version)
    except Exception as exc:
        util.log("completion event failed: %s" % exc)
    # AniList automations (TODO 15, Decision 5): progress sync + optional
    # auto-add, playback-driven like the completion event, outbox-backed.
    try:
        progress.auto_track_after_play(ep_id)
    except Exception as exc:
        util.log("auto-track failed: %s" % exc)
    # After sync: if this finished the rewatch's last episode, close it and
    # chain to the next already-watched main season when one exists.
    if rw:
        try:
            progress.rewatch_maybe_complete(ep_id)
        except Exception as exc:
            util.log("rewatch completion failed: %s" % exc)
    return True


def resume_args(ep_id, from_start=False):
    """mpv's --start for an episode, or nothing. Resume rule (TODO 24), the
    one authoritative rule the UI mirrors: a saved position is a resume
    point whenever it is non-trivial (> 1 % of the episode — the frontend's
    resumable() uses exactly this), for unwatched rows including past the
    92 % strip cutoff, and for watched rows still below the cutoff; a
    finished row restarts. The old 60 s floor disagreed with the UI's
    Resume label in the 1–60 s zone."""
    pos = resume_seconds(ep_id, from_start)
    return [f"--start={int(pos // 60)}:{int(pos % 60)}"] if pos else []


def _slot_ids(ep_id):
    """Every episode id sharing ep_id's slot (local file + online twin), so
    resuming follows the source played last — matching pages.entry_slots."""
    ids = [ep_id]
    try:
        at = entry_of_episode(ep_id)
        if not at:
            return ids
        mid, n = at
        page = pages.franchise_view(mid, background=False)
        e = next((x for x in page["entries"] if x["id"] == mid), None)
        slot = next((x for x in e["slots"] if x["number"] == n), None) if e else None
        if slot:
            for src in (slot.get("local"), slot.get("online")):
                sid = src and src.get("id")
                if sid and sid not in ids:
                    ids.append(sid)
    except Exception as e:
        util.log("other copies of episode %s not found: %r" % (ep_id, e))
    return ids


def resume_seconds(ep_id, from_start=False):
    """Where an episode resumes (resume_args' rule), 0 = from the start."""
    if from_start:  # the episode menu's "Play from the start"; the saved point stays until playback moves past it
        return 0
    ids = _slot_ids(ep_id)
    marks = ",".join("?" for _ in ids)
    with database.db() as c:
        rows = c.execute(
            f"SELECT position, duration, watched, last_played FROM episodes WHERE id IN ({marks})",
            ids,
        ).fetchall()
    if not rows:
        return 0
    # Match pages.entry_slots: watched if any source is, position from the source played last.
    last = max(rows, key=lambda r: (r[3] or "", r[0] or 0))
    pos = last[0] or 0
    dur = last[1] or 0
    watched = any(bool(r[2]) for r in rows)
    if dur and pos / dur > 0.01 and (pos / dur < 0.92 or not watched):
        return pos
    return 0


def start_args(ep_id, from_start=False, handoff=None, start=None):
    """resume_args, or the spot the other language (or reconnect) takes over at."""
    if handoff:
        return [f"--start={max(0.0, handoff['start']):.2f}", *(["--fullscreen"] if handoff.get("fullscreen") else [])]
    if start is not None:
        return [f"--start={max(0.0, float(start)):.2f}"]
    return resume_args(ep_id, from_start)


def retire_session(proc, handoff=None):
    """Supersede a playback session (TODO 24): flag it for its watcher —
    an ani-cli session exits with its own code, not -SIGTERM — then stop
    its whole process group. The player a Sub/Dub switch replaces stays on
    screen, paused, until the new one plays (switch_audio)."""
    with _active_lock:
        proc.hub_retired = True
        if handoff and handoff.get("old") is proc:
            proc.hub_handoff = True
            return
    anicli.stop_process_group(proc)


def finish_superseded(old, new_ep_id, handoff=None):
    """S3-3: starting a *different* episode while one is already past the
    watched rule (e.g. in its credits) finishes the old episode before
    retiring it. Same-episode replays and Sub/Dub handoffs keep no-effects."""
    if not old or handoff:
        return False
    old_ep = old.get("ep_id")
    if not old_ep or old_ep == new_ep_id:
        return False
    pos = old.get("position") or 0
    dur = old.get("duration") or 0
    segs = old.get("segments")
    if not _is_watched(pos, dur, False, segs):
        return False
    ok = finish_episode(old_ep, pos, dur, False, segments=segs)
    if ok:
        clear_thumb_cache(old_ep)
        from . import peersync
        peersync.touched()
    return ok


def start_play(ep_id, version=0, from_start=False, handoff=None, expected_gen=None):
    if expected_gen is not None and play_gen() != expected_gen:
        return {"ok": False, "aborted": True}
    dismiss_next_prompt()  # playing anything answers the prompt
    if ep_id.startswith("stream:"):
        kw = {"expected_gen": expected_gen} if expected_gen is not None else {}
        return streaming.start_stream(ep_id, from_start=from_start, **kw)
    _note_manual_start(ep_id)
    s, ep = library.episode_by_id(ep_id)
    if not ep:
        return {"error": "unknown episode"}
    files = ep.get("files") or [{"path": ep["rel"], "label": "default"}]
    version = max(0, min(version, len(files) - 1))
    path = library.abs_path(files[version]["path"])
    if path is None or not path.exists():
        return {"error": "file missing"}
    looking = gpu.look(path)  # runs while the rest gets ready
    sock = ipc_socket_path()
    args = ["mpv", str(path), f"--input-ipc-server={sock}", *start_args(ep_id, from_start, handoff), *settings.mpv_flags()]
    # No --save-position-on-quit (TODO 24): the hub's IPC loop is the only
    # resume store. mpv's watch-later state would otherwise fight an
    # intentional restart/reset — a stale mpv-side position can override
    # the --start the hub decided on.
    if SKIP_CREDITS_LUA.exists():
        args.append(f"--script={SKIP_CREDITS_LUA}")
    args += easy_read_args()
    args += restyle_args()
    args += sharp_args()
    args += design_args()
    args += mouse_args()
    args += wait_args()
    args += gpu.args(plain_file=gpu.plain(looking))
    # One serialized transition (TODO 24): supersede → spawn → register.
    # Without the lock, concurrent play requests spawn two live mpv
    # processes and a watcher can reach auto-next mid-replacement.
    with _launch_lock:
        if expected_gen is not None and play_gen() != expected_gen:
            return {"ok": False, "aborted": True}
        my_gen = _bump_play_gen()
        with _active_lock:
            old = next(iter(_active.values()), None)
        if old:
            finish_superseded(old, ep_id, handoff)
            retire_session(old["proc"], handoff)

        def spawn():
            """mpv's stderr lands in mpv-stderr.log (best effort — a log
            problem must never look like an mpv problem), and the fd is
            closed right after spawn: the child keeps its inherited copy."""
            err_target = subprocess.DEVNULL
            log = None
            try:
                config.DATA.mkdir(parents=True, exist_ok=True)
                log = open(config.DATA / "mpv-stderr.log", "ab")
                log.write(f"\n=== {util.utc_stamp()}  {path}\n".encode())
                err_target = log
            except OSError:
                if log:
                    log.close()
                log = None
            try:
                return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=err_target,
                                        env={**os.environ, **mpv_env(sock)}, **system.detached())
            finally:
                if log:
                    log.close()

        try:
            proc = spawn()
        except FileNotFoundError:
            return {"error": "mpv was not found — install mpv and make sure it is on PATH."}
        except OSError as e:
            return {"error": f"mpv could not be started: {e}"}
        sea = next(x for x in s["seasons"] if any(e["id"] == ep_id for e in x["episodes"]))
        with _active_lock:
            _session_error.update(ep_id=None, error=None, ts=0.0)
            _active.clear()
            _active[ep_id] = {"proc": proc, "ep_id": ep_id, "show_title": s["title"],
                              "label": streaming.session_label(sea, ep), "percent": 0, "version": version,
                              "loading": True, "gen": my_gen, "starts": sock}
    threading.Thread(target=watch_process, args=(proc, ep_id, sock), daemon=True).start()
    return {"ok": True}


# Sub/Dub from inside the player (TODO 153). The Audio tab's pick reaches the
# hub through mpv's user-data (like the sleep timer). The look pauses at the
# pick (and plays on if the switch fails or is called off); the other
# language gets ready meanwhile, then the new player starts at the same spot
# and the old one stays on screen under a loading note until the new one plays. Online, ani-cli resolves the other language
# in a prepared run (Decision 49); for files, it is the episode's other
# version ("(Dub)", Decision 1's downloads). The pick sticks: online it is
# the show's Sub/Dub, for files the version autoplay carries on.
SWITCH_TIMEOUT = 90  # anicli.STREAM_STARTUP_TIMEOUT; anicli may still be loading here
SWITCH_REWIND = 5  # the new language starts this many seconds back, to pick up the line (Elias)
SWITCH_WORDS = {"sub": "Japanese audio", "dub": "English dub"}
_DUB_LABEL = re.compile(r"\bdub", re.I)


def file_mode(f):
    """A file version's audio: a "(Dub)"-style label means dub (the app's
    audio_kind reads it the same way)."""
    return "dub" if _DUB_LABEL.search(f.get("label") or "") else "sub"


def audio_choice(ep_id, entry):
    """The Audio tab's Sub/Dub pick: {"current", "options"}, or None when
    there is nothing to switch to. Online always offers both (whether a dub
    exists shows when it's picked); files only with both versions there."""
    if ep_id.startswith("stream:"):
        return {"current": entry.get("mode") or "sub", "options": list(anicli.STREAM_MODES)}
    s, ep = library.episode_by_id(ep_id)
    kinds = [file_mode(f) for f in ((ep or {}).get("files") or [])]
    if "sub" not in kinds or "dub" not in kinds:
        return None
    return {"current": kinds[max(0, min(entry.get("version", 0), len(kinds) - 1))], "options": ["sub", "dub"]}


def _tell_switch(sock, state, text=""):
    """The loading note in mpv (skip-credits.lua draws it; the looks mark
    the pick). state: loading, failed or off."""
    try:
        mpv_ipc(sock, ["script-message", "anime-hub-switch", json.dumps({"state": state, "text": text})])
    except OSError:
        pass


def _switch_wanted(ep_id, proc, want):
    with _active_lock:
        entry = _active.get(ep_id)
        return entry is not None and entry.get("proc") is proc and entry.get("switch") == want


def switch_audio(ep_id, proc, sock, want):
    """The pick from mpv's Audio tab. One switch at a time; picking what
    already plays while the other loads calls it off."""
    with _active_lock:
        entry = _active.get(ep_id)
        if entry is None or entry.get("proc") is not proc:
            return
        choice = entry.get("audio")
        if not choice or want not in choice["options"] or want == entry.get("switch"):
            return
        cancel = want == choice["current"]
        if cancel and not entry.get("switch"):
            return
        entry["switch"] = None if cancel else want
    if cancel:
        _tell_switch(sock, "off")
        return
    threading.Thread(target=_switch, args=(ep_id, proc, sock, want), daemon=True).start()


def _switch(ep_id, proc, sock, want):
    words = SWITCH_WORDS[want]
    _tell_switch(sock, "loading", f"Loading the {words}…")
    online = ep_id.startswith("stream:")
    slot = version = None
    try:
        if online:
            got = streaming.ready_language(ep_id, want, lambda: _switch_wanted(ep_id, proc, want))
            if got is None:
                return  # called off
            if got.get("error"):
                _tell_switch(sock, "failed", got["error"])
                return
            slot = got.get("slot")
        else:
            s, ep = library.episode_by_id(ep_id)
            files = (ep or {}).get("files") or []
            version = next((i for i, f in enumerate(files) if file_mode(f) == want), None)
            if version is None:
                _tell_switch(sock, "failed", f"No {words} file for this episode.")
                return
        if not _switch_wanted(ep_id, proc, want):
            return
        live = {}
        for prop in ("time-pos", "fullscreen", "pause"):
            live[prop] = (mpv_ipc(sock, ["get_property", prop]) or {}).get("data")
        if not isinstance(live["time-pos"], (int, float)):
            _tell_switch(sock, "failed", "The player didn't say where it is — try again.")
            return
        was_paused = live["pause"] is True
        start = max(0.0, live["time-pos"] - SWITCH_REWIND)
        handoff = {"slot": slot, "start": start, "fullscreen": live["fullscreen"] is True, "old": proc}
        with _active_lock:  # what this player gets back if the other language fails
            saved = dict(_active.get(ep_id) or {})
        if saved.get("proc") is not proc:
            return
        mpv_ipc(sock, ["set_property", "pause", True])
        slot = None  # start_stream owns it now
        if online:
            r = streaming.start_stream(ep_id, want, handoff=handoff)
        else:
            r = start_play(ep_id, version, handoff=handoff)
        if handoff.get("slot"):
            prepare.end(handoff["slot"])
        if r.get("error"):
            if _owns_session(ep_id, proc):  # still the one playing: it carries on
                proc.hub_retired = proc.hub_handoff = False
                if not was_paused:
                    mpv_ipc(sock, ["set_property", "pause", False])
            _tell_switch(sock, "failed", r["error"])
            return
        outcome = _await_takeover(ep_id, proc, saved)
        if outcome == "kept":
            # The other language ended or never played: this one plays on.
            kept = SWITCH_WORDS["sub" if want == "dub" else "dub"]
            text = f"Couldn't switch to the {words} — kept the {kept} playing."
            if not was_paused:
                mpv_ipc(sock, ["set_property", "pause", False])
            _tell_switch(sock, "failed", text)
            streaming._session_notice.update(msg=text, ts=time.time())
        elif online and outcome == "played":
            mid = streaming.stream_media_id(ep_id)
            if mid:
                streaming.stream_set_mode(mid, want)
                streaming.relist(mid)
    except Exception as exc:
        util.log("sub/dub switch failed: %s" % exc)
        _tell_switch(sock, "failed", f"Couldn't switch to the {words}.")
    finally:
        if slot:
            prepare.end(slot)
        with _active_lock:
            entry = _active.get(ep_id)
            if entry is not None and entry.get("proc") is proc:
                entry["switch"] = None


def _await_takeover(ep_id, old, saved=None):
    """End the old player once the new one plays: "played". If the new one
    ends or doesn't play within SWITCH_TIMEOUT, the old one, still paused
    on screen, gets its session back (saved: its _active entry from before
    the switch) and plays on: "kept". Without `saved`, or once anything
    else was started meanwhile ("superseded"), the old one ends."""
    deadline = time.time() + SWITCH_TIMEOUT
    new, outcome, kept = None, "failed", False
    try:
        while time.time() < deadline:
            if old.poll() is not None:
                outcome = "old ended"
                break
            with _active_lock:
                others = any(k != ep_id for k in _active)
                entry = dict(_active.get(ep_id) or {})
            cur = entry.get("proc")
            if cur is old:  # already its session again
                outcome, kept = "kept", True
                break
            if others or (new is not None and cur is not None and cur is not new):
                outcome = "superseded"  # another click (or episode) took over
                break
            if cur is None or cur.poll() is not None:
                new = new if new is not None else cur
                break  # the new one ended before it played
            new = cur
            if entry.get("sock"):
                try:
                    t = (mpv_ipc(entry["sock"], ["get_property", "time-pos"]) or {}).get("data")
                except OSError:
                    t = None
                if isinstance(t, (int, float)):
                    outcome = "played"
                    break
            time.sleep(0.25)
        if outcome == "failed" and saved is not None:
            kept = _restore(ep_id, old, new, saved)
        return "kept" if kept else outcome
    finally:
        if not kept:
            anicli.stop_process_group(old)


def _restore(ep_id, old, new, saved):
    """Give a failed switch's session back to the old player: its entry
    (socket, menu, tracks) as it was, so /api/now, the phone remote,
    progress and autoplay follow it again, and its watcher (waiting in
    "handoff") carries on. The new run is retired and ended. False when
    something else started meanwhile, or the old player is gone."""
    with _launch_lock:
        with _active_lock:
            if new is None:  # not seen yet: the run registered for this episode
                new = (_active.get(ep_id) or {}).get("proc")
            if (new is old or old.poll() is not None
                    or any(e.get("proc") is not new for e in _active.values())):
                return False
            if new is not None:
                new.hub_retired = True
            old.hub_retired = old.hub_handoff = False
            _active.clear()
            _active[ep_id] = dict(saved, switch=None, loading=False, gen=_play_gen)
            if _session_error["ep_id"] == ep_id:  # the new run's failure is no failure of what plays
                _session_error.update(ep_id=None, error=None, ts=0.0)
        if new is not None and new.poll() is None:
            anicli.stop_process_group(new, system.SIGKILL)
    return True
