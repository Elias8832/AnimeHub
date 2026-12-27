"""New episodes that download themselves (Decision 133), switched on per show.

Once a minute the shows with the switch on are compared with AniList's count
of episodes that are out (kept for 3 h, so nearly every check is free). One
that is out, not on disk and not watched goes to the normal download queue as
soon as ani-cli lists it. The site is only asked under the same rule as every
other unasked request (settings.site_ok): without a VPN it waits.
"""

import datetime
import shutil
import threading
import time

from . import anicli, anilist, database, downloader, library, settings, streaming, system, util
from .config import config

CHECK_EVERY = 60
CATCH_UP = 3                # this many episodes behind still counts as "following it"
MIN_FREE = 3 * 1024 ** 3    # never fill the disk unasked
ASK_AGAIN = 10 * 60         # after AniList didn't answer
SITE_AGAIN = 30 * 60        # after the site or ani-cli itself failed
# Not on the site yet: how soon to look again, by how long the episode is out.
LOOK = ((6 * 3600, 15 * 60), (48 * 3600, 3600), (14 * 86400, 6 * 3600))
# The download failed: how long to the next try. The last one is the end.
RETRY = (15 * 60, 3600, 3 * 3600, 12 * 3600, 24 * 3600)
# Dubs follow weeks later, and the site lists them before they exist.
DUB_DAYS = 60
FINAL = ("done", "watched", "skipped", "failed", "missing")

_wake = threading.Event()
_check_lock = threading.Lock()
_state = {}   # media_id -> {"state", "ep", "msg"}: what the page shows
_again = {}   # media_id -> unix ts before which the show is left alone

ANDROID_MSG = "Automatic downloads run on the PC."
ALL_OUT = "Every episode is already out. Download them from the show's page."


def _shows():
    with database.db() as c:
        return [{"media_id": r[0], "from_ep": r[1], "title": r[2]} for r in c.execute(
            "SELECT media_id, from_ep, title FROM auto_downloads ORDER BY title COLLATE NOCASE")]


def is_on(media_id):
    with database.db() as c:
        return c.execute("SELECT 1 FROM auto_downloads WHERE media_id=?", (int(media_id),)).fetchone() is not None


def _eps(media_id):
    with database.db() as c:
        return {r[0]: {"state": r[1], "tries": r[2], "next_at": r[3], "since": r[4]} for r in c.execute(
            "SELECT ep, state, tries, next_at, since FROM auto_download_eps WHERE media_id=?", (media_id,))}


def _put(media_id, ep, row):
    """Keep one episode's row, unless the show was switched off meanwhile."""
    with database.db() as c:
        c.execute("""INSERT INTO auto_download_eps(media_id, ep, state, tries, next_at, since)
                     SELECT ?,?,?,?,?,? WHERE EXISTS(SELECT 1 FROM auto_downloads WHERE media_id=?)
                     ON CONFLICT(media_id, ep) DO UPDATE SET state=excluded.state, tries=excluded.tries,
                     next_at=excluded.next_at, since=excluded.since""",
                  (media_id, ep, row["state"], row["tries"], row["next_at"], row["since"], media_id))


def _entry_progress(media_id):
    data = anilist.anilist_cache_stale() if anilist.account_name() is not None else None
    e = next((x for x in (data or {}).get("entries") or () if x.get("id") == media_id), None)
    return int((e or {}).get("progress") or 0)


def _have(media_id, scan):
    """(episodes on disk, episodes watched here) by the entry's own numbers."""
    files = streaming.entry_files(scan, media_id)[0]
    with database.db() as c:
        seen = {r[0] for r in c.execute("SELECT id FROM episodes WHERE watched=1")}
    pre = f"stream:{media_id}:"
    watched = {n for n, ep in files.items() if ep["id"] in seen}
    for i in seen:
        if i.startswith(pre):
            try:
                watched.add(streaming._stream_num(i[len(pre):]))
            except ValueError:
                pass
    return set(files), watched


