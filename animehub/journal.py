"""The Journal's AniList side (Elias, 2026-10-24): your AniList list
activity — "watched episode 10 - 13 of …", "completed …", with when — so
the Journal shows what you watched anywhere, not only on this device.

The activity log is copied into `DATA/anilist_activity.json` and kept up to
date in the background: new pages until a known activity shows up, then
older pages a few at a time until the start of the log (all time). Every
read answers from the copy at once and only starts that work. Public data
(no token needed); requests go through the shared limiter as background
work. No account → the Journal keeps the watch history on this device.
"""

import collections
import datetime as dt
import json
import threading
import time

from . import anilist, database, system, util
from .config import config


PER_PAGE = 50
NEW_PAGES = 6        # newest pages per refresh, until a known activity shows up
BACK_PAGES = 4       # older pages per refresh, until the start of the log
FRESH = 120          # seconds a refresh holds
MEDIA_FIELDS = "id title{english romaji} format episodes duration genres coverImage{extraLarge color} bannerImage"
USER_QUERY = "query($name:String){User(name:$name){id}}"
PAGE_QUERY = ("query($uid:Int,$page:Int,$before:Int){Page(page:$page,perPage:%d){pageInfo{hasNextPage}"
              " activities(userId:$uid,type:ANIME_LIST,sort:ID_DESC,createdAt_lesser:$before){"
              " ... on ListActivity{id createdAt status progress media{%s}}}}}" % (PER_PAGE, MEDIA_FIELDS))

_lock = threading.Lock()
_running = False
_fail_until = 0.0
FAIL_COOLDOWN = 60.0


def _path():
    return config.DATA / "anilist_activity.json"


def _read():
    try:
        return json.loads(system.read_bytes(_path()))
    except Exception:
        return None


def _write(log):
    _path().parent.mkdir(parents=True, exist_ok=True)
    tmp = _path().with_suffix(".tmp")
    tmp.write_text(json.dumps(log), encoding="utf-8")
    system.replace(tmp, _path())


def episodes_of(progress):
    """"10 - 13" → (10, 13); "5" → (5, 5); None → (None, None)."""
    if not progress:
        return None, None
    parts = [p.strip() for p in str(progress).split("-")]
    try:
        a, b = int(parts[0]), int(parts[-1])
    except ValueError:
        return None, None
    return (a, b) if a <= b else (b, a)


def compact(act):
    """One activity as the Journal needs it, with its media kept apart."""
    m = act.get("media") or {}
    a, b = episodes_of(act.get("progress"))
    return {"id": act["id"], "at": act.get("createdAt"), "status": act.get("status"), "from": a, "to": b, "mid": m.get("id")}


def media_of(m):
    t = m.get("title") or {}
    return {"id": m["id"], "title": t.get("english") or t.get("romaji"), "format": m.get("format"),
            "episodes": m.get("episodes"), "duration": m.get("duration"), "genres": m.get("genres") or [],
            "poster": (m.get("coverImage") or {}).get("extraLarge"), "color": (m.get("coverImage") or {}).get("color"),
            "banner": m.get("bannerImage")}


def merge_page(log, acts):
    """Add one page of activities; returns how many were new."""
    known = {x["id"] for x in log["items"]}
    added = 0
    for act in acts:
        if not act or "id" not in act or act["id"] in known or not act.get("media"):
            continue
        log["items"].append(compact(act))
        log["media"][str(act["media"]["id"])] = media_of(act["media"])
        known.add(act["id"])
        added += 1
    log["items"].sort(key=lambda x: -x["id"])
    return added


def _page(uid, page=1, before=None):
    variables = {"uid": uid, "page": page}
    if before:
        variables["before"] = before
    res = anilist.anilist_request({"query": PAGE_QUERY, "variables": variables})
    if res.get("errors") and not res.get("data"):
        raise RuntimeError(anilist._graphql_error_msg(res))
    p = (res.get("data") or {}).get("Page") or {}
    return p.get("activities") or [], bool((p.get("pageInfo") or {}).get("hasNextPage"))


