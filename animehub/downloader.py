"""The ani-cli download queue."""

import json
import os
import re
import signal
import subprocess
import threading
from pathlib import Path

from . import android, anicli, damage, database, library, metadata, phoneplay, settings, streaming, subread, subtitles, system, util
from .config import config


# Downloads: one ani-cli -d at a time, into the library folder, so a
# finished episode simply becomes a file the next scan picks up.
_dl_cv = threading.Condition()
_downloads = []
_dl_state = {"seq": 0, "worker": None}
# Seconds a cancelled download gets to stop on SIGTERM before it is killed.
CANCEL_GRACE = 5.0


def _folder_owned_by_other(dest, media_id, scan):
    """True when `dest` already belongs to another show (matched/pinned to a
    different media_id, or already holding video files while entry_files found
    nothing for `media_id`). Prevents remakes and case-colliding Windows names
    from writing into an existing show's folder."""
    rel = library.rel_of(dest)
    if not rel:
        return False
    norm = os.path.normcase(rel)
    overrides = metadata.load_overrides()
    for key, ov in overrides.items():
        if isinstance(ov, dict) and os.path.normcase(str(key)) == norm:
            aid = ov.get("anilistId")
            if aid is not None:
                return int(aid) != int(media_id)
    for s in scan or ():
        if os.path.normcase(s.get("path") or "") != norm:
            continue
        with database.db() as c:
            row = c.execute("SELECT anilist_id FROM shows_meta WHERE show_id=?", (s["id"],)).fetchone()
            pins = [r[0] for r in c.execute(
                "SELECT media_id FROM season_releases WHERE show_id=? AND source='manual' AND media_id IS NOT NULL",
                (s["id"],))]
        if row and row[0] is not None:
            if int(row[0]) == int(media_id) or int(media_id) in pins:
                return False
            return True
        if pins:
            return int(media_id) not in pins
        return True  # scanned folder already holds videos not belonging to this release
    if dest.is_dir():
        try:
            for p in dest.rglob("*"):
                if p.is_file() and p.suffix.lower() in library.VIDEO_EXTS:
                    return True
        except OSError:
            pass
    return False


def _release_year(link):
    meta = link.get("meta") or {}
    y = meta.get("year") or (meta.get("startDate") or {}).get("year")
    if y:
        return y
    hit = database.cache_get_ts(f"release:v1:{link['media_id']}")
    if hit and isinstance(hit[0], dict):
        m = hit[0].get("media") or {}
        y = (m.get("startDate") or {}).get("year")
        if y:
            return y
    return None


def stream_download_dir(link, scan):
    """Where a release's downloads go: the folder season its files are in
    (entry_files), else a folder named after the release (disambiguated when
    that folder already belongs to another show, e.g. a remake)."""
    if config.LIBRARY is None:
        raise anicli.AniCliError("Choose a library folder in Settings first — downloads are saved there.")
    home = streaming.entry_files(scan, link["media_id"])[1]
    # Where the show lives — main or an extra folder (Decision 42); a new show goes to the main one.
    if home and home not in {r for _, r in library.roots()}:
        return home
    if not config.LIBRARY.is_dir():
        raise anicli.AniCliError(f"The library folder {config.LIBRARY} is not accessible right now.")
    name = link["meta"].get("title") or link["title"] or link["query"]
    # Plain quotes, as people type folder names (AniList titles use ’ “ ”).
    name = name.translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'}))
    name = " ".join(system.folder_name(name).split()).lstrip(".") or f"anilist-{link['media_id']}"
    dest = config.LIBRARY / name
    if not _folder_owned_by_other(dest, link["media_id"], scan):
        return dest
    year = _release_year(link)
    if year:
        by_year = config.LIBRARY / f"{name} ({year})"
        if not _folder_owned_by_other(by_year, link["media_id"], scan):
            return by_year
    return config.LIBRARY / f"{name} [anilist-{link['media_id']}]"


def downloads_payload():
    with _dl_cv:
        return [{k: v for k, v in j.items() if k not in ("proc", "cancel")} for j in _downloads]