def switch(media_id, on):
    """The switch in the show's menu. On again also gives episodes it had
    given up on another go."""
    if not on:
        with database.db() as c:
            c.execute("DELETE FROM auto_downloads WHERE media_id=?", (media_id,))
            c.execute("DELETE FROM auto_download_eps WHERE media_id=?", (media_id,))
        _state.pop(media_id, None)
        _again.pop(media_id, None)
        return {"ok": True, "on": False}
    if system.ANDROID:
        return {"error": ANDROID_MSG}
    if is_on(media_id):
        with database.db() as c:
            c.execute("DELETE FROM auto_download_eps WHERE media_id=? AND state IN ('failed','missing','wait')", (media_id,))
        _again.pop(media_id, None)
        _state.pop(media_id, None)
        _wake.set()
        return {"ok": True, "on": True}
    if not anicli.anicli_path():
        return {"error": "Downloading needs ani-cli. Install it in Settings → Online."}
    if config.LIBRARY is None:
        return {"error": downloader.NO_LIBRARY}
    try:
        m = streaming.release_meta(media_id)
        if m and m.get("status") == "FINISHED" and "endDate" not in m:  # kept by an older version
            m = streaming.release_meta(media_id, 0)
    except Exception:
        return {"error": "Couldn't reach AniList — check your connection."}
    if not m:
        return {"error": streaming.STREAM_UNAVAILABLE}
    over = m.get("status") in ("FINISHED", "CANCELLED")
    if over and not _just_ended(m):
        return {"error": ALL_OUT}
    out = streaming.release_aired(m)
    disk, watched = _have(media_id, library.scan_library())
    seen = int(max([_entry_progress(media_id), *watched]))
    from_ep = seen if 0 < out - seen <= CATCH_UP else out
    now = [n for n in range(from_ep + 1, out + 1) if n not in disk and n not in watched]
    if over and not (seen and now):  # only for someone who was following it
        return {"error": ALL_OUT}
    t = m.get("title") or {}
    title = t.get("english") or t.get("romaji") or t.get("native") or f"Anime #{media_id}"
    with database.db() as c:
        c.execute("INSERT OR IGNORE INTO auto_downloads(media_id, from_ep, title, created) VALUES(?,?,?,?)",
                  (media_id, from_ep, title, util.utc_stamp()))
    _again.pop(media_id, None)
    if now and not settings.site_ok():
        _say(media_id, "vpn", now[0])  # said at once, not a check later
    _wake.set()
    return {"ok": True, "on": True, "now": now, "next": None if over else out + 1, **({"over": True} if over else {})}


def _just_ended(m):
    """A finished season whose last episodes, or their dub, may still be on
    their way to the site."""
    d = m.get("endDate") or {}
    try:
        end = datetime.date(d["year"], d["month"], d["day"])
    except (KeyError, TypeError, ValueError):
        return False
    return m.get("status") == "FINISHED" and (datetime.date.today() - end).days <= DUB_DAYS


def _look_again(age, dub):
    """Seconds to the next look for an episode the site doesn't have, or None to stop."""
    for until, wait in LOOK:
        if age < until:
            return wait
    return 86400 if dub and age < DUB_DAYS * 86400 else None


def _free_space():
    try:
        p = config.LIBRARY
        return shutil.disk_usage(p).free if p and p.is_dir() else None
    except OSError:
        return None


def _say(media_id, state, ep=None, msg=""):
    _state[media_id] = {"state": state, "ep": ep, "msg": msg}


def _site_failed(media_id, ep, msg, now):
    _again[media_id] = now + SITE_AGAIN
    _say(media_id, "site", ep, msg)


