"""AniList API: requests, rate limiting, OAuth, entry state and user data."""

import socket
import http.client
import json
import math
import os
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import database, mal, sync, system, util
from .config import config


ANILIST_URL = "https://graphql.anilist.co"
# The spine's cache query. genres + nextAiringEpisode landed with the
# round-4 UI rework (genre hints/tray, home airing panel, stats panels);
# old caches just lack the fields until the next refresh — additive
# (airingAt joined for the home countdown, TODO 48).
_USER_FIELDS = ("name mediaListOptions{scoreFormat} statistics{anime{episodesWatched minutesWatched meanScore count}}"
                " favourites{anime(perPage:50){nodes{id}}}")
_LIST_FIELDS = ("lists{ entries{ status progress repeat startedAt{year month day} completedAt{year month day}"
                " score(format:POINT_10) score100: score(format:POINT_100) updatedAt media{ id status averageScore"
                " popularity season episodes format duration startDate{year} genres nextAiringEpisode{ episode"
                " timeUntilAiring airingAt } coverImage{extraLarge color} bannerImage title{english romaji} } } }")
ANILIST_USER_QUERY = ("query($name:String){ User(name:$name){ " + _USER_FIELDS + " }"
                      " MediaListCollection(userName:$name, type:ANIME){ " + _LIST_FIELDS + " } }")
# By the account's id (stored at connect): a renamed account still reads,
# and with its token the private entries come too. The name query stays
# for token files from before the id was kept.
ANILIST_USER_QUERY_ID = ("query($id:Int){ User(id:$id){ " + _USER_FIELDS + " }"
                         " MediaListCollection(userId:$id, type:ANIME){ " + _LIST_FIELDS + " } }")
MEDIA_FIELDS = """id title{romaji english native} format episodes duration averageScore popularity seasonYear startDate{year}
coverImage{extraLarge color} bannerImage description
relations{edges{relationType node{id format}}}
streamingEpisodes{title thumbnail}"""
MEDIA_QUERY_SEARCH = "query($search:String){Media(search:$search,type:ANIME){" + MEDIA_FIELDS + "}}"
MEDIA_QUERY_ID = "query($id:Int){Media(id:$id,type:ANIME){" + MEDIA_FIELDS + "}}"
MEDIA_QUERY_CANDIDATES = "query($search:String){Page(perPage:10){media(search:$search,type:ANIME){" + MEDIA_FIELDS + "}}}"


def anilist_cache_read():
    """The cached AniList list payload WITHOUT touching the network — the
    spine's data source. /api/library polls every few seconds and must never
    stall on a GraphQL round-trip; freshness comes from the background
    refresh loop and /api/anilist visits instead. Returns None when absent
    or stale."""
    cached = anilist_cache_stale()
    if cached and time.time() - cached.get("_ts", 0) < 900:
        return cached
    return None


def anilist_cache_stale():
    """The last-known AniList cache at ANY age — the spine's fallback when
    the fresh cache has expired but the account is connected (Decision 6:
    a failed warm-up, a long session without an AniList tab visit, or an
    outage must not silently flip the library into local mode). None only
    when nothing has ever been fetched."""
    which = service()
    cached = _cache_raw(which)
    # The lists belong to the service and account in use (Decision 75): never another's.
    if not (cached and cached.get("user") and (cached.get("service") == "mal") == (which == "mal")):
        return None
    acc = account_id(which)
    if acc is not None and cached.get("_account_id") is not None and str(cached["_account_id"]) != str(acc):
        return None
    return cached


def cache_path(which=None):
    """Each service keeps its own lists (Decision 75), so a switch shows the
    last known ones at once while they are read again."""
    if (which or service()) == "mal":
        return config.ANILIST_CACHE.with_name("mal_cache.json")
    return config.ANILIST_CACHE


def _cache_raw(which=None):
    try:
        cached = json.loads(system.read_bytes(cache_path(which)))
        return cached if isinstance(cached, dict) else None
    except Exception:
        return None


# --- AniList entry state (TODO 9): authenticated per-release reads + edits ---

ENTRY_STATE_QUERY = """query($id:Int,$fmt:ScoreFormat){
Media(id:$id,type:ANIME){
 id format episodes popularity favourites
 nextAiringEpisode{ airingAt episode timeUntilAiring }
 studios(isMain:true){ nodes{ name } }
 mediaListEntry{ status score(format:$fmt) score100: score(format:POINT_100) progress repeat startedAt{year month day} completedAt{year month day} }
}
Viewer{ mediaListOptions{scoreFormat} favourites{ anime(perPage:50){ pageInfo{hasNextPage} nodes{id} } } }
}"""

# Media.isFavourite is unreliable: AniList keeps serving the old value for
# minutes after a ToggleFavourite (found live 2026-10-22), so the panel and
# the toggle's verify read it wrong. The Viewer's own favourites list is
# current — is_favourite is read from it instead.
FAVOURITES_PAGE_QUERY = """query($page:Int){ Viewer{ favourites{
 anime(page:$page,perPage:50){ pageInfo{hasNextPage} nodes{id} } } } }"""

ENTRY_STATUS = ("CURRENT", "PLANNING", "COMPLETED", "DROPPED", "PAUSED",
                "REPEATING")

_SCORE_MAX = {"POINT_100": 100, "POINT_10_DECIMAL": 10, "POINT_10": 10,
              "POINT_5": 5, "POINT_3": 3}


def _score_norm(value, fmt):
    """A user-format score → the 0-100 scale (Decision 23.6: precision
    -preserving comparisons — POINT_10's 8 and DECIMAL's 8.0 are the same
    vote, and 8.5 must not round-conflict against a stale POINT_10 read)."""
    if value is None or fmt not in _SCORE_MAX:
        return None
    return float(value) * 100.0 / _SCORE_MAX[fmt]


def score_from100(s100, fmt):
    """A 0-100 score (the list's score100) in the user's own format: 85 →
    8.5 (POINT_10_DECIMAL), 9 (POINT_10), 4 (POINT_5). None when unknown."""
    if s100 is None or fmt not in _SCORE_MAX:
        return None
    scaled = float(s100) * _SCORE_MAX[fmt] / 100.0
    if fmt == "POINT_10_DECIMAL":
        return math.floor(scaled * 10.0 + 0.5) / 10.0
    return int(math.floor(scaled + 0.5))


_viewer_score_formats = {}


def _score_format():
    # Any age: the user's scoring format rarely changes, and falling back to
    # POINT_10 after 15 min offline would save an 8/10 as 8/100.
    cached = anilist_cache_stale()
    if cached and cached.get("score_format"):
        return cached["score_format"]
    acc = account_id("anilist")
    if acc is not None and str(acc) in _viewer_score_formats:
        return _viewer_score_formats[str(acc)]
    return "POINT_10"


def _fuzzy_date_str(fd):
    """AniList FuzzyDate {year,month,day} → 'YYYY-MM-DD' (partial OK)."""
    if not fd or not fd.get("year"):
        return None
    out = str(fd["year"])
    if fd.get("month"):
        out += "-%02d" % fd["month"]
        if fd.get("day"):
            out += "-%02d" % fd["day"]
    return out


def _state_key(media_id):
    """The stored panel read of the service in use (or picked, `using`):
    each service keeps its own (Decision 83)."""
    return ("entry-state:v1:mal:%d" if service() == "mal" else "entry-state:v1:%d") % media_id


def _state_fits(state):
    """A stored read belongs to the service asked for (reads stored before
    Decision 83 shared one key; a MAL read says so)."""
    return (isinstance(state, dict) and state.get("service") == "mal") == (service() == "mal")


def forget_entry_state(media_id):
    database.cache_del(_state_key(media_id))


def forget_entry_states():
    """Every stored panel read: they belong to the account that read them,
    and the panel serves them at any age while it reads again."""
    with database.db() as c:
        c.execute("DELETE FROM catalog_cache WHERE key LIKE 'entry-state:v1:%'")


ENTRY_STATE_FRESH = 30
_entry_refreshing = set()


def anilist_entry_state_quick(media_id):
    """The panel's read (GET /api/entry, TODO 61): never waits on AniList
    when something is known. Fresh (< 30 s) is served as is; an older read,
    or — first open — the entry as the cached lists have it, is served with
    "stale": True while a live read runs in the background (the page asks
    again). Nothing known (not on the cached lists) is the live read."""
    row = database.cache_get_ts(_state_key(media_id))
    if row and not _state_fits(row[0]):
        row = None
    if row and time.time() - row[1] < ENTRY_STATE_FRESH:
        return row[0]
    known = row[0] if row else entry_state_from_lists(media_id)
    if not known:
        return anilist_entry_state(media_id)
    entry_state_refresh_async(media_id)
    return dict(known, stale=True)