# The Android app saves into the library folder on the phone's storage
# (TODO 249), which needs Android's "All files access" and a chosen folder.
NO_FILES = ("Downloads are saved into your library folder, so Anime Hub needs Android's file access. "
            "Allow it in Settings → Library.")
NO_LIBRARY = "Choose a library folder in Settings first — downloads are saved there."


def active_numbers(media_id):
    """Episode numbers of a release that are queued or downloading now."""
    with _dl_cv:
        return {streaming._stream_num(j["token"]) for j in _downloads
                if j["media_id"] == media_id and j["status"] in ("queued", "running")}


def not_ready():
    """Android: what is missing before anything can be downloaded, as an answer
    for the page. None when nothing is."""
    if system.ANDROID:
        if not android.files_ok():
            return {"error": NO_FILES, "dl_setup": "files"}
        if config.LIBRARY is None or not config.LIBRARY.is_dir():
            return {"error": NO_LIBRARY if config.LIBRARY is None
                    else f"The library folder {config.LIBRARY} is not accessible right now.",
                    "dl_setup": "library"}
        st = android.dl_check(dest=config.LIBRARY)
        if st.get("problem"):
            return {"error": st["problem"], "dl_setup": "termux"}
        if st.get("checked") and not (st.get("ytdlp") or st.get("ffmpeg")):
            return {"error": android.NO_DL_TOOLS, "dl_setup": "tools"}
        if st.get("checked") and not st.get("storage"):
            return {"error": android.NO_STORAGE, "dl_setup": "storage"}
    return None


def _start_worker():
    """Caller must hold _dl_cv."""
    if _dl_state["worker"] is None:
        _dl_state["worker"] = threading.Thread(target=_dl_loop, daemon=True)
        _dl_state["worker"].start()


def enqueue_fixes(jobs):
    """Queue new copies of damaged files (damage.fix). How many were added."""
    added = 0
    with _dl_cv:
        busy = {j["fix"]["path"] for j in _downloads if j.get("fix") and j["status"] in ("queued", "running")}
        for job in jobs:
            path = job["fix"]["path"]
            if path in busy:
                continue
            busy.add(path)
            _downloads[:] = [j for j in _downloads if not ((j.get("fix") or {}).get("path") == path and j["status"] == "failed")]
            _dl_state["seq"] += 1
            _downloads.append({"id": _dl_state["seq"], **job, "status": "queued", "percent": 0, "error": None})
            added += 1
        if added:
            _start_worker()
        _dl_cv.notify_all()
    return added


def download_enqueue(media_id, tokens, auto=False):
    """Queue episodes. auto=True: nobody clicked (autodl.py); additive in the
    payload, and a new try takes the place of its failed row."""
    err = not_ready()
    if err:
        return err
    try:
        link = streaming.stream_autolink(media_id)
    except anicli.AniCliError as e:
        return anicli.error_dict(e, streaming.reach_error(str(e)) or str(e))
    scan = library.scan_library()
    library.merge_db(scan)
    try:
        dest = stream_download_dir(link, scan)
    except anicli.AniCliError as e:
        return {"error": str(e)}
    on_disk = set(streaming.entry_files(scan, media_id)[0])
    title = link["meta"].get("title") or link["title"] or link["query"]
    added = 0
    with _dl_cv:
        busy = {(j["media_id"], j["token"]) for j in _downloads if j["status"] in ("queued", "running")}
        for token in tokens:
            if token not in link["episodes"] or (media_id, token) in busy or streaming._stream_num(token) in on_disk:
                continue
            busy.add((media_id, token))
            if auto:
                _downloads[:] = [j for j in _downloads if not (
                    j["media_id"] == media_id and j["token"] == token and j["status"] == "failed")]
            _dl_state["seq"] += 1
            _downloads.append({"id": _dl_state["seq"], "media_id": media_id, "token": token,
                               "mode": link["mode"],
                               "show": title, "show_id": f"aid:{media_id}", "dest": str(dest),
                               "status": "queued", "percent": 0, "error": None,
                               **({"auto": True} if auto else {})})
            added += 1
        if added:
            _start_worker()
        _dl_cv.notify_all()
    return {"ok": True, "queued": added, "dest": str(dest)}