@anilist.background_work
def refresh(name):
    """Bring the copy up to date: the newest pages, then a few older ones."""
    global _running
    try:
        log = _read()
        if not log or log.get("user") != name:
            res = anilist.anilist_request({"query": USER_QUERY, "variables": {"name": name}})
            uid = (((res.get("data") or {}).get("User")) or {}).get("id")
            if not uid:
                raise RuntimeError("AniList doesn't know the user %s" % name)
            log = {"user": name, "uid": uid, "items": [], "media": {}, "complete": False, "ts": 0}
        top = log["items"][0]["id"] if log["items"] else None
        reached = False
        for page in range(1, NEW_PAGES + 1):
            acts, more = _page(log["uid"], page)
            valid = sum(1 for a in acts if a and "id" in a and a.get("media"))
            new = merge_page(log, acts)
            if not more:
                log["complete"] = True
            if new < valid or not more:
                reached = True
                break  # reached what we had
        if top is not None and not reached:
            # More new ones than NEW_PAGES hold: remember the hole between the
            # oldest new one and what we had, and fill it from the top down.
            ats = [x["at"] for x in log["items"] if x["id"] > top and x.get("at")]
            if ats:
                log.setdefault("gaps", []).insert(0, {"at": min(ats), "below": top})
        _fill_gaps(log)
        for _ in range(BACK_PAGES):
            if log["complete"] or not log["items"]:
                break
            # From the oldest we have's second on (createdAt_lesser is strict):
            # its neighbours in that second come along, the held ones are
            # dropped by id. A page of nothing but held ones (a whole page in
            # that second) moves on to the seconds before it.
            oldest = log["items"][-1].get("at")
            acts, more = _page(log["uid"], before=oldest + 1 if oldest else None)
            if acts and not merge_page(log, acts) and oldest:
                acts, more = _page(log["uid"], before=oldest)
                merge_page(log, acts)
            if not more or not acts:
                log["complete"] = True
        log["ts"] = time.time()
        _write(log)
    except Exception as e:
        global _fail_until
        _fail_until = time.time() + FAIL_COOLDOWN
        util.log("AniList activity not refreshed: %s" % e)
    finally:
        with _lock:
            _running = False


def _fill_gaps(log):
    """Page back from the newest gap's cursor until an activity held from
    before it shows up (BACK_PAGES a refresh, as the back-fill)."""
    for _ in range(BACK_PAGES):
        gaps = log.get("gaps")
        if not gaps:
            log.pop("gaps", None)
            return
        gap = gaps[0]
        # As the back-fill: from the cursor's second on, then the seconds
        # before it when a whole page was held already.
        acts, more = _page(log["uid"], before=gap["at"] + 1)
        reached = any(a["id"] <= gap["below"] for a in acts if a and "id" in a)
        if acts and not merge_page(log, acts) and not reached:
            acts, more = _page(log["uid"], before=gap["at"])
            merge_page(log, acts)
            reached = any(a["id"] <= gap["below"] for a in acts if a and "id" in a)
        ats = [a["createdAt"] for a in acts if a and a.get("createdAt")]
        if reached or not more or not ats:
            gaps.pop(0)
        else:
            gap["at"] = min(ats)


def _start(name):
    global _running
    with _lock:
        if _running or time.time() < _fail_until:
            return
        _running = True
    threading.Thread(target=refresh, args=(name,), daemon=True).start()


def journal(since=0):
    """GET /api/journal: {state none/loading/ready, complete, syncing, items,
    media}. `items` are the activities from `since` (unix seconds) on,
    newest first; `listed` what your list counts beyond them; `media` holds each one's show once."""
    if anilist.service() == "mal":
        return {"state": "none", "items": [], "media": {}}
    name = anilist.load_anilist_username()
    if name is None:
        return {"state": "none", "items": [], "media": {}}
    log = _read()
    done = bool(log and log.get("complete") and not log.get("gaps"))
    stale = not log or log.get("user") != name or time.time() - log.get("ts", 0) > FRESH or not done
    if stale:
        _start(name)
    if not log or log.get("user") != name:
        return {"state": "loading", "items": [], "media": {}, "complete": False, "syncing": True}
    items = [x for x in log["items"] if (x.get("at") or 0) >= since]
    listed = _listed(name, log)  # additive (TODO 344)
    mids = {str(x["mid"]) for x in items + listed}
    return {"state": "ready", "complete": done, "syncing": _running,
            "items": items, "listed": listed, "media": {k: v for k, v in log["media"].items() if k in mids}}


# ---------- Year in review (TODO 311, Decision 117) ----------

_WATCH_STATUS = ("watched episode", "rewatched episode")


def _parse_iso_date(val):
    """Parse 'YYYY-MM-DD' (or 'YYYY-MM-DDTHH:MM:SS…') into a date, else None."""
    if not val or not isinstance(val, str):
        return None
    s = val.strip()[:10]
    if len(s) != 10 or s[4] != "-" or s[7] != "-":
        return None
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