def entry_state_refresh_async(media_id):
    which = service()
    if (which, media_id) in _entry_refreshing:
        return
    _entry_refreshing.add((which, media_id))

    def run():
        try:
            # No cache_del first: anilist_entry_state's 30 s ttl already
            # skips the stored read, and it stays the fallback if this fails.
            with using(which):  # the editor's pick follows into the thread
                anilist_entry_state(media_id)
        except Exception as e:
            util.log("entry %s not refreshed: %s" % (media_id, e))
        finally:
            _entry_refreshing.discard((which, media_id))

    threading.Thread(target=run, daemon=True).start()


def entry_state_from_lists(media_id):
    """The panel's state as the cached lists know it (same shape as the live
    read; the read-only extras — popularity, studios — stay empty until it
    answers). None when the entry isn't on the cached lists or the cache
    predates the list fields the panel needs."""
    cached = anilist_cache_stale()
    e = next((x for x in (cached or {}).get("entries") or [] if x.get("id") == media_id), None)
    if not e or "started_at" not in e:
        return None
    from . import library  # library imports this module
    fmt = cached.get("score_format") or "POINT_10"
    score = score_from100(e.get("score100"), fmt)
    nxt = e.get("next_episode")
    if nxt and nxt.get("at"):
        nxt = {"number": nxt["number"], "in_seconds": int(nxt["at"] - time.time())}
    elif nxt:
        nxt = {"number": nxt["number"], "in_seconds": nxt.get("in_seconds")}
    return {"media_id": media_id, "format": e.get("format"), "episodes": e.get("episodes"),
            "popularity": None, "favourites": None,
            **({"service": "mal", "mal_id": e.get("mal_id")} if cached.get("service") == "mal" else {}),
            "is_favourite": None if cached.get("service") == "mal" else media_id in library.spine_favourites(cached),
            "studios": [], "next_episode": nxt,
            "score_format": fmt, "score_max": _SCORE_MAX.get(fmt, 10),
            "entry": {"status": e.get("status"), "score": score, "progress": e.get("progress") or 0,
                      "repeat": e.get("repeat") or 0, "started_at": e.get("started_at"),
                      "completed_at": e.get("completed_at")}}


_list_cache_lock = threading.Lock()
_recent_patches = {}  # (which, str(account)) -> {media_id: (patched_at, state_copy)}
_RECENT_PATCH_TTL = 120.0


def _apply_state_to_lists(cached, media_id, state):
    """Apply a confirmed entry state onto a cached lists dict in place.
    Returns True if the entry existed and was updated."""
    ent = (state or {}).get("entry") if isinstance(state, dict) else None
    if not ent or not ent.get("status"):
        return False
    row = next((x for x in cached.get("entries") or [] if x.get("id") == media_id), None)
    if row is None:
        return False
    row["status"] = ent["status"]
    for k in ("progress", "repeat", "started_at", "completed_at"):
        if k in ent:
            row[k] = ent[k] if ent[k] is not None or k.endswith("_at") else 0
    fmt = state.get("score_format") or cached.get("score_format") or "POINT_10"
    if ent.get("score") is not None and fmt in _SCORE_MAX:
        row["score100"] = round(float(ent["score"]) * 100.0 / _SCORE_MAX[fmt])
        row["score"] = score_from100(row["score100"], "POINT_10")  # the list query reads POINT_10
    elif "score" in ent:  # cleared (MyAnimeList answers no score as None)
        row["score100"] = row["score"] = 0
    if state.get("is_favourite") is not None:
        favs = [i for i in cached.get("favourites") or [] if i != media_id]
        cached["favourites"] = favs + [media_id] if state["is_favourite"] else favs
    return True


def list_cache_apply(media_id, state):
    """Fold a confirmed save into the cached lists, so the spine (Home's
    airing section, the library's status filters) shows it on the next
    /api/library instead of after the 5-15 min list refresh. `state` is an
    entry-state answer. An entry the cached lists don't hold yet (just
    added) can't be built from it: the whole list is refetched instead."""
    ent = (state or {}).get("entry") if isinstance(state, dict) else None
    if not ent or not ent.get("status"):
        return
    with _list_cache_lock:
        cached = anilist_cache_stale()
        which = ("mal" if cached.get("service") == "mal" else "anilist") if cached else (service() or "anilist")
        acc = account_id(which)
        now = time.time()
        bucket = _recent_patches.setdefault((which, str(acc)), {})
        bucket[media_id] = (now, json.loads(json.dumps(state)))
        for mid in [k for k, (t, _) in bucket.items() if now - t > _RECENT_PATCH_TTL]:
            bucket.pop(mid, None)
        if cached:
            if not _apply_state_to_lists(cached, media_id, state):
                if not picked():  # a paused service's lists are read when it's in use again
                    threading.Thread(target=_list_refetch, daemon=True).start()
            else:
                path = cache_path(which)
                tmp = path.with_suffix(".patch.tmp")
                tmp.write_text(json.dumps(cached), encoding="utf-8")  # keeps _ts: the list's own age
                system.replace(tmp, path)
    # Advance auto-catch-up's high-water mark for our own confirmed push so an
    # intentional local unwatch right after is never re-ticked (S2-sync-1).
    if ent.get("progress") is not None:
        try:
            sync.note_catch_up_seen(media_id, ent.get("status"), ent.get("progress"), which=which, acc=acc)
        except Exception as e:
            util.log("catch-up mark not updated: %s" % e)


def list_cache_drop(media_id):
    """A removed entry leaves the cached lists at once, as list_cache_apply
    folds a save in; a save from just before no longer comes back with the
    next refresh either."""
    with _list_cache_lock:
        cached = anilist_cache_stale()
        which = ("mal" if cached.get("service") == "mal" else "anilist") if cached else (service() or "anilist")
        _recent_patches.get((which, str(account_id(which))), {}).pop(media_id, None)
        if not cached:
            return
        cached["entries"] = [e for e in cached.get("entries") or [] if e.get("id") != media_id]
        path = cache_path(which)
        tmp = path.with_suffix(".patch.tmp")
        tmp.write_text(json.dumps(cached), encoding="utf-8")
        system.replace(tmp, path)


def _list_refetch():
    try:
        anilist_user_data(force=True)
    except Exception as e:
        util.log("AniList lists not refreshed after a save: %s" % e)


def anilist_entry_state(media_id):
    """Live AniList release state for the editing surface (TODO 9): the
    user's list entry, score in THEIR scoring format, favourite flag, plus
    the read-only info Decision 10 wants (popularity, studios, airing
    countdown). Authenticated — mediaListEntry/isFavourite need the Viewer.
    Cached ~30 s so panel re-renders don't hammer the API."""
    key = _state_key(media_id)
    cached = database.cache_get(key, ttl=ENTRY_STATE_FRESH)
    if cached and _state_fits(cached):
        return cached
    if service() == "mal":
        # MyAnimeList is the account (Decision 75).
        out = mal.entry_state(media_id)
        if out:
            database.cache_put(key, out)
        return out
    fmt = _score_format()
    data = anilist_mutation(ENTRY_STATE_QUERY, {"id": media_id, "fmt": fmt})
    if not data:
        return None
    m = (data.get("Media") if isinstance(data, dict) else None)
    if not m:
        return None
    st = m.get("mediaListEntry") or {}
    viewer_fmt = (((data.get("Viewer") or {}).get("mediaListOptions") or {}).get("scoreFormat"))
    score = st.get("score")
    if viewer_fmt in _SCORE_MAX:
        acc = account_id("anilist")
        if acc is not None:
            _viewer_score_formats[str(acc)] = viewer_fmt
        if viewer_fmt != fmt:
            fmt = viewer_fmt
            if st.get("score100") is not None:
                score = score_from100(st.get("score100"), fmt)
    out = {
        "media_id": m["id"],
        "format": m.get("format"),
        "episodes": m.get("episodes"),
        "popularity": m.get("popularity"),
        "favourites": m.get("favourites"),
        "is_favourite": _in_favourites(m["id"], ((data.get("Viewer") or {})
                                                 .get("favourites") or {}).get("anime")),
        "studios": [n.get("name") for n in
                    ((m.get("studios") or {}).get("nodes") or [])
                    if n.get("name")],
        "next_episode": ({"number": m["nextAiringEpisode"]["episode"],
                          "in_seconds": m["nextAiringEpisode"]["timeUntilAiring"]}
                         if m.get("nextAiringEpisode") else None),
        "score_format": fmt,
        "score_max": _SCORE_MAX.get(fmt, 10),
        "entry": {
            "status": st.get("status"),
            "score": score,
            "progress": st.get("progress"),
            "repeat": st.get("repeat") or 0,
            "started_at": _fuzzy_date_str(st.get("startedAt")),
            "completed_at": _fuzzy_date_str(st.get("completedAt")),
        },
    }
    database.cache_put(key, out)
    return out