def download_cancel(job_id):
    with _dl_cv:
        job = next((j for j in _downloads if j["id"] == job_id), None)
        if not job:
            return {"error": "unknown download"}
        dropped = [job] if job["status"] == "queued" else []
        if dropped:
            job["status"] = "cancelled"
        elif job["status"] == "running":
            job["cancel"] = True
            if job.get("proc"):
                _dl_stop(job, job["proc"])
        left = _left_after(dropped)
    if dropped:
        _settled(job, "cancelled")
    _notify_cancelled(left)
    return {"ok": True}


def download_cancel_many(job_ids):
    """Cancel several queued/running downloads in one atomic pass (TODO 249)."""
    want = set(job_ids)
    cancelled, dropped = 0, []
    with _dl_cv:
        for job in _downloads:
            if job["id"] not in want:
                continue
            if job["status"] == "queued":
                job["status"] = "cancelled"
                dropped.append(job)
                cancelled += 1
            elif job["status"] == "running":
                job["cancel"] = True
                if job.get("proc"):
                    _dl_stop(job, job["proc"])
                cancelled += 1
        left = _left_after(dropped)
    for job in dropped:
        _settled(job, "cancelled")
    _notify_cancelled(left)
    return {"ok": True, "cancelled": cancelled}


def _dl_stop(job, proc):
    """Ask the run to stop (SIGTERM to its group); one that is still going
    after CANCEL_GRACE is killed, so _dl_fetch's read never waits forever
    on a yt-dlp/ffmpeg that ignores the polite signal."""
    anicli.stop_process_group(proc)

    def force():
        with _dl_cv:
            still = job.get("proc") is proc
        if still:
            anicli.stop_process_group(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
    timer = threading.Timer(CANCEL_GRACE, force)
    timer.daemon = True
    timer.start()


def download_clear():
    with _dl_cv:
        _downloads[:] = [j for j in _downloads if j["status"] in ("queued", "running")]
    return {"ok": True}


def _remaining_for_show(media_id, exclude_job=None):
    """Caller must hold _dl_cv."""
    return sum(
        1 for j in _downloads
        if j is not exclude_job
        and j.get("media_id") == media_id
        and j.get("status") in ("queued", "running")
    )


def _settled(job, status):
    """Tell the automatic downloads how an episode ended. True: a failed one
    is tried again by itself."""
    if job.get("fix"):
        return False
    from . import autodl  # it imports this module
    return autodl.on_end(job, status)


def _left_after(dropped):
    """One (job, episodes still coming) per show. Caller must hold _dl_cv."""
    return [(dict(j), _remaining_for_show(m)) for m, j in {j.get("media_id"): j for j in dropped}.items()]


def _notify_cancelled(left):
    for job, remaining in left:
        _notify_download(job, None, remaining)


def _notify_download(job, ok, remaining):
    try:
        from . import notify
        if ok is not None and _settled(job, "done" if ok else "failed"):  # None: cancelled, settled by the caller
            ok = None  # nothing to tell yet
            with _dl_cv:
                row = next((j for j in _downloads if j["id"] == job["id"]), None)
                if row and row["status"] == "failed":
                    row["error"] = f"{(row.get('error') or 'It failed').rstrip('.')}. Trying again later."
        notify.on_download_event(job, ok, remaining_for_show=remaining)
    except Exception as e:
        util.log("download notify failed: %s" % e)


def _dl_loop():
    while True:
        with _dl_cv:
            job = None
            while job is None:
                job = next((j for j in _downloads if j["status"] == "queued"), None)
                if job is None:
                    _dl_cv.wait()
            job["status"] = "running"
        try:
            _dl_run(job)
        except Exception as e:
            util.log("download failed: %s" % e)
            with _dl_cv:
                job.pop("proc", None)
                job.update(status="failed", error=str(e))
                rem = _remaining_for_show(job.get("media_id"), exclude_job=job)
                snap = dict(job)
            _notify_download(snap, False, rem)


def _dl_video(n, token):
    """Whether `n` is the episode's video file, in any video format."""
    base, ext = os.path.splitext(n)
    return ext.lower() in library.VIDEO_EXTS and base.endswith(f" Episode {token}")


def _dl_has_file(dest, token):
    try:
        for n in os.listdir(dest):
            if _dl_video(n, token):
                try:
                    if (dest / n).stat().st_size > 0:
                        return True
                except OSError:
                    pass
        return False
    except OSError:
        return False


def _dl_file(dest, token, dub=False):
    """The episode's video file in `dest`, or None."""
    ends = f" Episode {token}" + (" (Dub)" if dub else "")
    try:
        return next((dest / n for n in sorted(os.listdir(dest)) if os.path.splitext(n)[0].endswith(ends)
                     and os.path.splitext(n)[1].lower() in library.VIDEO_EXTS), None)
    except OSError:
        return None


def _dl_mark_dub(dest, token):
    """ani-cli names sub and dub downloads alike; a "(Dub)" suffix makes the
    dub its own version of the episode (scan reads "(...)" as a version
    label) and keeps a later sub download from overwriting it."""
    for n in os.listdir(dest):
        if _dl_video(n, token):
            base, ext = os.path.splitext(n)
            target = dest / (base + " (Dub)" + ext)
            if not target.exists():
                os.replace(dest / n, target)
                # Its subtitle goes along, or it would sit beside no video.
                sub, sub_target = dest / (base + ".vtt"), dest / (base + " (Dub).vtt")
                if sub.is_file() and not sub_target.exists():
                    try:
                        os.replace(sub, sub_target)
                    except OSError:
                        pass
            return


def _dl_full_subs(job, dest, mode):
    """A download whose subtitle file holds only the signs (or the dub's
    script) gets another server's, if ani-cli offers one."""
    video = _dl_file(dest, job["token"])
    sub = video.with_suffix(".vtt") if video else None
    ep_id = f"stream:{job['media_id']}:{job['token']}"
    try:
        if sub and sub.is_file():
            full = subread.for_episode(ep_id, mode, _dl_cues(sub),
                                       lambda: (phoneplay.sub_offers(ep_id, mode), phoneplay.fetch_offer))
            if full:
                _dl_write_subs(sub, full)
    except Exception as exc:
        util.log("subtitles of the download: %s" % exc)


def _dl_cues(sub):
    return subread.parse(subtitles.decode_subtitle_bytes(sub.read_bytes()))


def _dl_write_subs(sub, cues):
    tmp = sub.with_name(f".{sub.name}.tmp")
    tmp.write_text(subread.to_vtt(cues), encoding="utf-8")
    system.replace(tmp, sub)


def _dl_run_subs(job):
    """Full subtitles for a file that only has the signs; the video isn't touched."""
    with _dl_cv:
        job["indeterminate"] = True
    try:
        job["token"] = damage.begin(job)[1]
        ep_id = f"stream:{job['media_id']}:{job['token']}"
        video = library.abs_path(job["fix"]["path"])
        sub = video.with_suffix(".vtt")
        offers = phoneplay.sub_offers(ep_id, "sub")
        full = subread.better(_dl_cues(sub), offers, phoneplay.fetch_offer)
        why = None if full else "nosubs" if offers else "silent"
        if full and not job.get("cancel"):
            _dl_write_subs(sub, full)
            damage.texts_changed(video)
        elif why == "nosubs":
            damage.mark(video, note=why)
        error = why and damage.STAYS[why]
    except anicli.AniCliError as e:
        error = str(e)
    except OSError as e:
        util.log("full subtitles: %s" % e)
        error = "Couldn't write the subtitle file."
    with _dl_cv:
        job.pop("indeterminate", None)
        if job.get("cancel"):
            job["status"] = "cancelled"
        else:
            job.update(status="failed" if error else "done", error=error, percent=0 if error else 100)


def _dl_pieces(n, stem):
    """yt-dlp's own unfinished pieces of an episode: .part, its fragments,
    .ytdl, also of adaptive formats (`Episode 1.f137.mp4.part`)."""
    if stem + "." not in n:
        return False
    parts = n.split(stem + ".", 1)[1].split(".")
    return parts[-1] == "ytdl" or any(p == "part" or p.startswith("part-Frag") for p in parts)


def _dl_sweep(dest, token):
    """A finished episode keeps no pieces. When yt-dlp gives up part way,
    ani-cli fetches the episode again with ffmpeg: the file is whole, and
    yt-dlp's half (over a gigabyte for a film) stayed beside it."""
    stem = f" Episode {token}"
    try:
        names = os.listdir(dest)
    except OSError:
        return
    for n in names:
        if _dl_pieces(n, stem):
            try:
                (dest / n).unlink()
            except OSError:
                pass


def _dl_cleanup(dest, token, had_file, created):
    """Remove what an unfinished download left: yt-dlp's .part/.ytdl
    fragments, the subtitle, and a partial .mp4 (ffmpeg writes in place)."""
    stem = f" Episode {token}"
    try:
        names = os.listdir(dest)
    except OSError:
        return
    for n in names:
        if (_dl_pieces(n, stem) or n.endswith(stem + ".vtt")
                or (not had_file and _dl_video(n, token))):
            try:
                (dest / n).unlink()
            except OSError:
                pass
    if created:
        try:
            dest.rmdir()  # only succeeds when nothing else is in it
        except OSError:
            pass


def _dl_run(job):
    if job.get("fix"):
        return _dl_run_fix(job)
    link = streaming.stream_link_get(job["media_id"])
    if not link:
        raise anicli.AniCliError(streaming.STREAM_UNAVAILABLE)
    dest = Path(job["dest"])
    created = not dest.exists()
    dest.mkdir(parents=True, exist_ok=True)
    had_file = _dl_has_file(dest, job["token"])
    _dl_note(dict(media_id=job["media_id"], token=job["token"], mode=job.get("mode"), show=job["show"],
                  dest=str(dest), had_file=had_file, created=created))
    try:
        _dl_fetch(job, link, dest, had_file, created)
    finally:
        _dl_note(None)


def _fmt_ffmpeg_size(val, unit):
    u = unit.lower()
    if u.startswith("k"):
        mb = val / 1024.0
        return f"{mb:.1f} MB" if mb < 10 else f"{round(mb)} MB"
    if u.startswith("m"):
        return f"{round(val)} MB"
    if u.startswith("g"):
        return f"{val:.1f} GB"
    return f"{round(val)} B"


def _fmt_ffmpeg_time(h, m, s):
    hi, mi, si = int(h), int(m), int(s)
    return f"{hi}:{mi:02d}:{si:02d}" if hi else f"{mi:02d}:{si:02d}"


def friendly_download_error(msg, code="this episode"):
    """Download failures in the app's words: never say "Couldn't play" for a
    download, and keep real storage/permission/tool reasons visible."""
    raw = (msg or "").strip()
    m = raw.lower()
    if "update ani-cli" in m or "termux" in m:
        return raw
    if raw == MISSING:
        # yt-dlp asks for a piece again until it comes; ffmpeg alone can't.
        return f"Parts of {code} didn't arrive, so it wasn't kept. Try again" + (
            "." if system.ANDROID or system.find_program("yt-dlp") else ", or install yt-dlp: it asks for them again.")
    if "not released" in m:
        return f"{code} isn't out yet."
    reach = streaming.reach_error(raw)
    if reach:
        return reach
    if "no sources found" in m or "no valid sources" in m:
        return f"{code} can't be downloaded right now — try again in a bit."
    if "invalid anime selection" in m or m == streaming.STREAM_UNAVAILABLE.lower():
        return streaming.STREAM_UNAVAILABLE
    if "not found" in m and "ani-cli" in m:
        return "Downloading needs ani-cli — install it and make sure it is on PATH."
    if "neither yt-dlp nor ffmpeg" in m or ("command not found" in m and ("yt-dlp" in m or "ffmpeg" in m)):
        return android.NO_DL_TOOLS if system.ANDROID else "Downloads need yt-dlp or ffmpeg installed."
    if "no space left" in m:
        return f"Not enough storage space to save {code}."
    if "permission denied" in m or "operation not permitted" in m or "read-only file system" in m:
        return android.NO_STORAGE if system.ANDROID else f"Couldn't write {code} into the library folder (permission denied)."
    if raw:
        clean = re.sub(r"^(?:ERROR:\s*)+", "", raw, flags=re.I).strip()
        if clean and len(clean) <= 160 and not clean.lower().startswith(("tput:", "checking dependencies", "miruro links")):
            return f"Couldn't download {code}: {clean}"
    return f"Couldn't download {code}."


MISSING = "pieces are missing"


def _dl_run_fix(job):
    """A new copy of a damaged file, fetched into a hidden folder beside it."""
    if job["fix"].get("subs"):
        return _dl_run_subs(job)
    link, token = damage.begin(job)
    with _dl_cv:
        job["token"] = token
        if job.get("cancel"):
            job["status"] = "cancelled"
            return
    dest = Path(job["dest"])
    dest.mkdir(parents=True, exist_ok=True)
    _dl_cleanup(dest, token, False, False)  # what a crash left
    _dl_note(dict(media_id=job["media_id"], token=token, mode=job.get("mode"), show=job["show"],
                  dest=str(dest), had_file=False, created=True, fix=job["fix"]))
    try:
        _dl_fetch(job, link, dest, False, True)
    finally:
        _dl_note(None)


def _dl_fix_done(job, link, dest):
    """The new copy is whole: swapped in, or thrown away with the reason."""
    with _dl_cv:
        job.pop("indeterminate", None)
        job.update(percent=100, checking=True)  # additive: "checking" in the downloads list
    new = _dl_file(dest, job["token"])
    try:
        why = damage.arrived(job, new) if new else "damaged"
    except Exception as e:
        util.log("checking the new copy failed: %s" % e)
        why = "unsure"
    _dl_cleanup(dest, job["token"], False, True)
    with _dl_cv:
        job.pop("checking", None)
        if why == "other" and not job.get("cancel"):
            job.update(mode="dub" if job["mode"] == "sub" else "sub", percent=0)
            for k in ("size", "eta", "time"):
                job.pop(k, None)
        elif why == "cancelled" or (why and job.get("cancel")):
            job["status"] = "cancelled"
        elif why:
            job.update(status="failed", error=damage.STAYS[why])
        else:
            job["status"] = "done"
        rem = _remaining_for_show(job.get("media_id"), exclude_job=job)
        snap = dict(job)
    if snap["status"] == "running":
        dest.mkdir(parents=True, exist_ok=True)
        return _dl_fetch(job, link, dest, False, True)
    _notify_download(snap, {"done": True, "failed": False}.get(snap["status"]), rem)


def _dl_fetch(job, link, dest, had_file, created, rematched=False, quality=None, fallbacks=None, again=False):
    # ani-cli hands ANI_CLI_PLAYER_FLAGS to yt-dlp/ffmpeg when downloading;
    # the user's (mpv) flags would break them. ANI_CLI_TMP_DIR keeps yt-dlp's
    # temp fragments (ani-cli 5.2+) in dest instead of the hub's CWD.
    mode = job.get("mode") or link["mode"]
    dest_sh = system.shell_path(dest)
    extra = {"ANI_CLI_QUALITY": quality} if quality else {}
    env = anicli.anicli_env(link, ANI_CLI_DOWNLOAD_DIR=dest_sh, ANI_CLI_TMP_DIR=dest_sh,
                            ANI_CLI_PLAYER_FLAGS="", ANI_CLI_MODE=mode, **extra)
    if system.ANDROID:
        env["HUB_ANICLI_FFMPEG"] = str(anicli.anicli_ffmpeg_helper())
    elif system.find_program("ffmpeg"):
        env["PATH"] = str(anicli.anicli_ffmpeg_helper().parent) + os.pathsep + env.get("PATH", "")
    try:
        proc = anicli.anicli_spawn(["-d", "-e", job["token"], link["query"]], env, subprocess.PIPE, subprocess.STDOUT,
                                   download_dest=dest)
    except Exception:
        _dl_cleanup(dest, job["token"], had_file, created)  # the folder made for it goes too
        raise
    with _dl_cv:
        job["proc"] = proc
        if job.get("cancel"):
            _dl_stop(job, proc)
    tail, buf, holes = [], b"", 0
    try:
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                break
            *lines, buf = re.split(rb"[\r\n]", buf + chunk)
            for raw in lines:
                line = raw.decode(errors="replace")
                holes += bool(anicli.FFMPEG_HOLE_RE.search(line))
                level = anicli.FFMPEG_LEVEL_RE.search(line)
                if level and level.group(1) == "warning":
                    continue
                line = anicli.FFMPEG_LEVEL_RE.sub("", line, count=1)
                m = anicli.DL_PERCENT_RE.search(line)
                if m:
                    size, eta = anicli.DL_SIZE_RE.search(line), anicli.DL_ETA_RE.search(line)
                    with _dl_cv:
                        job["percent"] = float(m.group(1))
                        job.pop("indeterminate", None)
                        # additive: "412 MB", "02:03" for the downloads list
                        if size:
                            job["size"] = "%d %sB" % (round(float(size.group(1))), size.group(2))
                        if eta:
                            job["eta"] = eta.group(1)
                else:
                    fs = anicli.FFMPEG_SIZE_RE.search(line)
                    ft = anicli.FFMPEG_TIME_RE.search(line)
                    if fs or ft:
                        with _dl_cv:
                            job["indeterminate"] = True
                            if fs:
                                job["size"] = _fmt_ffmpeg_size(float(fs.group(1)), fs.group(2))
                            if ft:
                                job["time"] = _fmt_ffmpeg_time(ft.group(1), ft.group(2), ft.group(3))
                    elif line.strip():
                        tail = (tail + [line])[-40:]
        rc = proc.wait()
    finally:
        proc.stdout.close()
        anicli.anicli_release(proc)
    with _dl_cv:
        job.pop("proc", None)
        cancelled = job.get("cancel")
    if holes and not cancelled:
        # ffmpeg went on without them, so the file has holes and its sound
        # runs away from its picture (TODO 348): once more, else it failed.
        util.log("download %s E%s: %d pieces missing" % (job["media_id"], job["token"], holes))
        if not again:
            _dl_cleanup(dest, job["token"], had_file, created)
            dest.mkdir(parents=True, exist_ok=True)
            with _dl_cv:
                job["percent"] = 0
            _dl_fetch(job, link, dest, had_file, created, rematched=rematched, quality=quality,
                      fallbacks=fallbacks, again=True)
            return
        rc, tail, buf = 1, [MISSING], b""
    if not cancelled and rc == 0 and _dl_has_file(dest, job["token"]):
        _dl_sweep(dest, job["token"])
        if job.get("fix") or not had_file:
            _dl_full_subs(job, dest, mode)
        if job.get("fix"):
            return _dl_fix_done(job, link, dest)
        if mode == "dub" and not had_file:
            _dl_mark_dub(dest, job["token"])
        if not had_file:
            got = _dl_file(dest, job["token"], mode == "dub")
            if got:
                damage.downloaded(got, mode)
        with _dl_cv:
            job.pop("indeterminate", None)
            job.update(status="done", percent=100)
            rem = _remaining_for_show(job.get("media_id"), exclude_job=job)
            snap = dict(job)
        _dl_adopt(job["media_id"], dest)
        _notify_download(snap, True, rem)
        return
    msg = "" if cancelled else anicli.anicli_message("\n".join(tail + [buf.decode(errors="replace")]))
    if not cancelled and not rematched and "invalid anime selection" in msg.lower():
        try:
            new_link = streaming.stream_autolink(job["media_id"], rematch=True)
        except anicli.AniCliError:
            new_link = None
        if new_link and job["token"] in new_link["episodes"]:
            _dl_cleanup(dest, job["token"], had_file, created)
            dest.mkdir(parents=True, exist_ok=True)
            _dl_fetch(job, new_link, dest, had_file, created, rematched=True)
            return
    if not cancelled:
        low = msg.lower()
        site_err = bool(streaming.reach_error(msg) or "no sources" in low or "not released" in low)
        if fallbacks is None and not site_err and anicli.can_fallback():
            alts = anicli.order_quality_fallbacks(
                anicli.anicli_qualities(link, job["token"], mode),
                anicli.stream_prefs()["quality"],
            )
            with _dl_cv:
                cancelled = job.get("cancel")
        else:
            alts = list(fallbacks or ())
        if alts and not cancelled:
            nxt, rest = alts[0], alts[1:]
            _dl_cleanup(dest, job["token"], had_file, created)
            dest.mkdir(parents=True, exist_ok=True)
            with _dl_cv:
                job["percent"] = 0
            _dl_fetch(job, link, dest, had_file, created, rematched=rematched, quality=f"{nxt} >", fallbacks=rest, again=again)
            return
    _dl_cleanup(dest, job["token"], had_file, created)
    with _dl_cv:
        if cancelled:
            job["status"] = "cancelled"
        else:
            util.log("download %s E%s failed: %s" % (job["media_id"], job["token"], msg or rc))
            job.update(status="failed", error=friendly_download_error(msg, f"E{job['token']}"))
        rem = _remaining_for_show(job.get("media_id"), exclude_job=job)
        snap = dict(job)
    if cancelled:
        _settled(snap, "cancelled")
    _notify_download(snap, None if cancelled else False, rem)


def _dl_adopt(media_id, dest):
    """A download that started a new folder becomes a new disk show — match
    it to the release right away instead of waiting for the matcher."""
    try:
        rel = library.rel_of(dest)
        show = next((s for s in library.scan_library() if s["path"] == rel), None)
        if not show:
            return
        with database.db() as c:
            known = c.execute("SELECT 1 FROM shows_meta WHERE show_id=?", (show["id"],)).fetchone()
        if known:
            return
        # Written down first: the title matcher can't make this match later
        # (a film's one file reads as a show, and it never gives a show a
        # film), so a try AniList didn't answer left the folder under Needs
        # a look for good.
        metadata.pin_match(show["path"], media_id)
        r = metadata.set_match(show["id"], media_id)
        if r.get("error"):
            util.log("matching downloaded folder failed: %s" % r["error"])
    except Exception as e:
        util.log("matching downloaded folder failed: %s" % e)


RUNNING_KEY = "download_running"
RECOVER_AGAIN = 10.0  # seconds a Termux job gets to see its stop file (it checks every 0.5 s, then 5 s grace)
CLOSED = "Anime Hub closed before this finished. Download it again."


def _dl_note(job):
    """The download that is running, kept where a restart finds it."""
    try:
        settings.set_setting(RUNNING_KEY, json.dumps(job) if job else "")
    except Exception as e:
        util.log("download note failed: %s" % e)


def recover():
    """At the start: the hub that ran last ended in the middle of a download
    (closed, crashed, power cut), and ani-cli ended with it. Its pieces go,
    and the downloads list says so."""
    try:
        was = json.loads(settings.get_setting(RUNNING_KEY) or "null")
    except ValueError:
        was = None
    if not isinstance(was, dict) or not was.get("dest") or not was.get("token"):
        return
    _dl_note(None)
    dest, token = Path(was["dest"]), str(was["token"])
    had_file, created = bool(was.get("had_file")), bool(was.get("created"))
    # Android: the Termux job may outlive the app. Its stop file ends it, and
    # once it had the time to, its last pieces go too.
    if system.ANDROID and android.dl_stop_leftovers(dest):
        def again():
            android.dl_clear_stops(dest)
            _dl_cleanup(dest, token, had_file, created)
        timer = threading.Timer(RECOVER_AGAIN, again)
        timer.daemon = True
        timer.start()
    _dl_cleanup(dest, token, had_file, created)
    util.log("download %s E%s was cut off by the last close" % (was.get("media_id"), was["token"]))
    with _dl_cv:
        _dl_state["seq"] += 1
        _downloads.append({"id": _dl_state["seq"], "media_id": was.get("media_id"), "token": str(was["token"]),
                           "mode": was.get("mode"), "show": was.get("show"), "show_id": f"aid:{was.get('media_id')}",
                           "dest": was["dest"], "status": "failed", "percent": 0, "error": CLOSED,
                           **({"fix": was["fix"]} if isinstance(was.get("fix"), dict) else {})})