def _bulk_import_dates(entries, year, act_dates):
    """Find calendar dates where many shows were marked Completed at once with
    no episode-by-episode activity (e.g. an initial list import)."""
    by_date = collections.defaultdict(list)
    prefix = f"{year}-"
    for e in entries:
        ca = e.get("completed_at") or ""
        if isinstance(ca, str) and ca.startswith(prefix) and e.get("status") in ("COMPLETED", "REPEATING"):
            by_date[ca[:10]].append(e)
    bulk = set()
    for day_str, lst in by_date.items():
        if day_str in act_dates:
            continue
        no_start = [e for e in lst if not e.get("started_at")]
        no_start_eps = sum(int(e.get("episodes") or e.get("progress") or 0) for e in no_start)
        if len(lst) >= 8 or (len(no_start) >= 6 and no_start_eps >= 80):
            bulk.add(day_str)
    return bulk


def _franchise_map():
    """Return {media_id: (franchise_id, pos)} from the local DB, or {}."""
    try:
        with database.db() as c:
            return {r[0]: (r[1], r[2]) for r in c.execute(
                "SELECT media_id, franchise_id, pos FROM franchise_members")}
    except Exception:
        return {}


def _day_stats(day_counts, day_top):
    """Return (days_count, best_streak, big_day_dict_or_none)."""
    if not day_counts:
        return 0, 0, None
    ordered = sorted(day_counts)
    best = cur = 1
    for a, b in zip(ordered, ordered[1:]):
        cur = cur + 1 if (b - a).days == 1 else 1
        if cur > best:
            best = cur
    bd = max(day_counts, key=lambda d: (day_counts[d], d))
    top_id = day_top[bd].most_common(1)[0][0] if day_top.get(bd) else None
    return len(ordered), best, {"date": bd.isoformat(), "episodes": day_counts[bd], "top": top_id}


def _local_history(year):
    """Read watched local/stream episodes from hub.db for a given year (or all years
    when year is None to collect available years)."""
    rows = []
    shows = {}
    media_rows = {}
    try:
        with database.db() as c:
            q = ("SELECT id, show_id, duration, last_played FROM episodes "
                 "WHERE watched = 1 AND last_played IS NOT NULL")
            for eid, sid, dur, lp in c.execute(q):
                d = _parse_iso_date(lp)
                if not d:
                    continue
                if year is None or d.year == year:
                    rows.append((eid, sid, dur or 0.0, d))
            if year is not None and rows:
                for r in c.execute(
                    "SELECT show_id, anilist_id, title, poster, banner, format FROM shows_meta"
                ):
                    shows[r[0]] = {"show_id": r[0], "anilist_id": r[1], "title": r[2],
                                   "poster": r[3], "banner": r[4], "format": r[5]}
                for mid, raw in c.execute("SELECT id, data FROM media"):
                    try:
                        media_rows[mid] = json.loads(raw)
                    except Exception:
                        pass
    except Exception as e:
        util.log_once("journal: this PC's history can't be read: %r" % e)
        return [], {}, {}
    return rows, shows, media_rows


def _local_years():
    rows, _, _ = _local_history(None)
    return {d.year for _, _, _, d in rows}


def _pack_media(m, key):
    return {
        "id": key,
        "title": m.get("title") or "Untitled",
        "format": m.get("format"),
        "episodes": m.get("episodes"),
        "poster": m.get("poster"),
        "banner": m.get("banner"),
        "color": m.get("color"),
    }