# --- About extras (TODO 172, 260): genres, tags, characters, studios, trailer,
# rankings, streaming links and non-franchise related anime for the show page's
# About section. Public data, no login. Its own query, so the franchise walk
# (FRANCHISE_FIELDS, up to 60 entries) stays small.

ABOUT_QUERY = """query($id:Int){Media(id:$id,type:ANIME){ id genres
 studios(isMain:true){ nodes{ id name } }
 trailer{ id site thumbnail }
 rankings{ rank type allTime year season context }
 externalLinks{ url site type }
 relations{ edges{ relationType node{ id type format status averageScore seasonYear
  title{ english romaji } coverImage{ extraLarge color } } } }
 tags{ name rank isMediaSpoiler isGeneralSpoiler isAdult }
 characters(sort:[ROLE,RELEVANCE,ID],perPage:18){ edges{ role
  node{ id name{full} image{large} }
  voiceActors(sort:[RELEVANCE,ID]){ id name{full} image{large medium} languageV2 } } } }}"""
ABOUT_CACHE_VER = "v4"
ABOUT_FRESH = 3 * 24 * 3600
ABOUT_TAG_MIN_RANK = 50  # AniList's own rank: lower ones are weak votes
ABOUT_TAGS_MAX = 12
_ABOUT_IN_ORDER = {"SEQUEL", "PREQUEL", "PARENT", "SIDE_STORY", "SUMMARY"}
_TRAILER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def _img(i):
    return (i or {}).get("large") or (i or {}).get("medium")


def _trailer_shape(tr):
    if not isinstance(tr, dict):
        return None
    tid = str(tr.get("id") or "").strip()
    site = str(tr.get("site") or "").strip().lower()
    if not _TRAILER_ID_RE.fullmatch(tid) or site not in ("youtube", "dailymotion"):
        return None
    url = ("https://www.youtube.com/watch?v=%s" % tid if site == "youtube"
           else "https://www.dailymotion.com/video/%s" % tid)
    thumb = tr.get("thumbnail")
    if not isinstance(thumb, str) or not thumb.startswith("https://"):
        thumb = "https://i.ytimg.com/vi/%s/hqdefault.jpg" % tid if site == "youtube" else None
    return {"id": tid, "site": site, "url": url, "thumbnail": thumb}


def _rankings_shape(rows):
    out, seen = [], set()
    items = [r for r in (rows or []) if isinstance(r, dict) and isinstance(r.get("rank"), int)
             and r["rank"] > 0 and (r.get("allTime") or r["rank"] <= 100) and r.get("context")]
    items.sort(key=lambda r: (0 if r.get("allTime") else 1, r["rank"]))
    for r in items:
        key = (r.get("type"), bool(r.get("allTime")), r.get("year"), r.get("season"))
        if key in seen:
            continue
        seen.add(key)
        out.append({"rank": r["rank"], "type": r.get("type"), "all_time": bool(r.get("allTime")),
                    "year": r.get("year"), "season": r.get("season"), "context": r.get("context")})
        if len(out) >= 3:
            break
    return out


def _watch_on_shape(links):
    out, seen = [], set()
    for l in links or []:
        if not isinstance(l, dict) or l.get("type") != "STREAMING":
            continue
        site = (l.get("site") or "").strip()
        url = (l.get("url") or "").strip()
        if not site or not url.startswith("https://") or site.lower() in seen:
            continue
        seen.add(site.lower())
        out.append({"site": site, "url": url})
        if len(out) >= 6:
            break
    return out


def _related_shape(rels):
    out, seen = [], set()
    for e in ((rels or {}).get("edges") or []):
        rt = e.get("relationType")
        n = e.get("node") or {}
        if not rt or rt in _ABOUT_IN_ORDER or n.get("type") != "ANIME" or not n.get("id") or n["id"] in seen:
            continue
        seen.add(n["id"])
        t, c = n.get("title") or {}, n.get("coverImage") or {}
        title = t.get("english") or t.get("romaji")
        if not title:
            continue
        out.append({"id": n["id"], "relation": rt, "title": title, "format": n.get("format"),
                    "year": n.get("seasonYear"), "average": n.get("averageScore"),
                    "poster": c.get("extraLarge"), "color": c.get("color")})
        if len(out) >= 12:
            break
    return out


def _about_shape(m):
    tags = [{"name": t["name"], "rank": t.get("rank") or 0,
             "spoiler": bool(t.get("isMediaSpoiler") or t.get("isGeneralSpoiler"))}
            for t in (m.get("tags") or [])
            if t.get("name") and not t.get("isAdult") and (t.get("rank") or 0) >= ABOUT_TAG_MIN_RANK]
    tags.sort(key=lambda t: -t["rank"])
    chars = []
    for e in ((m.get("characters") or {}).get("edges") or []):
        n = e.get("node") or {}
        if not (n.get("name") or {}).get("full"):
            continue
        va = {}
        for v in e.get("voiceActors") or []:
            lang = {"Japanese": "ja", "English": "en"}.get(v.get("languageV2"))
            if lang and lang not in va and (v.get("name") or {}).get("full"):
                va[lang] = v
        chars.append({"id": n.get("id"), "name": n["name"]["full"],
                      "image": _img(n.get("image")),
                      "role": e.get("role"),
                      "ja": va["ja"]["name"]["full"] if "ja" in va else None,
                      "en": va["en"]["name"]["full"] if "en" in va else None,
                      "ja_id": va["ja"].get("id") if "ja" in va else None,
                      "en_id": va["en"].get("id") if "en" in va else None,
                      "ja_image": _img((va.get("ja") or {}).get("image")),
                      "en_image": _img((va.get("en") or {}).get("image"))})
    studios = [{"id": s["id"], "name": s["name"]}
               for s in ((m.get("studios") or {}).get("nodes") or [])
               if s.get("id") and s.get("name")]
    return {"id": m["id"], "genres": [g for g in (m.get("genres") or []) if g],
            "tags": tags[:ABOUT_TAGS_MAX], "characters": chars,
            "studios": studios, "trailer": _trailer_shape(m.get("trailer")),
            "rankings": _rankings_shape(m.get("rankings")),
            "watch_on": _watch_on_shape(m.get("externalLinks")),
            "related": _related_shape(m.get("relations"))}


def about_key(media_id):
    return "media-about:%s:%d" % (ABOUT_CACHE_VER, media_id)


def media_about(media_id):
    """The About extras for one entry, cached a few days. A failed read
    falls back to the stored copy at any age; with none, it raises."""
    key = about_key(media_id)
    row = database.cache_get_ts(key)
    if row and time.time() - row[1] < ABOUT_FRESH:
        return row[0]
    try:
        m = ((anilist_request({"query": ABOUT_QUERY, "variables": {"id": media_id}}) or {})
             .get("data") or {}).get("Media")
    except Exception:
        if row:
            return row[0]
        raise
    if not m:
        return None
    out = _about_shape(m)
    database.cache_put(key, out)
    return out


def _fav_page(conn):
    """A favourites page → (ids, has_next)."""
    conn = conn or {}
    return ({n.get("id") for n in conn.get("nodes") or []},
            bool((conn.get("pageInfo") or {}).get("hasNextPage")))


def _in_favourites(media_id, first):
    """Is media_id on the Viewer's favourites? Starts from the page the
    caller already has and walks the rest only while it is not found."""
    ids, more = _fav_page(first)
    page = 1
    while media_id not in ids and more and page < 20:
        page += 1
        data = anilist_mutation(FAVOURITES_PAGE_QUERY, {"page": page}) or {}
        ids, more = _fav_page(((data.get("Viewer") or {}).get("favourites") or {}).get("anime"))
    return media_id in ids