def _check_show(show, scan, now):
    mid = show["media_id"]
    if _again.get(mid, 0) > now:
        return
    try:
        m = streaming.release_meta(mid)
    except Exception as e:
        util.log("auto download %s: AniList didn't answer (%s)" % (mid, e))
        _again[mid] = now + ASK_AGAIN
        return
    if not m:
        return
    out, rows = streaming.release_aired(m), _eps(mid)
    due = [n for n in range(show["from_ep"] + 1, out + 1) if rows.get(n, {}).get("state") not in FINAL]
    if due:
        disk, watched = _have(mid, scan())
        progress = _entry_progress(mid)
        busy = downloader.active_numbers(mid)
        left = []
        for n in due:
            row = rows.setdefault(n, {"state": "wait", "tries": 0, "next_at": 0, "since": now})
            if n in disk:
                _put(mid, n, {**row, "state": "done"})
            elif n in watched or n <= progress:
                _put(mid, n, {**row, "state": "watched"})
            else:
                left.append(n)
        due = left
        running = next((n for n in due if n in busy), None)
        if running is not None:
            _say(mid, "busy", running)
            return
    if not due:
        bad = sorted(n for n, r in rows.items() if r["state"] in ("failed", "missing"))
        if bad:
            _say(mid, "failed", bad[0])
        elif m.get("status") in ("FINISHED", "CANCELLED"):
            switch(mid, False)  # the season is complete: nothing left to wait for
        else:
            _state.pop(mid, None)
        return
    if not settings.site_ok():
        _say(mid, "vpn", due[0])
        return
    ready = [n for n in due if rows[n]["next_at"] <= now]
    if not ready:
        if (_state.get(mid) or {}).get("state") in (None, "vpn", "space", "library"):
            _say(mid, "wait", due[0])
        return
    free = _free_space()
    if free is None:
        _say(mid, "library", due[0])
        return
    if free < MIN_FREE:
        _say(mid, "space", due[0])
        return
    try:
        if not streaming.stream_link_get(mid):
            streaming._stream_miss(mid, False)  # "not there" is kept for a day; a first episode turns up within hours
        link = streaming.stream_autolink(mid)
        tokens = {streaming._stream_num(t): t for t in link["episodes"]}
        if any(n not in tokens for n in ready):
            r = streaming.stream_refresh(mid)
            link = streaming.stream_link_get(mid) if not r.get("error") else link
            tokens = {streaming._stream_num(t): t for t in link["episodes"]}
    except anicli.AniCliError as e:
        # No match yet is normal in a show's first hours: that waits like a missing episode.
        if e.needs_upgrade or str(e) != streaming.STREAM_UNAVAILABLE:
            _site_failed(mid, ready[0], str(e), now)
            return
        link, tokens = None, {}
    dub = (link or {}).get("mode") == "dub"
    for n in ready:
        if n in tokens:
            continue
        wait = _look_again(now - rows[n]["since"], dub)
        _put(mid, n, {**rows[n], "state": "wait" if wait else "missing", "next_at": now + (wait or 0)})
    want = [n for n in ready if n in tokens]
    if not want:
        _say(mid, "wait", ready[0])
        return
    for n in want:  # written first: a hub that closes now must not count it as a first try again
        _put(mid, n, {**rows[n], "tries": rows[n]["tries"] + 1, "next_at": now + RETRY[0]})
    r = downloader.download_enqueue(mid, [tokens[n] for n in want], auto=True)
    if r.get("error"):
        for n in want:
            _put(mid, n, {**rows[n], "next_at": now + SITE_AGAIN})
        _site_failed(mid, want[0], r["error"], now)
    else:
        _say(mid, "busy", want[0])


def on_end(job, status):
    """The downloader finished with an episode. Returns True when a failed one
    is tried again by itself, so nobody needs to be told yet."""
    try:
        mid, n = int(job["media_id"]), streaming._stream_num(job["token"])
        if not is_on(mid):
            return False
        row = _eps(mid).get(n)
        if status == "done":
            if row:
                _put(mid, n, {**row, "state": "done"})
                _state.pop(mid, None)
            return False
        if not row or not job.get("auto"):
            return False
        if status == "cancelled":
            _put(mid, n, {**row, "state": "skipped"})
            _state.pop(mid, None)
            return False
        now, tries = time.time(), row["tries"]
        if tries <= len(RETRY):
            wait = RETRY[max(tries, 1) - 1]
        elif job.get("mode") == "dub" and now - row["since"] < DUB_DAYS * 86400:
            wait = 86400
        else:
            wait = None
        _put(mid, n, {**row, "state": "wait" if wait else "failed", "next_at": now + (wait or 0)})
        _say(mid, "retry" if wait else "failed", n)
        return bool(wait)
    except Exception as e:
        util.log("auto download bookkeeping failed: %s" % e)
        return False


def check(now=None):
    """One pass over the shows with the switch on."""
    if system.ANDROID:
        return
    now = time.time() if now is None else now
    memo = []

    def scan():  # read once a pass, and only when an episode is due
        if not memo:
            memo.append(library.scan_library())
        return memo[0]

    with _check_lock:
        for show in _shows():
            try:
                _check_show(show, scan, now)
            except Exception as e:
                util.log("auto download %s failed: %s" % (show["media_id"], e))
                _again[show["media_id"]] = now + ASK_AGAIN


def forget():
    """The rows were replaced (a restored backup): what was noted about the
    old ones is gone too, and the new ones are looked at now."""
    _state.clear()
    _again.clear()
    _wake.set()


def payload():
    """{media id: {title, state, ep, msg}} for /api/library."""
    return {str(s["media_id"]): {"title": s["title"], **(_state.get(s["media_id"]) or {"state": "idle", "ep": None, "msg": ""})}
            for s in _shows()}


@anilist.background_work
def loop():
    _wake.wait(30)
    while True:
        _wake.clear()
        try:
            check()
        except Exception as e:
            util.log("auto download loop: %s" % e)
        _rest()


def _rest():
    """Until the next check. What waits for a VPN starts within seconds of it."""
    held = any(s.get("state") == "vpn" for s in list(_state.values()))
    for _ in range(12 if held else 1):
        if _wake.wait(CHECK_EVERY / 12 if held else CHECK_EVERY) or (held and settings.site_ok()):
            return