def _build_local_review(year, avail_years):
    """Year in review from this device's watch history (no AniList/MAL account)."""
    rows, shows, media_rows = _local_history(year)
    if not rows:
        return {"state": "empty", "source": "local", "year": year,
                "available_years": avail_years, "syncing": False}
    per_show = collections.Counter()
    months = collections.Counter()
    month_top = collections.defaultdict(collections.Counter)
    day_counts = collections.Counter()
    day_top = collections.defaultdict(collections.Counter)
    total_secs = 0.0
    med = {}
    dates = []
    folder = {s["anilist_id"]: sid for sid, s in shows.items() if s.get("anilist_id")}

    def show_key(ref):
        """One show, one key: what was streamed ("aid:N") counts with its folder when there is one."""
        return folder.get(int(ref[4:]), ref) if ref.startswith("aid:") and ref[4:].isdigit() else ref

    for eid, sid, dur, d in rows:
        key = show_key(str(sid or eid))
        dates.append(d)
        per_show[key] += 1
        months[d.month] += 1
        month_top[d.month][key] += 1
        day_counts[d] += 1
        day_top[d][key] += 1
        total_secs += dur
        if key not in med:
            sm = shows.get(key) or {}
            aid = sm.get("anilist_id")
            if aid is None and key.startswith("aid:") and key[4:].isdigit():
                aid = int(key[4:])  # an online show has no folder row: its entry is in its id
            md = media_rows.get(aid) or {}
            title = sm.get("title") or (md.get("title") or {}).get("english") or (md.get("title") or {}).get("romaji") or (str(sid) if sid and aid is None else "Unknown show")
            med[key] = {
                "id": key, "title": title, "format": sm.get("format") or md.get("format"),
                "episodes": md.get("episodes"), "duration": md.get("duration"),
                "genres": md.get("genres") or [],
                "poster": sm.get("poster") or (md.get("coverImage") or {}).get("extraLarge"),
                "banner": sm.get("banner") or md.get("bannerImage"),
                "color": (md.get("coverImage") or {}).get("color"),
            }

    # Shows completed in this year (from local curation finished_at)
    completed = []
    try:
        with database.db() as c:
            for ref, fin in c.execute(
                "SELECT ref, finished_at FROM curation WHERE status IN ('COMPLETED','REPEATING') AND finished_at IS NOT NULL"
            ):
                fd = _parse_iso_date(fin)
                if not fd or fd.year != year:
                    continue
                if ref.startswith("sid:"):
                    k = ref[4:]
                elif ref.startswith("aid:"):
                    k = show_key(ref)
                else:
                    k = None
                if k and k in med:
                    completed.append((fd.isoformat(), k))
    except Exception as e:
        util.log_once("journal: the year's finished shows can't be read: %r" % e)
    completed_ids = list(dict.fromkeys(k for _, k in sorted(completed, reverse=True)))

    top_keys = sorted(per_show, key=lambda k: (-per_show[k], (med[k].get("title") or "").lower()))[:5]
    top = [{"id": k, "episodes": per_show[k], "seasons": 1} for k in top_keys]
    genres = collections.Counter()
    for k, n in per_show.items():
        for g in med[k].get("genres") or []:
            genres[g] += n
    days_n, streak, big_day = _day_stats(day_counts, day_top)
    months_out = [
        {"month": m, "episodes": months.get(m, 0), "shows": 0,
         "top": month_top[m].most_common(1)[0][0] if month_top.get(m) else None}
        for m in range(1, 13)
    ]
    busiest = max(months_out, key=lambda x: x["episodes"]) if any(x["episodes"] for x in months_out) else None
    earliest = min(dates)
    since = earliest.isoformat() if earliest > dt.date(year, 1, 15) else None
    hours = round(total_secs / 3600) if total_secs >= 1800 else None
    first_row = min(rows, key=lambda r: (r[3], str(r[1] or r[0])))
    first = {"id": show_key(str(first_row[1] or first_row[0])), "date": first_row[3].isoformat()}
    finished_groups = [{"id": k, "count": 1, "episodes": per_show.get(k, 0), "items": [k]} for k in completed_ids]

    used = set(top_keys) | set(completed_ids) | {m["top"] for m in months_out if m["top"]} | {first["id"]}
    if big_day and big_day["top"]:
        used.add(big_day["top"])
    return {
        "state": "ready", "source": "local", "year": year, "available_years": avail_years,
        "syncing": False, "since": since, "activity_since": None,
        "has_list_completions": False, "months_mode": "episodes",
        "episodes": sum(per_show.values()), "hours": hours, "shows": len(per_show),
        "finished_count": len(completed_ids), "days": days_n, "streak": streak,
        "first": first, "rewatched": [], "rewatched_groups": [], "rewatch_episodes": 0,
        "top": top, "months": months_out, "busiest_month": busiest, "big_day": big_day,
        "genres": genres.most_common(5), "completed": completed_ids, "finished_groups": finished_groups,
        "media": {k: _pack_media(med[k], k) for k in used if k in med},
    }