def _fuzzy_date_frag(s):
    """"YYYY-MM-DD"/"YYYY-MM"/"YYYY" → FuzzyDateInput fragment, or None."""
    if not s:
        return None
    parts = str(s).split("-")
    try:
        y = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else None
        d = int(parts[2]) if len(parts) > 2 else None
    except (ValueError, TypeError):
        return None
    if not 1 <= y <= 2100:
        return None
    frag = "year: %d" % y
    if m:
        if not 1 <= m <= 12:
            return None
        frag += ", month: %d" % m
        if d:
            if not 1 <= d <= 31:
                return None
            frag += ", day: %d" % d
    return frag


def anilist_entry_save(media_id, patch):
    """SaveMediaListEntry through the chokepoint — only fields present in
    the patch are sent (Decision 18.4: changed fields, not stale entries).
    Returns the fresh entry state, or an {"error": ...} dict on failure."""
    if service() == "mal":
        return mal.entry_save(media_id, patch)
    fields = []
    if "status" in patch:
        if patch["status"] not in ENTRY_STATUS:
            return {"error": "invalid status"}
        fields.append("status: %s" % patch["status"])
    if "score" in patch:
        fields.append("score: %s" % repr(float(patch["score"])))
    if "progress" in patch:
        fields.append("progress: %d" % int(patch["progress"]))
    if "repeat" in patch:
        fields.append("repeat: %d" % int(patch["repeat"]))
    for name, key in (("startedAt", "started_at"), ("completedAt", "completed_at")):
        if key in patch:
            if patch[key] in ("", None):
                # Cleared in the panel: AniList clears a FuzzyDate on all-null.
                frag = "year: null, month: null, day: null"
            else:
                frag = _fuzzy_date_frag(patch[key])
                if frag is None:
                    return {"error": "invalid date"}
            fields.append("%s: {%s}" % (name, frag))
    if not fields:
        return anilist_entry_state(media_id)
    q = ("mutation($id:Int){SaveMediaListEntry(mediaId:$id,"
         "%s){id}}") % ", ".join(fields)
    # AniListAuthError (dead token → outbox dormancy, TODO 14) and
    # ValueError (mutation rejected → backoff) propagate to the caller:
    # outbox_flush must SEE them — swallowing them into an error dict made
    # the flush delete rejected rows as if sent (found live 2026-10-16).
    prev_row = database.cache_get_ts(_state_key(media_id))
    prev = prev_row[0] if prev_row and isinstance(prev_row[0], dict) and _state_fits(prev_row[0]) else None
    if anilist_mutation(q, {"id": media_id}) is None:
        return {"error": "AniList rejected the update"}
    forget_entry_state(media_id)
    try:
        fresh = anilist_entry_state(media_id)
    except AniListAuthError as e:
        return {"error": e.reason}
    except (AniListTransientError, ValueError):
        # The write already committed on AniList: never let a failed confirming
        # read re-queue/re-send it later (same contract as mal.entry_save).
        base = dict(prev) if isinstance(prev, dict) else {"media_id": media_id}
        ent = dict(base.get("entry") or {})
        for k in ("status", "score", "progress", "repeat", "started_at", "completed_at"):
            if k in patch:
                ent[k] = None if (k.endswith("_at") and patch[k] == "") else patch[k]
        fmt = base.get("score_format") or _score_format()
        fresh = {**base, "media_id": media_id, "score_format": fmt,
                 "score_max": _SCORE_MAX.get(fmt, 10), "entry": ent, "stale": True}
    list_cache_apply(media_id, fresh)
    return fresh


def anilist_entry_remove(media_id):
    """Take a show off the list in use (Decision 136). Files, watch history
    and playlists stay. Never queued: a removal that ran days later could
    take off a show added again since, so without a connection it fails and
    says so. Already off the list counts as done. Auth, connection and
    refusal errors raise, like a save."""
    if service() == "mal":
        mal.entry_remove(media_id)
    else:
        data = anilist_mutation("query($id:Int){Media(id:$id){mediaListEntry{id}}}", {"id": media_id})
        if not data or not data.get("Media"):
            return {"error": "AniList didn't answer"}
        row = (data["Media"].get("mediaListEntry") or {}).get("id")
        if row:
            res = anilist_mutation("mutation($id:Int){DeleteMediaListEntry(id:$id){deleted}}", {"id": row})
            if not ((res or {}).get("DeleteMediaListEntry") or {}).get("deleted"):
                return {"error": "AniList didn't remove it"}
    forget_entry_state(media_id)
    list_cache_drop(media_id)
    return {"ok": True}


def anilist_favourite_set(media_id, want):
    """ToggleFavourite is not idempotent (Decision 18.4): read the current
    flag, toggle only when it differs from the desired boolean, verify.
    The toggle answers with the favourites list itself — that is the
    verify when it is decisive; a fresh read covers the rest. Returns
    fresh state, or an {"error": ...} dict."""
    if service() == "mal":
        # MAL's API has no favourites (Decision 75): the app doesn't offer
        # the heart; a held outbox row with one is answered, not retried.
        return {"error": "MyAnimeList can't change favourites from other apps."}
    forget_entry_state(media_id)  # never decide on a 30 s old flag
    state = anilist_entry_state(media_id)
    if state is None:
        return {"error": "AniList has no such media"}
    if state["is_favourite"] == bool(want):
        return state
    q = ("mutation($id:Int){ToggleFavourite(animeId:$id){"
         "anime(perPage:50){pageInfo{hasNextPage} nodes{id}}}}")
    # Same contract as anilist_entry_save: auth/validation errors raise.
    res = anilist_mutation(q, {"id": media_id})
    if res is None:
        return {"error": "AniList rejected the update"}
    toggled = (res.get("ToggleFavourite") or {}) if isinstance(res, dict) else {}
    now = None  # undecided: the id may sit on a later page
    if "anime" in toggled:
        ids, more = _fav_page(toggled["anime"])
        if media_id in ids or not more:
            now = media_id in ids
    forget_entry_state(media_id)
    fresh = anilist_entry_state(media_id)
    if fresh and now is not None and fresh["is_favourite"] != now:
        fresh = {**fresh, "is_favourite": now}
        database.cache_put(_state_key(media_id), fresh)
    if fresh and fresh["is_favourite"] != bool(want):
        return {"error": "AniList did not confirm the change"}
    list_cache_apply(media_id, fresh)
    return fresh


# One pace for every AniList request, so none of them hits the rate limit
# (each 429 parks a thread for up to a minute). AniList allows ~30 a minute
# while degraded; background passes (`_al_ctx.background`) leave a reserve,
# so a page someone just opened is fetched at once.
ANILIST_PER_MIN = 28
ANILIST_BACKGROUND_PER_MIN = 20
# A request the user waits on (not background work) in the last
# FOREGROUND_QUIET seconds holds background work back (TODO 61: one panel
# read waited 47 s behind the window), and `quick()` caps how long a page
# read may wait for a slot before it answers "busy" instead.
FOREGROUND_QUIET = 8
QUICK_WAIT = 3
_al_gate = threading.Lock()
_al_ctx = threading.local()
# AniList counts requests per address, not per app (TODO 279: the app and
# review copies on one PC, each pacing alone, went over it together and
# Browse kept answering "limiting requests"). So every hub on this computer
# keeps one record, in a small locked file: `t` the requests of the last
# minute, `fg` the last one a user waited on, `pause` until when a 429 said
# to stop, `ext` [n, when] requests AniList counted that no hub here made
# (a phone on the same network). In memory alone when the file can't be used.
GATE_FILE = system.runtime_file("anime-hub-anilist.json")
_mem = {"t": [], "fg": 0.0, "pause": 0.0, "ext": [0, 0.0]}


class _gate:
    """`with _gate() as st:` — the shared record, for this thread alone;
    changes are kept when the block ends."""

    def __enter__(self):
        _al_gate.acquire()
        self.f = None
        if GATE_FILE:
            try:
                self.f = system.locked_file(GATE_FILE).__enter__()
            except OSError:
                self.f = None
        if self.f is None:
            return _mem
        try:
            st = json.loads(self.f.text or "{}")
            num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
            ext = st.get("ext") if isinstance(st.get("ext"), list) and len(st["ext"]) == 2 else [0, 0]
            self.st = {"t": [num(x) for x in st.get("t") or [] if num(x)], "fg": num(st.get("fg")),
                       "pause": num(st.get("pause")), "ext": [int(num(ext[0])), num(ext[1])]}
        except (ValueError, TypeError, AttributeError):  # a damaged record starts over
            self.st = {"t": [], "fg": 0.0, "pause": 0.0, "ext": [0, 0.0]}
        return self.st

    def __exit__(self, kind, *rest):
        try:
            if self.f is not None:
                if kind is None:
                    self.f.text = json.dumps(self.st)
                try:
                    self.f.__exit__(kind, *rest)
                except OSError:
                    pass
        finally:
            _al_gate.release()


class quick:
    """`with anilist.quick():` — AniList reads in this block wait at most
    QUICK_WAIT seconds for a request slot (or a 429's Retry-After), then
    raise AniListTransientError."""
    def __enter__(self):
        self._prev = getattr(_al_ctx, "deadline", None)
        _al_ctx.deadline = time.time() + QUICK_WAIT

    def __exit__(self, *exc):
        _al_ctx.deadline = self._prev


def _anilist_try(limit, now, background=False):
    """Take a request slot in the last minute's window, shared by every hub
    on this computer: 0 when taken, else the seconds until one may free up."""
    with _gate() as st:
        st["t"] = [t for t in st["t"] if now - 60 < t <= now + 60]  # a clock set back doesn't block for good
        if st["pause"] > now + 120:
            st["pause"] = 0.0  # no Retry-After is that long: a clock set back
        if st["pause"] > now:
            return st["pause"] - now
        if st["fg"] > now + 60:
            st["fg"] = 0.0  # a clock set back doesn't block background work
        if background and 0 <= now - st["fg"] < FOREGROUND_QUIET:
            return FOREGROUND_QUIET - (now - st["fg"]) + 0.05
        if not background:
            st["fg"] = now
        n, at = st["ext"]
        ext = n if 0 <= now - at < 60 else 0
        if len(st["t"]) + ext < limit:
            st["t"].append(now)
            return 0
        return max(60 - (now - min(st["t"] + ([at] if ext else []))), 0.05)


def _anilist_slot():
    background = getattr(_al_ctx, "background", False)
    limit = ANILIST_BACKGROUND_PER_MIN if background else ANILIST_PER_MIN
    deadline = getattr(_al_ctx, "deadline", None)
    while True:
        now = time.time()
        wait = _anilist_try(limit, now, background)
        if not wait:
            return
        if deadline and now + wait > deadline:
            raise AniListTransientError("AniList is busy — try again in a moment", status=429, retry_in=wait)
        time.sleep(min(max(wait, 0.05), 2))


def _anilist_saw(headers, now):
    """AniList's own count, after an answer: hold only what eats into our
    remaining headroom (so normal 90/min limits never falsely lock out our
    28/min cap while degraded 30/min limits still hold external traffic)."""
    try:
        lim = int(headers.get("X-RateLimit-Limit"))
        rem = int(headers.get("X-RateLimit-Remaining"))
    except (AttributeError, TypeError, ValueError):
        return
    if lim <= 0 or rem < 0:
        return
    with _gate() as st:
        local = sum(1 for t in st["t"] if now - 60 < t <= now)
        avail = max(0, rem - 2)
        st["ext"] = [max(0, ANILIST_PER_MIN - avail - local), now]


def _anilist_pause(seconds):
    """A 429: every hub here waits until AniList's Retry-After is up."""
    with _gate() as st:
        st["pause"] = max(st["pause"], time.time() + seconds)


def background_work(fn):
    """Run `fn` as background AniList work: it keeps a reserve free for
    what the user is waiting on."""
    def run(*args, **kwargs):
        prev = getattr(_al_ctx, "background", False)
        _al_ctx.background = True
        try:
            return fn(*args, **kwargs)
        finally:
            _al_ctx.background = prev
    return run


# When AniList last answered a request: the outbox loop pushes held writes
# right away once AniList is back after an outage (TODO 14).
last_ok = 0.0


def anilist_request(payload, token=None):
    global last_ok
    for attempt in range(4):
        _anilist_slot()
        try:
            headers = {"Content-Type": "application/json", "Accept": "application/json",
                       "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) anime-hub/1.0"}
            if token:
                # The token rides only in this header — never in a URL, a
                # log line or an error payload (Decision 20 redaction rule).
                headers["Authorization"] = "Bearer " + token
            req = Request(ANILIST_URL, data=json.dumps(payload).encode(), headers=headers)
            with urlopen(req, timeout=20) as r:
                out = json.loads(r.read())
                _anilist_saw(getattr(r, "headers", None), time.time())
            last_ok = time.time()
            return out
        except Exception as e:
            if _own(e, "code") == 429:
                # Honour AniList's Retry-After (usually well under a minute)
                # instead of always parking the handler thread for 62 s; the
                # pause holds every request here, not just this one.
                try:
                    wait = min(max(int(e.headers.get("Retry-After")), 1), 62)
                except (AttributeError, TypeError, ValueError):
                    wait = 62
                _anilist_pause(wait)
                if attempt >= 3:
                    raise
                deadline = getattr(_al_ctx, "deadline", None)
                if deadline and time.time() + wait > deadline:
                    raise AniListTransientError("AniList is busy — try again in a moment", status=429, retry_in=wait)
                continue  # _anilist_slot waits the pause out
            raise


def strip_html(text):
    t = re.sub(r"<[^>]+>", "", text or "")
    for a, b in (("&quot;", '"'), ("&#039;", "'"), ("&amp;", "&"), ("&mdash;", "—"), ("&ndash;", "–"), ("&hellip;", "…")):
        t = t.replace(a, b)
    return tidy_quotes(t).strip()


def tidy_quotes(text):
    """Episode listings type an apostrophe as a backtick ("That`s"): between
    letters it becomes the apostrophe it stands for."""
    return re.sub(r"(?<=\w)`(?=\w)", "\u2019", text or "")


def load_anilist_username():
    """Which AniList account to READ: the connected token's account — the
    token IS the account (Decision 20; store_token persists user_name from
    the verified Viewer). A config username can no longer override it
    (found live 2026-10-17: the README's example value pinned a stranger's
    public lists over Elias's connected account on the laptop). Returns
    None in no-AniList mode."""
    return (load_token() or {}).get("user_name")


def anilist_connected():
    """Whether the app is in account mode (Decision 6's switch, TODO 17):
    a usable login of the service in use defines the connection. Nothing
    else — not the config username, not the cache — may hold the library
    in account mode once the user disconnects."""
    if service() == "mal":
        return mal.connected()
    tok = load_token()
    return bool(tok) and (tok.get("expires_at") is None
                          or tok["expires_at"] >= time.time())


# --- the account: AniList or MyAnimeList (Decision 75) ---
# Both may stay logged in; one is in use: its lists are the library's
# sections and tracking goes to it. The other is paused.

ACCOUNT_KEY = "account_service"
SERVICES = ("anilist", "mal")


_use = threading.local()


class using:
    """`with anilist.using("mal"):` — the account functions in this thread
    (entry read and save, favourite, the outbox's account key, the list
    cache a save folds into) talk to `which` instead of the service in use:
    the entry editor's own pick (Decision 83). A service without a login,
    or None, leaves the one in use."""
    def __init__(self, which):
        self.which = which

    def __enter__(self):
        self.prev = getattr(_use, "which", None)
        logged = self.which == "mal" and mal.load_token() or self.which == "anilist" and load_token()
        _use.which = self.which if logged else None
        return self

    def __exit__(self, *exc):
        _use.which = self.prev


def picked():
    """Inside `using`, a service other than the one in use (paused)."""
    which = getattr(_use, "which", None)
    return bool(which) and which != _in_use()


def service():
    """"anilist", "mal" or None: the service in use — or, inside `using`,
    the one picked. With both logged in, the pick in Settings → Account
    (default AniList); with one, that one."""
    return getattr(_use, "which", None) or _in_use()


def _in_use():
    al, m = bool(load_token()), bool(mal.load_token())
    if al and m:
        from . import settings  # settings imports modules that import this one
        return "mal" if settings.get_setting(ACCOUNT_KEY) == "mal" else "anilist"
    return "mal" if m else "anilist" if al else None


def service_name(which=None):
    return "MyAnimeList" if (which or service()) == "mal" else "AniList"


def account_present():
    """The service in use has a login, usable or not (an expired one still
    raises the re-auth prompt on its live read)."""
    return service() is not None


def account_id(which=None):
    """Who queued changes belong to (Decision 24): the AniList user id, or
    "mal:<id>" for a MyAnimeList login."""
    if (which or service()) == "mal":
        return mal.account_id()
    return (load_token() or {}).get("user_id")