def _listed(name, log):
    """The episodes Year in review counts beyond the activity log (shows finished
    without logging each episode), every year's: [{mid, day, eps}]. The Journal's
    Year and All time add them, so both pages say the same (TODO 344)."""
    global _listed_memo
    cache = anilist.anilist_cache_stale() or {}
    key = (name, log.get("ts"), len(log.get("items") or []), cache.get("_ts"), len(cache.get("entries") or []), dt.date.today())
    if _listed_memo and _listed_memo[0] == key:
        return _listed_memo[1]
    out = []
    for y in year_review().get("available_years") or []:
        year_review(y, listed=out)
    _listed_memo = (key, out)
    return out


_listed_memo = None


def year_review(year=None, today=None, listed=None):
    """GET /api/year-in-review: your year in anime (TODO 311, Decision 117).
    Combines AniList activity (including completed binges) with list completion
    dates (skipping bulk-import days), or MAL list dates + local history, or
    local history alone when no account is connected. `listed`: a list that
    also gets the episodes no activity names ({mid, day, eps}, see _listed)."""
    now = today or dt.date.today()
    svc = anilist.service()
    al_user = anilist.load_anilist_username() if svc == "anilist" else None
    cache = anilist.anilist_cache_stale() if (al_user or svc == "mal") else None
    entries = (cache or {}).get("entries") or []

    # Trigger background activity refresh in AniList mode if stale
    act_log = None
    syncing = False
    if al_user:
        act_log = _read()
        stale = (not act_log or act_log.get("user") != al_user
                 or time.time() - act_log.get("ts", 0) > FRESH or not act_log.get("complete") or act_log.get("gaps"))
        if stale:
            _start(al_user)
        if not act_log or act_log.get("user") != al_user:
            act_log = None
            syncing = True
        else:
            syncing = _running

    act_items = (act_log or {}).get("items") or []

    # Collect available years
    years = set()
    if al_user or svc == "mal":
        for it in act_items:
            if it.get("at") and it.get("status") in (*_WATCH_STATUS, "completed", "rewatched"):
                years.add(dt.datetime.fromtimestamp(it["at"]).year)
        for e in entries:
            if e.get("status") == "PLANNING":
                continue
            for field in ("completed_at", "started_at"):
                d = _parse_iso_date(e.get(field))
                if d:
                    years.add(d.year)
        if svc == "mal":
            years |= _local_years()
    else:
        years = _local_years()

    avail_years = sorted((y for y in years if 1990 <= y <= now.year + 1), reverse=True)

    # Default year: current year, unless it's January and current year is empty/tiny while last year exists
    if year is None:
        year = now.year
        if now.month == 1 and (now.year - 1) in avail_years:
            cur_has = _year_has_enough(now.year, act_items, entries, svc, al_user)
            if not cur_has:
                year = now.year - 1

    if not al_user and svc != "mal":
        return _build_local_review(year, avail_years)

    if al_user and act_log is None and not entries:
        return {"state": "loading", "source": "anilist", "year": year,
                "available_years": avail_years, "syncing": True}

    source = "anilist" if al_user else "mal"
    entries_by_id = {e["id"]: e for e in entries if e.get("id")}
    med = {}
    for k, m in ((act_log or {}).get("media") or {}).items():
        med[str(k)] = dict(m)
    for e in entries:
        if not e.get("id"):
            continue
        k = str(e["id"])
        if k not in med:
            med[k] = {
                "id": e["id"], "title": e.get("title"), "format": e.get("format"),
                "episodes": e.get("episodes"), "duration": e.get("duration"),
                "genres": e.get("genres") or [], "poster": e.get("poster"),
                "color": e.get("color"), "banner": e.get("banner"),
            }
        else:
            for f in ("episodes", "duration", "genres", "poster", "color", "banner", "title", "format"):
                if not med[k].get(f) and e.get(f):
                    med[k][f] = e.get(f)

    # 1. Activity events in `year` (oldest → newest)
    items_y = sorted(
        (i for i in act_items if i.get("at") and dt.datetime.fromtimestamp(i["at"]).year == year),
        key=lambda x: (x["at"], x.get("id", 0)),
    )
    first_watch_eps = collections.Counter()  # int mid -> first-watch episodes
    rewatch_eps = collections.Counter()      # int mid -> rewatch episodes
    months = collections.Counter()           # 1..12 -> episodes
    month_top = collections.defaultdict(collections.Counter)
    logged_days = collections.Counter()      # date -> episodes (day-accurate)
    logged_day_top = collections.defaultdict(collections.Counter)
    last_ep = {}                             # int mid -> highest first-watch episode in year
    last_rw_ep = {}                          # int mid -> highest episode in current rewatch run
    act_completed = set()                    # int mid already completed in activity
    completed_order = []                     # (iso_date, int mid)
    rewatched_order = []                     # (iso_date, int mid)
    dated_shows = []                         # (date, int mid) for earliest show of year
    act_dates = set()                        # iso dates with activity
    all_dates = []                           # all real dates contributing to the year
    act_watch_dates = []                     # dates from activity watch logs
    has_list_completions = False             # True when episodes include completed/list dates

    # Episodes the log already shows in earlier years count there, not again
    # when the show is finished this year (a binge across New Year).
    for i in act_items:
        mid = i.get("mid")
        if not mid or not i.get("at") or dt.datetime.fromtimestamp(i["at"]).year >= year:
            continue
        if i.get("status") == "watched episode" and i.get("to") is not None:
            last_ep[mid] = max(last_ep.get(mid, 0), int(i["to"]))
        elif i.get("status") == "completed":
            m = med.get(str(mid)) or {}
            tot = int(m.get("episodes") or (entries_by_id.get(mid) or {}).get("progress") or 0)
            last_ep[mid] = max(last_ep.get(mid, 0), tot)

    def beyond(mid, d, n):
        months[d.month] += n
        month_top[d.month][mid] += n
        if listed is not None:
            listed.append({"mid": mid, "day": d.isoformat(), "eps": n})

    for i in items_y:
        mid = i.get("mid")
        if not mid:
            continue
        m = med.get(str(mid)) or {}
        d = dt.datetime.fromtimestamp(i["at"]).date()
        act_dates.add(d.isoformat())
        st = i.get("status")
        if st in _WATCH_STATUS and i.get("from") is not None and i.get("to") is not None:
            n = max(1, int(i["to"]) - int(i["from"]) + 1)
            if st == "rewatched episode":
                rewatch_eps[mid] += n
                last_rw_ep[mid] = max(last_rw_ep.get(mid, 0), int(i["to"]))
                rewatched_order.append((d.isoformat(), mid))
            else:
                first_watch_eps[mid] += n
                last_ep[mid] = max(last_ep.get(mid, 0), int(i["to"]))
            months[d.month] += n
            month_top[d.month][mid] += n
            logged_days[d] += n
            logged_day_top[d][mid] += n
            all_dates.append(d)
            act_watch_dates.append(d)
            dated_shows.append((d, mid))
        elif st == "completed":
            act_completed.add(mid)
            completed_order.append((d.isoformat(), mid))
            all_dates.append(d)
            dated_shows.append((d, mid))
            tot = int(m.get("episodes") or (entries_by_id.get(mid) or {}).get("progress") or 0)
            rem = max(0, tot - last_ep.get(mid, 0))
            if rem > 0:
                has_list_completions = True
                first_watch_eps[mid] += rem
                beyond(mid, d, rem)
                last_ep[mid] = tot
        elif st == "rewatched":
            tot = int(m.get("episodes") or (entries_by_id.get(mid) or {}).get("episodes") or 0)
            rem = max(0, tot - last_rw_ep.get(mid, 0))
            rewatched_order.append((d.isoformat(), mid))
            all_dates.append(d)
            dated_shows.append((d, mid))
            if rem > 0:
                rewatch_eps[mid] += rem
                beyond(mid, d, rem)
            last_rw_ep[mid] = 0

    # 2. Merge list entries (skip bulk-import dates, never double-count activity)
    bulk_dates = _bulk_import_dates(entries, year, act_dates)
    prefix = f"{year}-"
    for e in entries:
        mid = e.get("id")
        if not mid:
            continue
        st = e.get("status")
        ca = e.get("completed_at") or ""
        sa = e.get("started_at") or ""
        if st in ("COMPLETED", "REPEATING"):
            ds = ca[:10] if (isinstance(ca, str) and ca.startswith(prefix)) else (
                sa[:10] if (not ca and isinstance(sa, str) and sa.startswith(prefix)) else ""
            )
            d = _parse_iso_date(ds)
            if not d or ds in bulk_dates:
                continue
            if mid not in act_completed:
                act_completed.add(mid)
                completed_order.append((ds, mid))
                all_dates.append(d)
                dated_shows.append((d, mid))
                tot = int(e.get("episodes") or e.get("progress") or 0)
                rem = max(0, tot - max(first_watch_eps.get(mid, 0), last_ep.get(mid, 0)))
                if rem > 0:
                    has_list_completions = True
                    first_watch_eps[mid] += rem
                    beyond(mid, d, rem)
        elif st in ("CURRENT", "PAUSED") and isinstance(sa, str) and sa.startswith(prefix) and not first_watch_eps.get(mid):
            d = _parse_iso_date(sa)
            prog = int(e.get("progress") or 0)
            if d and prog > 0:
                has_list_completions = True
                first_watch_eps[mid] += prog
                beyond(mid, d, prog)
                all_dates.append(d)
                dated_shows.append((d, mid))

    per_show = first_watch_eps + rewatch_eps

    # 3. For MAL, supplement day-accurate stats (biggest day / streak) from local hub.db playback
    if svc == "mal":
        lrows, lshows, _ = _local_history(year)
        for eid, sid, _, d in lrows:
            aid = (lshows.get(sid) or {}).get("anilist_id")
            key_mid = aid if (aid and str(aid) in med) else None
            logged_days[d] += 1
            if key_mid:
                logged_day_top[d][key_mid] += 1
            all_dates.append(d)

    total_eps = sum(per_show.values())
    if total_eps == 0 and not completed_order:
        return {"state": "empty", "source": source, "year": year,
                "available_years": avail_years, "syncing": syncing}

    # Franchise-grouped Top 5 (matches Journal's Most watched)
    fr_map = _franchise_map()
    fr_eps = collections.Counter()
    fr_seasons = collections.defaultdict(set)
    fr_rep = {}  # fid -> (pos, -eps, mid)
    for mid, n in per_show.items():
        fid, pos = fr_map.get(mid, (mid, 0))
        fr_eps[fid] += n
        fr_seasons[fid].add(mid)
        cand = (pos, -n, mid)
        if fid not in fr_rep or cand < fr_rep[fid]:
            fr_rep[fid] = cand

    top_fids = sorted(
        fr_eps,
        key=lambda f: (-fr_eps[f], (med.get(str(fr_rep[f][2])) or {}).get("title") or ""),
    )[:5]
    top = [
        {"id": str(fr_rep[f][2]), "episodes": fr_eps[f], "seasons": len(fr_seasons[f])}
        for f in top_fids
    ]

    # Hours (AniList's own method: episodes × episode duration)
    total_mins = sum(n * int((med.get(str(mid)) or {}).get("duration") or 0) for mid, n in per_show.items())
    hours = round(total_mins / 60) if total_mins > 0 else None

    # Genres
    genres = collections.Counter()
    for mid, n in per_show.items():
        for g in (med.get(str(mid)) or {}).get("genres") or []:
            genres[g] += n

    # Day-accurate stats
    days_n, streak, big_day = _day_stats(logged_days, logged_day_top)
    if big_day and big_day["top"] is not None:
        big_day["top"] = str(big_day["top"])

    # Months: shows finished per month (exact completion dates; never guesses when
    # unlogged episodes were watched). Falls back to logged episodes if nothing finished.
    fin_by_month = collections.defaultdict(list)  # month -> list of unique mid finished that month
    seen_fin_mid = set()
    for ds, mid in sorted(completed_order, reverse=True):
        if mid in seen_fin_mid:
            continue
        seen_fin_mid.add(mid)
        fd = _parse_iso_date(ds)
        if fd:
            fin_by_month[fd.month].append(mid)

    use_finished_months = any(fin_by_month.values())
    months_mode = "finished" if use_finished_months else "episodes"
    months_out = []
    for m in range(1, 13):
        if use_finished_months:
            fmids = fin_by_month.get(m) or []
            top_m = max(fmids, key=lambda x: (per_show.get(x, 0), int((med.get(str(x)) or {}).get("episodes") or 0))) if fmids else None
            months_out.append({"month": m, "shows": len(fmids), "episodes": months.get(m, 0),
                               "top": str(top_m) if top_m is not None else None})
        else:
            top_m = month_top[m].most_common(1)[0][0] if month_top.get(m) else None
            months_out.append({"month": m, "shows": 0, "episodes": months.get(m, 0),
                               "top": str(top_m) if top_m is not None else None})
    if use_finished_months:
        busiest = max(months_out, key=lambda x: (x["shows"], x["episodes"], x["month"])) if any(x["shows"] for x in months_out) else None
    else:
        busiest = max(months_out, key=lambda x: (x["episodes"], x["month"])) if any(x["episodes"] for x in months_out) else None

    completed_ids = [str(mid) for mid in dict.fromkeys(m for _, m in sorted(completed_order, reverse=True))]
    rewatched_ids = [str(mid) for mid in dict.fromkeys(m for _, m in sorted(rewatched_order, reverse=True))]

    def _group_by_franchise(order_pairs, eps_source):
        """Collapse entries into one card per franchise, ordered newest first,
        keeping up to 3 poster-bearing season/entry IDs in watch order."""
        grp_latest = {}   # fid -> latest iso date
        grp_mids = collections.defaultdict(set)
        grp_rep = {}      # fid -> (pos, -eps, mid)
        for ds, mid in sorted(order_pairs, reverse=True):
            fid, pos = fr_map.get(mid, (mid, 0))
            if fid not in grp_latest or ds > grp_latest[fid]:
                grp_latest[fid] = ds
            grp_mids[fid].add(mid)
            cand = (pos, -eps_source.get(mid, 0), mid)
            if fid not in grp_rep or cand < grp_rep[fid]:
                grp_rep[fid] = cand
        ordered_fids = sorted(grp_latest, key=lambda f: (grp_latest[f], grp_rep[f][2]), reverse=True)
        out = []
        for f in ordered_fids:
            mids = list(grp_mids[f])
            picked = sorted(mids, key=lambda m: (
                0 if (med.get(str(m)) or {}).get("poster") else 1,
                fr_map.get(m, (m, 0))[1],
                -eps_source.get(m, 0),
                m,
            ))
            out.append({
                "id": str(grp_rep[f][2]),
                "count": len(mids),
                "episodes": sum(eps_source.get(m, 0) for m in mids),
                "items": [str(m) for m in picked],
            })
        return out

    finished_groups = _group_by_franchise(completed_order, per_show)
    rewatched_groups = _group_by_franchise(rewatched_order, rewatch_eps)
    first = None
    if dated_shows:
        fd, fm = min(dated_shows, key=lambda x: (x[0], (med.get(str(x[1])) or {}).get("title") or ""))
        first = {"id": str(fm), "date": fd.isoformat()}
    earliest = min(all_dates) if all_dates else None
    since = earliest.isoformat() if (earliest and earliest > dt.date(year, 1, 15)) else None
    act_since = None
    if act_watch_dates and earliest:
        first_act = min(act_watch_dates)
        if first_act > earliest + dt.timedelta(days=14):
            act_since = first_act.isoformat()

    used = ({t["id"] for t in top} | set(completed_ids) | set(rewatched_ids)
            | {g["id"] for g in finished_groups} | {g["id"] for g in rewatched_groups}
            | {mid for g in finished_groups for mid in g["items"]}
            | {mid for g in rewatched_groups for mid in g["items"]}
            | {m["top"] for m in months_out if m["top"]})
    if first:
        used.add(first["id"])
    if big_day and big_day["top"]:
        used.add(big_day["top"])

    return {
        "state": "ready", "source": source, "year": year, "available_years": avail_years,
        "syncing": syncing, "since": since, "activity_since": act_since,
        "has_list_completions": has_list_completions, "months_mode": months_mode,
        "episodes": total_eps, "hours": hours, "shows": len(per_show),
        "finished_count": len(completed_ids), "days": days_n, "streak": streak,
        "first": first, "rewatched": rewatched_ids, "rewatched_groups": rewatched_groups,
        "rewatch_episodes": sum(rewatch_eps.values()),
        "top": top, "months": months_out, "busiest_month": busiest, "big_day": big_day,
        "genres": genres.most_common(5), "completed": completed_ids, "finished_groups": finished_groups,
        "media": {k: _pack_media(med[k], k) for k in used if k in med},
    }


def _year_has_enough(year, act_items, entries, svc, al_user):
    """True when `year` already has at least 5 episodes of activity/completions."""
    eps = 0
    prefix = f"{year}-"
    for it in act_items:
        if it.get("at") and dt.datetime.fromtimestamp(it["at"]).year == year:
            if it.get("status") in _WATCH_STATUS and it.get("from") is not None and it.get("to") is not None:
                eps += max(1, int(it["to"]) - int(it["from"]) + 1)
            elif it.get("status") == "completed":
                eps += 1
            if eps >= 5:
                return True
    for e in entries:
        ca = e.get("completed_at") or ""
        if isinstance(ca, str) and ca.startswith(prefix) and e.get("status") in ("COMPLETED", "REPEATING"):
            eps += int(e.get("episodes") or e.get("progress") or 1)
            if eps >= 5:
                return True
    if not al_user:
        rows, _, _ = _local_history(year)
        if len(rows) >= 5:
            return True
    return False