def account_name():
    """The name on the service in use; None with no login."""
    if service() == "mal":
        return mal.account_name()
    return load_anilist_username()


def _activated(which):
    """`which` just became the service in use: its lists replace the
    other's, panel reads are read again, and — like a connect (Decision
    14) — the reconcile dialog compares this PC with the new lists."""
    from . import settings
    settings.set_setting(ACCOUNT_KEY, which)
    forget_entry_states()
    sync.reconcile_mark_pending(account_id(which))


def use_service(which):
    """Settings → Account's switch: lists and tracking from `which`. The
    other login stays; its queued changes wait for it (Decision 24)."""
    if which not in SERVICES:
        return {"error": "unknown service"}
    if not (mal.load_token() if which == "mal" else load_token()):
        return {"error": "Connect %s first." % service_name(which)}
    if service() != which:
        _activated(which)
        threading.Thread(target=refresh_user_data, kwargs={"force": True}, daemon=True).start()
    return {"ok": True, **auth_status()}


# --- AniList OAuth + the single write chokepoint (TODO 19, Decisions 17.1+20) ---
#
# Implicit grant: the hub UI opens AniList's authorize page; AniList redirects
# to /auth/callback#access_token=… on this server. The fragment never reaches
# a server — the callback page's own JS reads it, strips it from the address
# bar, and POSTs it to the hub once. Manual token paste is the fallback and
# the ~1-year-expiry recovery path. No client secret is bundled (Decision 20:
# authorization-code flow never built).

VIEWER_QUERY = "query{Viewer{id name}}"


class AniListAuthError(Exception):
    """The saved AniList token is missing, expired or rejected — the caller
    (and through it the UI) must prompt for re-auth, not retry blindly."""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class AniListTransientError(Exception):
    """Network/server-side failure — not the caller's fault, worth retrying.
    The outbox queues writes that fail with this (TODO 14)."""
    def __init__(self, reason, status=None, service="AniList", retry_in=None):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.service = service
        self.retry_in = retry_in  # seconds until AniList takes requests again, when known


def _own(e, name):
    """An attribute set on the error itself, else None. Not getattr: on
    Python 3.9 a body-less HTTPError raises KeyError from getattr, default
    or not."""
    return (getattr(e, "__dict__", None) or {}).get(name)


def _service_of(e):
    return _own(e, "service") or "AniList"


def friendly_error(e):
    """An AniList failure in the app's words, for the UI (the counterpart
    of streaming.friendly_stream_error): never "HTTP Error 403: Forbidden".
    An unexpected failure is logged with its details."""
    if isinstance(e, AniListAuthError):
        return e.reason
    code = e.status if isinstance(e, AniListTransientError) else _own(e, "code")
    name = _service_of(e)
    if code == 429:
        return "%s is limiting requests — try again in a minute." % name
    if code == 404:
        return "%s has no entry with this id." % name
    if code == 403 or (isinstance(code, int) and code >= 500) \
            or isinstance(e, (URLError, TimeoutError, socket.timeout, ConnectionError, AniListTransientError)):
        return "%s is unreachable right now — try again later." % name
    util.log("AniList: %s" % e)
    return "Something went wrong talking to AniList."


RETRY_DEFAULT = 30  # the page's next try when AniList names no wait


def error_hint(e):
    """What the page does about a failed read (additive to {"error": ...}):
    `why` is busy / offline / missing / error, `service` who failed
    (AniList or MyAnimeList, Decision 75), and `retry_in` the seconds
    until the page asks again on its own: AniList's Retry-After or the
    hub's own rate gate when it says, else RETRY_DEFAULT. A missing entry
    or an unknown failure doesn't retry by itself."""
    return dict(_hint(e), service=_service_of(e))


def _hint(e):
    code = e.status if isinstance(e, AniListTransientError) else _own(e, "code")
    if code == 429:
        wait = _own(e, "retry_in")
        if wait is None:
            try:
                wait = int(e.headers.get("Retry-After"))
            except (AttributeError, TypeError, ValueError):
                wait = None
        return {"why": "busy", "retry_in": max(1, math.ceil(wait)) if wait is not None else RETRY_DEFAULT}
    if code == 404:
        return {"why": "missing"}
    if code == 403 or (isinstance(code, int) and code >= 500) \
            or isinstance(e, (URLError, TimeoutError, socket.timeout, ConnectionError, AniListTransientError)):
        return {"why": "offline", "retry_in": RETRY_DEFAULT}
    return {"why": "error"}


def load_token():
    """The stored OAuth token dict, or None. A corrupt file counts as
    absent — auth state must degrade to 'not connected', never traceback."""
    try:
        tok = json.loads(system.read_bytes(config.ANILIST_TOKEN_FILE))
        if isinstance(tok, dict) and isinstance(tok.get("access_token"), str) and tok["access_token"]:
            return tok
    except FileNotFoundError:
        pass  # never connected
    except Exception as e:
        util.log_once("the AniList login can't be read, so AniList counts as not connected: %s" % type(e).__name__)
    return None


def store_token(access_token, expires_in=None, user=None):
    """Persist the token with owner-only permissions, atomically, outside
    the repo. expires_at (epoch seconds) is kept when the grant reported
    one — AniList tokens live ~1 year and expiry is routine (Decision 20)."""
    rec = {"access_token": access_token,
           "expires_at": (time.time() + expires_in) if expires_in else None,
           "user_id": (user or {}).get("id"), "user_name": (user or {}).get("name")}
    tmp = config.ANILIST_TOKEN_FILE.with_suffix(".tmp")
    # Created 0600 — never briefly world-readable under the default umask.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(rec))
    os.chmod(tmp, 0o600)  # an existing .tmp keeps its old mode through O_CREAT
    system.replace(tmp, config.ANILIST_TOKEN_FILE)
    os.chmod(config.ANILIST_TOKEN_FILE, 0o600)
    return rec


# The account of the login the service refused last, and when (Decision
# 24): the write that failed because of it is queued for that account.
_cleared = {"id": None, "at": 0.0, "data": None}
CLEARED_KEEP = 300


def note_cleared(account):
    if account is not None:
        _cleared.update(id=account, at=time.time(), data=str(config.DATA))


def cleared_account_id():
    """The account whose login was refused in the last few minutes, or None."""
    fresh = time.time() - _cleared["at"] < CLEARED_KEEP and _cleared["data"] == str(config.DATA)
    return _cleared["id"] if fresh else None


def clear_token():
    config.ANILIST_TOKEN_FILE.unlink(missing_ok=True)


def _drop_rejected_token():
    note_cleared((load_token() or {}).get("user_id"))
    clear_token()


def auth_disconnect(which=None):
    """Symmetric disconnect (Decision 6, TODO 17): unlinking converts back
    to the local variant in place — the token goes, and with it the account
    (reads follow the token's account, so nothing can hold account mode),
    the pending reconcile marker goes. Curation and watch facts are
    untouched: no data is lost in either direction, the account's state is
    an overlay on top of local state. `which` (Decision 75) picks the
    service, default the one in use; the other login, if kept, takes over."""
    before = service()
    which = which or before
    if which != "anilist":  # None: nothing in use — clear whatever is left
        mal.clear_token()
    if which != "mal":
        clear_token()
    forget_entry_states()
    sync.reconcile_clear()
    after = service()
    if after and after != before:
        _activated(after)
        threading.Thread(target=refresh_user_data, kwargs={"force": True}, daemon=True).start()
    return {"ok": True}


def _anilist_status():
    tok = load_token()
    if not tok:
        return {"connected": False}
    expired = tok.get("expires_at") is not None and tok["expires_at"] < time.time()
    return {"connected": not expired, "user": tok.get("user_name"), "user_id": tok.get("user_id"),
            "expires_at": tok.get("expires_at"), "expired": expired}


_discarded_lock = threading.Lock()
_discarded_pending = 0


def note_discarded(n):
    """Remember queued-outbox changes discarded when switching accounts so the
    UI shows one toast after connect (Decisions 24/75, X4-1) even across OAuth."""
    global _discarded_pending
    if n and n > 0:
        with _discarded_lock:
            _discarded_pending += int(n)


def pop_discarded():
    global _discarded_pending
    with _discarded_lock:
        n = _discarded_pending
        _discarded_pending = 0
        return n


def auth_status(consume_discarded=False):
    """Connection state for the UI. The token itself never appears here —
    only who is connected and until when (Decision 20 redaction rule).
    The top level is the service in use; additive (Decision 75): `service`,
    `accounts` (both services' logins) and `mal` (its app id, redirect)."""
    m, al, which = mal.status(), _anilist_status(), service()
    accounts = {"anilist": al, "mal": {k: m[k] for k in ("connected", "user", "user_id")} if mal.load_token()
                else {"connected": False}}
    base = {"service": which, "accounts": accounts, "mal": m,
            "client_id_configured": bool(config.ANILIST_CLIENT_ID),
            "redirect_uri": f"http://localhost:{config.PORT}/auth/callback"}
    if which == "mal":
        out = {**base, "connected": m["connected"], "user": m["user"], "user_id": m["user_id"],
               "expires_at": None, "expired": not m["connected"]}
    elif which == "anilist":
        out = {**base, **al}
    else:
        out = {**base, "connected": False}
    if consume_discarded and out.get("connected"):
        disc = pop_discarded()
        if disc:
            out["discarded"] = disc
    return out


_AUTH_PENDING_TS = 0.0


def auth_start():
    """Build the authorize URL for the configured client and mark a flow as
    pending — /auth/callback only accepts tokens while a started flow is
    fresh (login correlation, READINESS A5). Returns the URL for the UI to
    open in the user's browser (their AniList session lives there)."""
    global _AUTH_PENDING_TS
    if not config.ANILIST_CLIENT_ID:
        return {"error": "No AniList client id configured — add \"anilist_client_id\": <id> to the config file."}
    _AUTH_PENDING_TS = time.time()
    # No redirect_uri parameter: AniList's implicit grant (unlike its
    # authorization-code grant) takes the redirect from the client's
    # registered settings, and passing it anyway makes the authorize
    # endpoint answer unsupported_grant_type (found live 2026-10-15).
    return {"url": (f"https://anilist.co/api/v2/oauth/authorize"
                    f"?client_id={config.ANILIST_CLIENT_ID}&response_type=token")}


def auth_finish(access_token, expires_in=None, require_pending=False):
    """Validate a presented token against AniList's Viewer and store it.
    This is the ONLY code path that persists a token — both the OAuth
    callback and the manual paste land here, so validation can't be skipped.
    The presented token never enters an error message or a log line."""
    global _AUTH_PENDING_TS
    if require_pending:
        # A callback POST is only meaningful minutes after a deliberate
        # start; anything else is a stale page or a drive-by POST.
        if not _AUTH_PENDING_TS or time.time() - _AUTH_PENDING_TS > 900:
            return {"error": "No AniList connection attempt in progress — start it from the app."}
        _AUTH_PENDING_TS = 0.0
    try:
        data = anilist_request({"query": VIEWER_QUERY}, token=access_token)
    except HTTPError as e:
        # AniList answers a bad token with HTTP 400 + GraphQL errors — that's
        # a rejection, not an outage, and the two must not sound alike.
        try:
            msg = _graphql_error_msg(json.loads(e.read() or b"{}")) or ""
        except Exception:
            msg = ""
        if re.search(r"invalid|unauthenticated|bad auth", msg, re.I):
            return {"error": "AniList rejected that token — create a fresh one."}
        return {"error": f"AniList refused to validate that token (HTTP {e.code})."}
    except Exception:
        return {"error": "Could not reach AniList to verify that token."}
    viewer = ((data or {}).get("data") or {}).get("Viewer")
    if not viewer or not viewer.get("name"):
        # AniList rejected it. Say so without echoing the token back.
        return {"error": "AniList rejected that token — create a fresh one."}
    store_token(access_token, expires_in, viewer)
    # Connecting AniList puts it in use (Decision 75); a MyAnimeList login
    # stays, paused.
    from . import settings
    settings.set_setting(ACCOUNT_KEY, "anilist")
    forget_entry_states()
    with _list_cache_lock:
        cached = _cache_raw("anilist")
        if cached and (cached.get("service") == "mal" or (cached.get("user") or {}).get("name") != viewer["name"]):
            # A different account: the cached lists are someone else's.
            cache_path("anilist").unlink(missing_ok=True)
            _stamps.pop("anilist", None)
    # Reads follow this token's account (load_anilist_username reads
    # user_name from the token file) — no separate binding to maintain.
    # Decision 24: reconnect with the SAME account flushes the held queue
    # (the 60 s loop picks it up now that a valid token exists); a
    # DIFFERENT account's intents are discarded — never sent across.
    discarded = sync.outbox_discard_other_accounts(viewer.get("id"))
    note_discarded(discarded)
    # Decision 14: a (re)connect is a reconciliation event — the dialog
    # compares local watch state/curation against the account until the
    # user applies or dismisses.
    sync.reconcile_mark_pending(viewer.get("id"))
    return {"ok": True, "user": viewer["name"],
            **({"discarded": discarded} if discarded else {})}


def _graphql_error_msg(data):
    """AniList's GraphQL error messages from a response body, or None when
    the body carries no errors. Never contains the request's token."""
    errors = (data or {}).get("errors")
    if not errors:
        return None
    msgs = [str(e.get("message") or "unknown error") for e in errors if isinstance(e, dict)]
    return "; ".join(msgs) or "unknown error"


def anilist_mutation(query, variables=None):
    """THE single write chokepoint (Decision 17.1): every AniList mutation
    in the app goes through this one function, so v0.2's offline queue
    (Decision 18.4 / TODO 14) becomes a wrapper around it instead of a
    rewrite, and rate limits, retries and auth handling exist exactly once.
    Reads that need authentication may also use it; public reads stay on
    anilist_request. Raises AniListAuthError when there is no usable token —
    callers surface that as a re-auth prompt, never as a silent skip."""
    tok = load_token()
    if not tok:
        raise AniListAuthError("not connected")
    if tok.get("expires_at") is not None and tok["expires_at"] < time.time():
        raise AniListAuthError("token expired — reconnect AniList")
    try:
        data = anilist_request({"query": query, "variables": variables or {}},
                               token=tok["access_token"])
    except HTTPError as e:
        # AniList answers validation failures with HTTP 400 + a GraphQL
        # errors body (found live: a bad mutation argument). Surface the
        # real message; token-death is still signalled the same way; server
        #-side trouble (5xx) is transient — the outbox's domain, not the
        # user's.
        try:
            body = json.loads(e.read() or b"{}")
        except Exception:
            body = {}
        msg = _graphql_error_msg(body) or f"HTTP {e.code}"
        if re.search(r"invalid token|unauthenticated|bad auth", msg, re.I):
            _drop_rejected_token()
            raise AniListAuthError("AniList rejected the saved token — reconnect")
        if e.code >= 500:
            raise AniListTransientError(f"AniList server error (HTTP {e.code})",
                                        status=e.code)
        if e.code in (403, 429):
            # An outage, not a bad request (found live 2026-10-21: "The
            # AniList API has been temporarily disabled" as HTTP 403): queue
            # and retry the write instead of dropping it as a validation error.
            raise AniListTransientError(f"AniList unavailable (HTTP {e.code}): {msg}", status=e.code)
        raise ValueError(f"AniList mutation failed: {msg}")
    except (URLError, OSError, TimeoutError) as e:
        # Connection-level failure: the definition of "offline" (Decision 3).
        raise AniListTransientError(f"Could not reach AniList: {e}")
    except (json.JSONDecodeError, http.client.HTTPException) as e:
        # A cut-off or non-JSON answer (a proxy's error page) is an outage
        # too: as a ValueError the outbox would drop the row (Decision 34).
        raise AniListTransientError(f"AniList answered unreadably: {e}")
    msg = _graphql_error_msg(data)
    if msg:
        # AniList signals dead tokens as a GraphQL error, not an HTTP one.
        if re.search(r"invalid token|unauthenticated|bad auth", msg, re.I):
            _drop_rejected_token()
            raise AniListAuthError("AniList rejected the saved token — reconnect")
        raise ValueError(f"AniList mutation failed: {msg}")
    return (data or {}).get("data")


def refresh_user_data(force=False, max_age=600):
    """anilist_user_data for background threads: a failure is one log line
    and the cached lists stay in use, not a thread traceback."""
    try:
        anilist_user_data(force=force, max_age=max_age)
    except Exception as e:
        util.log("AniList lists not refreshed: %s" % e)


def _list_cache_write(out, which, expected_account=None, started_at=None):
    # Atomic: request threads read this file concurrently, and a torn read
    # would briefly flip the spine into local mode.
    path = cache_path(which)
    ts = time.time()
    with _list_cache_lock:  # list_cache_apply must not write an older copy over this one
        cur = account_id(which)
        if expected_account is not None and cur is not None and str(cur) != str(expected_account):
            return out  # account switched while this fetch was in flight
        if out.get("public_only"):
            # Refused token fell back to public read (missing private entries, S2-sync-3):
            # never clobber a good authenticated cache for the same account.
            existing = _cache_raw(which)
            if (existing and not existing.get("public_only")
                    and (cur is None or str(existing.get("_account_id")) == str(cur))):
                return out
        if started_at is not None:
            # Re-apply any confirmed saves folded in while this full list read
            # was in flight, so the older snapshot never overwrites them.
            bucket = _recent_patches.get((which, str(cur))) or {}
            for mid, (pat_ts, st) in list(bucket.items()):
                if ts - pat_ts > _RECENT_PATCH_TTL:
                    bucket.pop(mid, None)
                elif pat_ts >= started_at:
                    _apply_state_to_lists(out, mid, st)
        payload = {**out, "_ts": ts}
        if cur is not None:
            payload["_account_id"] = cur
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        system.replace(tmp, path)
    _stamps[which] = ts
    return out


def _list_cache_fresh(which, since=None, max_age=600):
    """The cached lists while under `max_age` seconds old (default 10 min), or
    — with `since` — only when written at or after it."""
    cached = _cache_raw(which)
    if not cached or (cached.get("service") == "mal") != (which == "mal"):
        return None
    acc = account_id(which)
    if acc is not None and cached.get("_account_id") is not None and str(cached["_account_id"]) != str(acc):
        return None
    entries = cached.get("entries") or []
    if since is None and entries and all("popularity" not in e for e in entries):
        return None
    ts = cached.get("_ts", 0)
    if (ts >= since) if since is not None else (time.time() - ts < max_age):
        return {k: v for k, v in cached.items() if k not in ("_ts", "_account_id")}
    return None


# One read of a service's lists at a time: a switch, the reconcile dialog
# and the refresh loop asking together share it. While it runs,
# `lists_loading[service]` says how far it got (/api/now, Decision 75).
_fetching = {"anilist": threading.Lock(), "mal": threading.Lock()}
lists_loading = {}
_stamps = {}


def lists_status():
    """/api/now's `lists` (additive): the service in use, when its lists were
    last read (the page reloads when that changes) and, while a read runs,
    how far it got."""
    which = service()
    if not which:
        return None
    if which not in _stamps:
        _stamps[which] = (_cache_raw(which) or {}).get("_ts")
    out = {"service": which, "stamp": _stamps[which]}
    if which in lists_loading:
        out["loading"] = dict(lists_loading[which])
    return out


def bump_lists_stamp(which=None):
    """Advance the active service's lists stamp after a background sync patches
    the list cache, so open tabs refresh their spine without waiting for the
    next full list refetch."""
    which = which or service()
    if not which:
        return
    now = time.time()
    prev = _stamps.get(which) or 0
    _stamps[which] = now if now > prev else prev + 0.001


def _progress(which):
    def report(step, done=None, total=None):
        lists_loading[which] = {"step": step, "done": done, "total": total}
    return report


def anilist_user_data(force=False, max_age=600, catch_up=True):
    """The lists of the service in use (the spine's source), cached `max_age` s
    (default 10 min). With MyAnimeList in use (Decision 75) they come from MAL,
    in the same shape, keyed by AniList id."""
    which = service()
    if which is None:
        # No-AniList mode (Decision 6): a readable payload shape, not a 502 —
        # the UI renders "not connected" rather than "unavailable".
        return {"user": None, "entries": []}
    if not force:
        cached = _list_cache_fresh(which, max_age=max_age)
        if cached:
            return cached
    asked = time.time()
    wrote = None
    with _fetching[which]:
        cached = _list_cache_fresh(which, since=asked)  # read meanwhile by another caller
        if cached:
            return cached
        report = _progress(which)
        report("list")
        expected = account_id(which)
        fetch_started = time.time()
        try:
            out = mal.user_data(report) if which == "mal" else _anilist_lists()
            wrote = _list_cache_write(out, which, expected_account=expected, started_at=fetch_started)
        finally:
            lists_loading.pop(which, None)
    # A "Lists from" switch or another login while this read ran: these lists
    # aren't the ones catch-up keys its marks under now (D1-delta-5).
    switched = service() != which or (expected is not None and str(account_id(which)) != str(expected))
    if catch_up and not switched and not (isinstance(wrote, dict) and wrote.get("public_only")):
        try:
            sync.auto_catch_up(wrote)
        except Exception as e:
            util.log("auto catch-up failed: %s" % e)
    return wrote


def _lists_request():
    """The list read: by id with the token when the login has them, else by
    name without (old token files). A token AniList refuses here falls back to
    an anonymous read marked `_public_only` so private entries aren't silently
    treated as unlisted (S2-sync-3)."""
    tok = load_token() or {}
    uid = tok.get("user_id")
    payload = ({"query": ANILIST_USER_QUERY_ID, "variables": {"id": uid}} if isinstance(uid, int)
               else {"query": ANILIST_USER_QUERY, "variables": {"name": load_anilist_username()}})
    token = tok.get("access_token")
    if token and tok.get("expires_at") is not None and tok["expires_at"] < time.time():
        token = None
    refused = False
    if token:
        try:
            return anilist_request(payload, token=token)
        except HTTPError as e:
            if e.code not in (400, 401):
                raise
            refused = True
    res = anilist_request(payload)
    if refused and isinstance(res, dict):
        res = {**res, "_public_only": True}
    return res


def _anilist_lists():
    data = _lists_request()
    public_only = bool(isinstance(data, dict) and data.get("_public_only"))
    u = data["data"]["User"]
    entries = {}
    for lst in (data["data"].get("MediaListCollection") or {}).get("lists", []):
        for e in lst.get("entries", []):
            mid = e["media"]["id"]
            cur = entries.get(mid)
            if cur is None or (cur["status"] == "PLANNING" and e["status"] != "PLANNING"):
                t = e["media"].get("title") or {}
                entries[mid] = {
                    "id": mid,
                    "title": t.get("english") or t.get("romaji"),
                    "status": e["status"],
                    "progress": e.get("progress") or 0,
                    "score": e.get("score") or 0,
                    "score100": e.get("score100"),
                    # Additive: AniList's community score, 0-100, and member count.
                    "average": e["media"].get("averageScore"),
                    "popularity": e["media"].get("popularity"),
                    "episodes": e["media"].get("episodes"),
                    "format": e["media"].get("format"),
                    "duration": e["media"].get("duration"),
                    "year": (e["media"].get("startDate") or {}).get("year"),
                    "genres": e["media"].get("genres") or [],
                    # `at` (airingAt, unix seconds) is additive: the home
                    # countdown stays right however old the cache is.
                    "next_episode": ({"number": e["media"]["nextAiringEpisode"]["episode"],
                                      "in_seconds": e["media"]["nextAiringEpisode"]["timeUntilAiring"],
                                      "at": e["media"]["nextAiringEpisode"].get("airingAt")}
                                     if e["media"].get("nextAiringEpisode") else None),
                    "airing": e["media"].get("status"),
                    "season": e["media"].get("season"),
                    "poster": (e["media"].get("coverImage") or {}).get("extraLarge"),
                    "banner": e["media"].get("bannerImage"),
                    # Additive (TODO 60): AniList's own colour for the show — the
                    # accent follows it (canvas sampling is blocked in some browsers).
                    "color": (e["media"].get("coverImage") or {}).get("color"),
                    "updated": e.get("updatedAt"),
                    # Additive (TODO 61): the panel draws from these at once,
                    # before the live entry read answers.
                    "repeat": e.get("repeat") or 0,
                    "started_at": _fuzzy_date_str(e.get("startedAt")),
                    "completed_at": _fuzzy_date_str(e.get("completedAt")),
                }
    out = {
        "user": {
            "name": u["name"],
            "episodes_watched": u["statistics"]["anime"]["episodesWatched"],
            "minutes_watched": u["statistics"]["anime"]["minutesWatched"],
            "mean_score": u["statistics"]["anime"]["meanScore"],
            "count": u["statistics"]["anime"]["count"],
        },
        "score_format": ((u.get("mediaListOptions") or {}).get("scoreFormat")
                         or "POINT_10"),
        "entries": list(entries.values()),
        "favourites": [n["id"] for n in (((u.get("favourites") or {}).get("anime") or {}).get("nodes") or [])],
    }
    if public_only:
        out["public_only"] = True
    return out
