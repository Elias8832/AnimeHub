"""Online episodes: matching releases to ani-cli and streaming them."""

import json
import os
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import unicodedata
from urllib.error import HTTPError

from . import anicli, anilist, database, gpu, library, mapping, metadata, player, prepare, settings, system, upscale, util
from .config import config, KEEP_READY_LUA, SKIP_CREDITS_LUA, STREAM_GUARD_LUA


STREAM_COLS = "media_id, query, title, idx, mode, episodes, episodes_ts, meta, updated_at, matched_by"
# A release ani-cli has no confident match for is not searched again on
# every visit; a manual pick (or this long) lifts it.
STREAM_MISS_TTL = 24 * 3600
STREAM_UNAVAILABLE = "This show isn't available to watch online."
SOURCE_PREFS = ("local", "online")


def source_pref_get(media_id):
    with database.db() as c:
        row = c.execute("SELECT source FROM source_prefs WHERE media_id=?", (media_id,)).fetchone()
    return row[0] if row and row[0] in SOURCE_PREFS else "local"


def source_prefs_all():
    """{media_id: {"source": "local"|"online", "at": utc_stamp}} for entries
    whose playback source was explicitly chosen (TODO 324)."""
    with database.db() as c:
        rows = c.execute("SELECT media_id, source, updated_at FROM source_prefs").fetchall()
    return {r[0]: {"source": r[1], "at": r[2]} for r in rows if r[1] in SOURCE_PREFS}


def source_pref_map():
    """{media_id: "local"|"online"} shorthand for franchise_page."""
    return {mid: info["source"] for mid, info in source_prefs_all().items()}


def source_pref_set(media_id, source):
    if source not in SOURCE_PREFS:
        raise ValueError("source must be 'local' or 'online'")
    now = util.utc_stamp()
    with database.db() as c:
        c.execute("""INSERT INTO source_prefs(media_id, source, updated_at) VALUES(?,?,?)
                     ON CONFLICT(media_id) DO UPDATE SET source=excluded.source, updated_at=excluded.updated_at""",
                  (media_id, source, now))
    return {"ok": True, "media_id": media_id, "source": source}


def entry_local_modes(media_id, scan=None):
    """Set of audio modes ("sub", "dub") present among disk files for media_id."""
    if scan is None:
        scan = library.scan_library()
        library.merge_db(scan)
    eps, _ = entry_files(scan, media_id)
    if not eps:
        return set()
    return {player.file_mode(f) for ep in eps.values() for f in (ep.get("files") or [{"label": ""}])}


def _apply_mode_source(media_id, mode):
    """After switching Sub/Dub on a downloaded show, align Disk vs Online
    according to Settings (TODO 324): switch to Online when local files don't
    match the picked language, and back to Disk when they do."""
    local_modes = entry_local_modes(media_id)
    if not local_modes:
        return {}
    cur = source_pref_get(media_id)
    if settings.stream_mode_switch() != "online":
        return {"source": cur, "source_changed": False}
    target = "online" if mode not in local_modes else ("local" if cur == "online" else cur)
    if target != cur:
        source_pref_set(media_id, target)
        return {"source": target, "source_changed": True}
    return {"source": cur, "source_changed": False}


def _stream_link(row):
    return {"media_id": row[0], "query": row[1], "title": row[2], "idx": row[3] or 1,
            "mode": row[4] if row[4] in anicli.STREAM_MODES else "sub",
            "episodes": json.loads(row[5]) if row[5] else [], "episodes_ts": row[6] or 0,
            "meta": json.loads(row[7]) if row[7] else {}, "updated_at": row[8],
            "matched_by": row[9] or "auto"}


def stream_link_get(media_id):
    with database.db() as c:
        row = c.execute(f"SELECT {STREAM_COLS} FROM stream_links WHERE media_id=?", (media_id,)).fetchone()
    return _stream_link(row) if row else None


def stream_links_all():
    with database.db() as c:
        return [_stream_link(r) for r in c.execute(f"SELECT {STREAM_COLS} FROM stream_links")]


def stream_missed_ids():
    with database.db() as c:
        return {r[0] for r in c.execute("SELECT media_id FROM stream_misses WHERE ts > ?",
                                        (time.time() - STREAM_MISS_TTL,))}


def _stream_miss(media_id, missed):
    with database.db() as c:
        if missed:
            c.execute("INSERT INTO stream_misses(media_id, ts) VALUES(?,?) ON CONFLICT(media_id)"
                      " DO UPDATE SET ts=excluded.ts", (media_id, time.time()))
        else:
            c.execute("DELETE FROM stream_misses WHERE media_id=?", (media_id,))


RELEASE_QUERY = """query($id:Int){Media(id:$id,type:ANIME){id title{romaji english native} synonyms
format status episodes averageScore popularity seasonYear startDate{year} endDate{year month day} nextAiringEpisode{episode airingAt}
coverImage{extraLarge color} bannerImage description streamingEpisodes{title thumbnail}}}"""


def release_meta(media_id, max_age=3 * 3600):
    """One AniList release with what matching needs (all titles, synonyms,
    aired count). Cached briefly: airing counts move weekly."""
    key = f"release:v1:{media_id}"
    cached = database.cache_get(key, max_age)
    if cached is not None:
        return cached.get("media")
    try:
        data = anilist.anilist_request({"query": RELEASE_QUERY, "variables": {"id": media_id}})
    except HTTPError as e:
        if e.code == 404:
            database.cache_put(key, {"media": None})
            return None
        raise
    media = (data.get("data") or {}).get("Media")
    database.cache_put(key, {"media": media})
    return media


def next_aired(nxt, at):
    """The episodes out before AniList's "next" one, plus that one once its
    stated airing time has passed: a stored copy of an airing entry is up
    to a day old, and the episode it calls next may be out by now."""
    return nxt if at and at <= time.time() else nxt - 1


def release_aired(m):
    """How many episodes of a release are out, as far as AniList knows."""
    nxt = m.get("nextAiringEpisode") or {}
    status = m.get("status")
    if status == "RELEASING" and nxt.get("episode"):
        return next_aired(nxt["episode"], nxt.get("airingAt"))
    if status == "NOT_YET_RELEASED":
        return 0
    if status in ("RELEASING", "HIATUS"):
        # No schedule from AniList: never claim the whole planned total is out.
        seps = m.get("streamingEpisodes") or []
        return len(seps) if seps else 0
    return m.get("episodes") or 0


def _release_display(m, fallback_title, art):
    """Display metadata for a release: artwork cached locally once it is a
    linked show (art=True), AniList's own URLs for a page just browsed."""
    t = m.get("title") or {}
    cover = (m.get("coverImage") or {}).get("extraLarge")
    if art:
        name = f"stream-{m['id']}"
        poster = f"/img/{name}.jpg" if metadata.save_art(cover, config.POSTERS / f"{name}.jpg") else cover
        # Links are stored again often: save_art fetches only when AniList's
        # link changed, so an upscaled banner (Settings → Sharper banners)
        # is not undone and redone each time (TODO 179).
        bpath = config.POSTERS / f"{name}.banner.jpg"
        banner = (f"/img/{name}.banner.jpg" if metadata.save_art(m.get("bannerImage"), bpath)
                  else m.get("bannerImage"))
        eps_art = metadata.media_episode_art(m)
    else:
        poster, banner = cover, m.get("bannerImage")
        seps = m.get("streamingEpisodes") or []
        eps_art = (metadata.parse_seps(seps) if not (m.get("episodes") and len(seps) > m["episodes"])
                   else {"thumbs": None, "titles": None})
    return {"title": t.get("english") or t.get("romaji") or fallback_title,
            "year": (m.get("startDate") or {}).get("year") or m.get("seasonYear"),
            "score": m.get("averageScore"), "popularity": m.get("popularity"),
            "overview": anilist.strip_html(m.get("description")),
            "format": m.get("format"), "episodes": m.get("episodes"),
            "poster": poster, "banner": banner,
            "thumbs": eps_art.get("thumbs"), "titles": eps_art.get("titles")}


def stream_meta(media_id, fallback_title):
    """Display metadata for a linked release. AniList being unreachable
    must not block a link."""
    try:
        m = release_meta(media_id)
    except Exception as e:
        util.log("release meta for %s failed: %s" % (media_id, e))
        m = None
    return _release_display(m, fallback_title, art=True) if m else {"title": fallback_title}


# ---- matching an AniList release to ani-cli's search results ----
_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6}
# Words that mark a different kind of release than the TV series.
_EXTRA_WORDS = {"movie", "film", "ova", "oad", "special", "specials", "recap", "mini",
                "chibi", "petit", "pv", "picture", "drama"}
_FORMAT_EXTRAS = {"MOVIE": {"movie", "film"}, "OVA": {"ova", "oad"}, "SPECIAL": {"special", "specials", "recap"}}
_SIG_DROP = {"the", "season", "part", "cour", "st", "nd", "rd", "th", "tv"}


def _title_words(title):
    t = unicodedata.normalize("NFKD", title or "").replace("×", "x").lower()
    return re.findall(r"[a-z0-9]+", t)


def _title_sig(title, explicit_only=False):
    """(season, part, extra words, base words) of a title. explicit_only
    reads only spelled-out seasons ("Season 2", "2nd Season"): synonyms like
    "SnK 4" number seasons in ways the release's own titles do not."""
    words = _title_words(title)
    text = " ".join(words)
    season = part = None
    m = re.search(r"\b(?:season|s)\s*(\d{1,2})\b", text) or re.search(r"\b(\d{1,2})(?:st|nd|rd|th) season\b", text)
    if m:
        season = int(m.group(1))
    m = re.search(r"\b(?:part|cour)\s*(\d{1,2})\b", text)
    if m:
        part = int(m.group(1))
    if season is None and not explicit_only and len(words) > 1:
        if words[-1] in _ROMAN:
            season = _ROMAN[words[-1]]
        elif re.fullmatch(r"[2-9]", words[-1]) and words[-2] not in ("part", "cour"):
            season = int(words[-1])
    extras = {w for w in words if w in _EXTRA_WORDS}
    marks = {str(season), str(part)} | ({k for k, v in _ROMAN.items() if v == season})
    base = [w for w in words if w not in _SIG_DROP and w not in extras and w not in marks]
    return season, part, extras, base


def _title_similarity(a, b):
    if "".join(a) == "".join(b):  # "Dan Da Dan" = "Dandadan"
        return 1.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / len(sa | sb) if sa and sb else 0.0


def release_titles(m):
    t = m.get("title") or {}
    titles = [t.get("english"), t.get("romaji")] + list(m.get("synonyms") or [])
    out = []
    for x in titles:
        if x and x not in out and sum(ord(ch) < 128 for ch in x) >= 0.8 * len(x):
            out.append(x)
    return out


def anicli_query(title):
    """A search query the site accepts: ASCII words only — "×" fails with
    HTTP 400 and "[" sets off curl's URL globbing."""
    t = unicodedata.normalize("NFKD", title).replace("×", "x")
    t = t.translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'}))
    t = "".join(ch if ch.isascii() else " " for ch in t)
    t = re.sub(r"[\[\]{}()<>\"?*#%^|\\~`]", " ", t)
    return " ".join(t.split()).strip(" -:")


def _match_score(cand, m):
    """How well an ani-cli result title fits the release: the best title
    similarity over the release's titles (English, romaji, synonyms) whose
    season/part agree with the candidate's; 0 when none agrees or the
    candidate is a different kind of release (movie, OVA…)."""
    c_season, c_part, c_extras, c_base = _title_sig(cand)
    allowed = _FORMAT_EXTRAS.get(m.get("format"), set())
    best = 0.0
    for t in release_titles(m):
        t_season, t_part, t_extras, t_base = _title_sig(t)
        if (c_season or 1) != (t_season or 1) or (c_part or 1) != (t_part or 1):
            continue
        if c_extras - t_extras - allowed:
            continue
        best = max(best, _title_similarity(c_base, t_base))
    return best


def _count_fits(episodes, m):
    """ani-cli's episode list against AniList's count: a merged-seasons
    listing or a different show of the same name fails here."""
    n = sum(1 for e in episodes if re.fullmatch(r"\d+", e) and int(e) >= 1)
    status = m.get("status")
    if status == "NOT_YET_RELEASED":
        # Nothing has aired: any listed episodes belong to another show
        # ("Chainsaw Man" for the announced "Chainsaw Man: Shikaku-hen").
        return False
    if status == "RELEASING" and (m.get("nextAiringEpisode") or {}).get("episode"):
        aired = release_aired(m)
        return aired - max(4, aired * 0.1) <= n <= aired + 2
    if status in ("RELEASING", "HIATUS"):
        # Airing without an AniList schedule (or on hiatus): any count up to
        # the planned total fits (still rejects merged multi-season listings).
        total = m.get("episodes")
        return 0 < n <= total + mapping.extra_episode_slack(total) if total else n > 0
    if m.get("episodes"):
        total = m["episodes"]
        return abs(n - total) <= mapping.extra_episode_slack(total)
    return n > 0


def stream_match(m):
    """Find the release among ani-cli's search results: search its titles,
    rank results by title fit (season, part and kind must agree with one of
    the release's titles), and accept the best one whose episode list fits
    AniList's count. None when nothing fits — a wrong match plays the wrong
    episodes, so no guessing. Returns (query, title, index, episodes)."""
    titles = release_titles(m)
    t = m.get("title") or {}
    main = [x for x in (t.get("english"), t.get("romaji")) if x]
    # Search the main titles and the longer synonyms ("SnK 4" finds noise).
    queries = [x for x in titles if x in main or len(re.sub(r"[^A-Za-z]", "", x)) >= 8][:5]
    # The season a release's titles spell out: tie-breaks equal fits —
    # "Kaguya-sama: Love is War?" (S2) reads exactly like season 1's title,
    # its synonym "… Season 2" does not.
    spelled = [x for x in (_title_sig(x, explicit_only=True)[0] for x in titles) if x]
    hint = max(spelled) if spelled else next((x for x in (_title_sig(x)[0] for x in main) if x), 1)
    cands, tried, failures = {}, set(), []

    def search(q):
        if not q or q.lower() in tried:
            return None
        tried.add(q.lower())
        try:
            return anicli.anicli_search(q)["results"]
        except anicli.AniCliError as e:
            failures.append(e)
            return None

    def add(q, results):
        # Keyed by title and which of that title's results it is: remakes
        # share a title ("Berserk" 1997 and 2016), and the second one must
        # be probed and linked by its own position, not folded into the first.
        seen = {}
        for r in results or []:
            if r["title"] is None:
                continue
            nth = seen[r["title"]] = seen.get(r["title"], 0) + 1
            score = _match_score(r["title"], m)
            if score < 0.5:
                continue
            bonus = 1 if (_title_sig(r["title"])[0] or 1) == hint else 0
            key = (r["title"], nth)
            if key not in cands or cands[key][:2] < (bonus, score):
                cands[key] = (bonus, score, q, r["title"], r["index"])

    for title in queries:
        q = anicli_query(title)
        results = search(q)
        if results and results[0]["title"] is None:
            # One hit: ani-cli takes it without listing it, so its title is
            # unknown. Shorter queries usually list it by name; the lone hit
            # itself stays a fallback, kept only if its episode count fits.
            cands.setdefault(f"?{q}", (0, 0.9, q, None, 1))
            words = q.split()
            shorter = [" ".join(words[:-cut]) for cut in range(1, min(3, len(words) - 1) + 1)]
            if not shorter and len(q) >= 5:
                shorter = [q[:-2]]
            for sq in shorter:
                listed = search(sq)
                if listed and listed[0]["title"] is not None:
                    add(sq, listed)
                    break
        else:
            add(q, results)
        if any(c[1] == 1.0 for c in cands.values()):
            break  # an exact title: no need to search the other names
    # The top candidates' episode lists are fetched side by side (TODO 61:
    # one after another they added ~0.3 s each); the best-ranked one that
    # fits wins, exactly as before.
    top = sorted(cands.values(), key=lambda c: (-c[0], -c[1]))[:4]

    def episodes_of(c):
        try:
            return anicli.anicli_episodes({"query": c[2], "title": c[3], "idx": c[4]})
        except anicli.AniCliError as e:
            failures.append(e)
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        lists = list(pool.map(episodes_of, top)) if len(top) > 1 else [episodes_of(c) for c in top]
    for (_, _, query, title, idx), episodes in zip(top, lists):
        if episodes is not None and _count_fits(episodes, m):
            return query, title, idx, episodes
    upgrade_err = next((f for f in failures if getattr(f, "needs_upgrade", False)), None)
    if upgrade_err is not None:
        raise upgrade_err
    if not cands and failures and len(failures) == len(tried):
        # Every search failed (offline, site down): that is no verdict.
        raise anicli.AniCliError(str(failures[-1]))
    if top and failures and all(x is None for x in lists):
        # The searches worked but no episode list could be read (a VPN
        # hiccup, the site limiting the probes): no verdict either, never
        # a day of "isn't available to watch online".
        raise anicli.AniCliError(str(failures[-1]))
    return None


VPN_BLOCKED = "The streaming site is blocking this VPN server — try switching VPN servers or try again later."
_UNREACHABLE = ("connection error", "request failed", "did not answer", "could not resolve",
                "could not fetch", "no http response", "timed out")


def reach_error(msg):
    """The site turning ani-cli away or not answering, in the app's words;
    None for any other failure. Through a VPN both mostly mean the site
    drops that VPN server (a silent drop is curl's exit 28, a timeout), so
    both name the same fix. On Android (Termux) and Windows there is no
    curl-impersonate option in Settings, so ani-cli's plain-curl hint falls
    through to the VPN / Cloudflare message instead."""
    m = (msg or "").lower()
    if "curl-impersonate" in m and not system.ANDROID and not system.WINDOWS:
        return "The streaming site turns plain curl away — install curl-impersonate (Settings → Online episodes)."
    blocked = "cloudflare" in m or "curl-impersonate" in m
    if not blocked and not any(k in m for k in _UNREACHABLE):
        return None
    if settings.vpn_status().get("active"):
        return VPN_BLOCKED
    if blocked:
        return "The streaming site is blocking requests right now — try again later."
    return "Couldn't reach the streaming site — check your connection."


def friendly_stream_error(msg, code="this episode"):
    """ani-cli's (and the site's) failures in the app's words."""
    m = (msg or "").lower()
    if "update ani-cli" in m or "termux" in m:
        return msg  # anicli_check / Android's Termux setup: the user has to act, keep the details
    if "not released" in m:
        return f"{code} isn't out yet."
    reach = reach_error(msg)
    if reach:
        return reach
    if "no sources found for dub" in m:
        return f"{code} has no English dub yet."
    if "no sources found for sub" in m:
        return f"{code} has no subbed version online."
    if "no sources found" in m or "no valid sources" in m:
        return f"{code} can't be loaded right now — try again in a bit."
    if "invalid anime selection" in m or m == STREAM_UNAVAILABLE.lower():
        return STREAM_UNAVAILABLE
    if "not found" in m and "ani-cli" in m:
        return "Watching online needs ani-cli — install it and make sure it is on PATH."
    return f"Couldn't play {code}."


_link_locks = {}
_link_locks_guard = threading.Lock()
_resolving = set()
_resolve_failed = {}  # media_id -> unix ts; stops frLoad's 400ms poll from re-spawning a failing autolink
RESOLVE_RETRY = 60


def _media_lock(media_id):
    with _link_locks_guard:
        return _link_locks.setdefault(media_id, threading.Lock())


def _store_link(media_id, query, title, idx, mode, episodes, matched_by, display):
    meta = stream_meta(media_id, display or title or query)
    with database.db() as c:
        c.execute("""INSERT INTO stream_links(media_id,query,title,idx,mode,episodes,episodes_ts,meta,updated_at,matched_by)
                     VALUES(?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(media_id) DO UPDATE SET query=excluded.query, title=excluded.title,
                     idx=excluded.idx, mode=excluded.mode, episodes=excluded.episodes,
                     episodes_ts=excluded.episodes_ts, meta=excluded.meta, updated_at=excluded.updated_at,
                     matched_by=excluded.matched_by""",
                  (media_id, query, title, idx or 1, mode, json.dumps(episodes), time.time(),
                   json.dumps(meta), util.utc_stamp(), matched_by))
    _stream_miss(media_id, False)
    anicli.forget_kept()


def stream_autolink(media_id, rematch=False):
    """The ani-cli link for a release, made on first need — nobody picks a
    search result by hand. rematch=True replaces a link whose result ani-cli
    no longer lists. Raises AniCliError with a message for the UI."""
    with _media_lock(media_id):
        link = stream_link_get(media_id)
        if link and not rematch:
            return link
        if not rematch and media_id in stream_missed_ids():
            raise anicli.AniCliError(STREAM_UNAVAILABLE)
        if not anicli.anicli_path():
            raise anicli.AniCliError(friendly_stream_error("ani-cli not found"))
        _resolving.add(media_id)
        try:
            try:
                m = release_meta(media_id)
            except Exception:
                raise anicli.AniCliError("Couldn't reach AniList — check your connection.")
            if not m:
                raise anicli.AniCliError(STREAM_UNAVAILABLE)
            if m.get("status") == "NOT_YET_RELEASED":
                raise anicli.AniCliError("This isn't out yet.")  # no miss: it will be
            try:
                found = stream_match(m)
            except anicli.AniCliError as e:
                raise anicli.AniCliError(friendly_stream_error(str(e)), needs_upgrade=e.needs_upgrade)
            if not found:
                _stream_miss(media_id, True)
                util.log("no ani-cli match for AniList %s (%s)" % (media_id, release_titles(m)[:2]))
                raise anicli.AniCliError(STREAM_UNAVAILABLE)
            query, title, idx, episodes = found
            mode = link["mode"] if link else anicli.stream_prefs()["mode"]
            _store_link(media_id, query, title, idx, mode, episodes, "auto", None)
            return stream_link_get(media_id)
        finally:
            _resolving.discard(media_id)


def stream_resolve_async(media_id):
    """Start linking a release in the background (a page was opened), so
    its real episode list is there before anyone clicks."""
    if (media_id in _resolving or time.time() - _resolve_failed.get(media_id, 0) < RESOLVE_RETRY
            or stream_link_get(media_id) or not anicli.anicli_path()
            or media_id in stream_missed_ids() or not settings.site_ok()):
        return
    _resolving.add(media_id)

    def run():
        try:
            stream_autolink(media_id)
            _resolve_failed.pop(media_id, None)
        except anicli.AniCliError:
            _resolve_failed[media_id] = time.time()
        except Exception as e:
            util.log("linking %s failed: %s" % (media_id, e))
            _resolve_failed[media_id] = time.time()
        finally:
            _resolving.discard(media_id)

    threading.Thread(target=run, daemon=True).start()


def stream_link_set(media_id, query, title, idx=1, mode=None, display=None):
    """A user-picked result ("Wrong episodes?"): wins over the automatic
    match. The episode probe runs first, so only a working pick is kept."""
    query = anicli.clean_query(query)  # it becomes ani-cli's argument: never one of its options
    if not query:
        raise anicli.AniCliError("Enter a title to search for.")
    link = stream_link_get(media_id)
    mode = mode if mode in anicli.STREAM_MODES else (link["mode"] if link else anicli.stream_prefs()["mode"])
    episodes = anicli.anicli_episodes({"query": query, "title": title or None, "idx": idx or 1, "mode": mode})
    _store_link(media_id, query, title or None, idx, mode, episodes, "user", display)
    return {"ok": True, "show_id": f"aid:{media_id}", "episodes": len(episodes)}


def stream_refresh(media_id):
    """Ask ani-cli for the episode list again (new episodes of airing shows)."""
    link = stream_link_get(media_id)
    if not link:
        return {"error": STREAM_UNAVAILABLE}
    try:
        episodes = anicli.anicli_episodes(link)
    except anicli.AniCliError as e:
        if "no longer finds" not in str(e).lower():
            raise
        # A provider or title change (e.g. ani-cli 5.1 → 5.2): re-match once.
        new_link = stream_autolink(media_id, rematch=True)
        return {"ok": True, "episodes": len(new_link["episodes"]),
                "added": len(set(new_link["episodes"]) - set(link["episodes"]))}
    meta = link["meta"]
    if not meta.get("poster"):
        meta = stream_meta(media_id, meta.get("title") or link["title"] or link["query"])
    if episodes != link["episodes"]:
        anicli.forget_kept()  # an episode list from before this one came out
    with database.db() as c:
        c.execute("UPDATE stream_links SET episodes=?, episodes_ts=?, meta=? WHERE media_id=?",
                  (json.dumps(episodes), time.time(), json.dumps(meta), media_id))
    return {"ok": True, "episodes": len(episodes), "added": len(set(episodes) - set(link["episodes"]))}


def stream_set_mode(media_id, mode):
    with database.db() as c:
        n = c.execute("UPDATE stream_links SET mode=?, updated_at=? WHERE media_id=?",
                      (mode, util.utc_stamp(), media_id)).rowcount
    return {"ok": True, "mode": mode} if n else {"error": STREAM_UNAVAILABLE}


def stream_switch_mode(media_id, mode):
    """The show page's Sub/Dub toggle: every online episode follows, so the
    episode list is re-read in the new language and one episode is probed for
    a real source (S7-1: ani-cli 5.2+ lists the same episodes for sub and dub).
    Auto-links on demand so the toggle works on first open (TODO 324). A
    language with no source keeps the old one."""
    link = stream_link_get(media_id)
    if not link:
        try:
            link = stream_autolink(media_id)
        except anicli.AniCliError as e:
            if e.needs_upgrade or reach_error(str(e)):
                raise
            return {"error": str(e)}
    if link["mode"] == mode:
        return {"ok": True, "mode": mode, **_apply_mode_source(media_id, mode)}
    old = link["mode"]
    stream_set_mode(media_id, mode)
    try:
        r = stream_refresh(media_id)
    except anicli.AniCliError as e:
        stream_set_mode(media_id, old)
        if e.needs_upgrade:
            return anicli.error_dict(e, str(e))
        reach = reach_error(str(e))
        if reach:
            return anicli.error_dict(e, reach)
        return {"error": "No %s version found online." % ("dubbed" if mode == "dub" else "subbed")}
    if not r or r.get("error") or not r.get("episodes"):
        stream_set_mode(media_id, old)
        return {"error": (r or {}).get("error") or ("No %s version found online." % ("dubbed" if mode == "dub" else "subbed"))}
    fresh = stream_link_get(media_id) or link
    eps = fresh.get("episodes") or []
    if not eps:
        stream_set_mode(media_id, old)
        return {"error": "No %s version found online." % ("dubbed" if mode == "dub" else "subbed")}
    try:
        ok = anicli.anicli_has_source(fresh, eps[0], mode)
    except anicli.AniCliError as e:
        stream_set_mode(media_id, old)
        return anicli.error_dict(e, reach_error(str(e)) or "Couldn't check %s availability — try again." % ("dub" if mode == "dub" else "sub"))
    if not ok:
        stream_set_mode(media_id, old)
        return {"error": "No %s version found online." % ("dubbed" if mode == "dub" else "subbed")}
    return {"ok": True, "mode": mode, "episodes": r["episodes"], **_apply_mode_source(media_id, mode)}


def ready_language(ep_id, mode, wanted):
    """The player's Sub/Dub switch (TODO 153): ani-cli finds this episode
    in the other language while it keeps playing. {"slot": prepared run,
    ready to go}; {"slot": None} when runs can't be prepared here (the
    switch then starts the normal way); {"error": words} when ani-cli has
    no such version; None when wanted() turned false (called off)."""
    mid = stream_media_id(ep_id)
    link = stream_link_get(mid) if mid else None
    if not link:
        return {"error": STREAM_UNAVAILABLE}
    token = ep_id.split(":", 2)[2]
    sock = player.ipc_socket_path()
    slot = prepare.spawn(_prepare_key(link, ep_id, mode), link, token, mode, sock, player.mpv_env(sock))
    if not slot:
        return {"slot": None}
    deadline = time.time() + anicli.STREAM_STARTUP_TIMEOUT
    while not prepare.ready(slot):
        if not wanted():
            prepare.end(slot)
            return None
        if slot["proc"].poll() is not None or time.time() > deadline:
            try:
                text = slot["err"].read_text(errors="replace")
            except OSError:
                text = ""
            prepare.end(slot)
            msg = anicli.anicli_message(text)
            util.log("sub/dub switch for %s: %s" % (ep_id, msg or "no link"))
            if "no sources found" in msg.lower() or "episode not released" in msg.lower():
                return {"error": f"E{token} has no {'English dub' if mode == 'dub' else 'subbed version'} yet."}
            return {"error": friendly_stream_error(msg, f"E{token}") if msg else
                    f"Couldn't load the {'dub' if mode == 'dub' else 'sub'} — still playing this one."}
        time.sleep(0.25)
    return {"slot": slot}


def relist(media_id):
    """After the player switched language: the episode list in the new
    one, like the show page's toggle. Best effort; an empty answer keeps
    the old list."""
    try:
        link = stream_link_get(media_id)
        episodes = anicli.anicli_episodes(link) if link else []
    except anicli.AniCliError:
        return
    if episodes:
        with database.db() as c:
            c.execute("UPDATE stream_links SET episodes=?, episodes_ts=? WHERE media_id=?",
                      (json.dumps(episodes), time.time(), media_id))


def _stream_num(token):
    f = float(token)
    return int(f) if f.is_integer() else f


def disk_ep(ep):
    return not ep["id"].startswith("stream:")


def entry_files(scan, media_id):
    """{the entry's own episode number: episode} of every file that maps to
    it (release_units), and the folder downloads for it go to: the folder
    season holding its files under its own numbers (files are saved as
    "… Episode N"), or None."""
    eps, homes = {}, {}
    for s in scan:
        for u in mapping.release_units(s):
            if u["media_id"] != media_id:
                continue
            for ep, n in u["eps"]:
                if disk_ep(ep):
                    eps.setdefault(n, ep)
            for i in u["seasons"]:
                sea = s["seasons"][i]
                if any(r["id"] == media_id and r["offset"] == 0 and r["last_ep"] is None for r in sea["releases"]):
                    folder = library.abs_path(sea["episodes"][0]["rel"]).parent
                    homes[folder] = homes.get(folder, 0) + len(sea["episodes"])
    return eps, max(homes, key=homes.get) if homes else None


def _stream_show(link, rows, extra=None):
    """A release's online episodes in the scanned-show shape, so history,
    continue watching, playback and progress sync read them like any other
    episodes. Files of the same release are their own episodes; the
    franchise page shows the two as one."""
    mid, meta = link["media_id"], link["meta"]
    eps = []
    for token in link["episodes"]:
        sid = f"stream:{mid}:{token}"
        num = _stream_num(token)
        r = rows.get(sid)
        eps.append({"id": sid, "stream_id": sid, "token": token, "number": num, "rel": None,
                    "files": [], "season": 1, "season_label": "Episodes", "installed": False,
                    "watched": bool(r[0]) if r else False, "position": r[1] if r else 0,
                    "duration": r[2] if r else 0, "last_played": r[3] if r else None})
    title = meta.get("title") or link["title"] or link["query"]
    total = meta.get("episodes")
    int_count = sum(1 for e in eps if isinstance(e["number"], int) and e["number"] >= 1)
    cap = total if total and int_count <= total + mapping.extra_episode_slack(total) else None
    return {"id": f"aid:{mid}", "kind": "stream", "path": None, "title": title, "collection": None,
            "poster": library.img_url(meta.get("poster")), "banner": library.img_url(meta.get("banner")),
            "movie": meta.get("format") == "MOVIE" and len(eps) <= 1,
            "meta": {"anilist_id": mid, "title": title, "year": meta.get("year"),
                     "score": meta.get("score"), "popularity": meta.get("popularity"),
                     "overview": meta.get("overview"),
                     "format": meta.get("format"), "episodes_meta": None, "episode_thumbs": None},
            # One season that is the release itself, so progress sync and
            # completion (release_units) count its episodes for it. Extra
            # provider episodes within _count_fits' slack remain playable in
            # `episodes` while `last_ep` caps tracked AniList progress at total.
            "seasons": [{"key": 1, "season": 1, "label": "Episodes", "episodes": eps,
                         "thumbs": meta.get("thumbs"), "titles": meta.get("titles"),
                         "releases": [{"id": mid, "first_ep": 1, "last_ep": cap, "offset": 0,
                                       "total": total}]}],
            "stream": {"mode": link["mode"], "total": total,
                       "matched_by": link.get("matched_by"),
                       "stale": time.time() - link["episodes_ts"] > anicli.STREAM_EPISODES_TTL, **(extra or {})}}


def _stream_rows():
    with database.db() as c:
        return {r[0]: r[1:] for r in c.execute(
            "SELECT id, watched, position, duration, last_played FROM episodes WHERE id LIKE 'stream:%'")}


def stream_shows(scan, links=None):
    """Every linked release as a show (scan: disk-only, with merge_db's facts)."""
    links = stream_links_all() if links is None else links
    if not links:
        return []
    rows = _stream_rows()
    return [_stream_show(link, rows) for link in links]


_meta_asked = set()


def _fetch_meta_later(mid):
    """AniList's info for a release, in the background, once a run; open
    pages reload when it is there."""
    if mid in _meta_asked:
        return
    _meta_asked.add(mid)

    def run():
        try:
            if release_meta(mid):
                from . import peersync
                peersync.changed()
        except Exception as e:
            util.log("release info for %s: %s" % (mid, e))
    threading.Thread(target=run, daemon=True).start()


def played_unlinked_shows(links, on_disk):
    """Releases played or actively rewatched but never linked by ani-cli here,
    and not on disk: episodes and active rewatches another device synced
    (Decision 91, 107), so Home and History show them, as the show page would
    (release_show: Play links on the way). Only releases with a played episode
    or an active rewatch count (a mark from "Mark what you watched" has no play
    time). Uses AniList's info as stored; a release without it is fetched once
    and shows a moment later."""
    linked = {l["media_id"] for l in links}
    rows = _stream_rows()
    played = {}
    for eid, r in rows.items():
        if not r[3]:
            continue
        try:
            _, mid, token = eid.split(":", 2)
            mid, n = int(mid), float(token)
        except ValueError:
            continue
        if mid not in linked and mid not in on_disk and n.is_integer():
            played.setdefault(mid, set()).add(int(n))
    with database.db() as c:
        rw_rows = c.execute(
            "SELECT ref, done FROM rewatches WHERE started_at IS NOT NULL AND ref LIKE 'aid:%'"
        ).fetchall()
    for ref, done_s in rw_rows:
        try:
            mid = int(ref.split(":", 1)[1])
        except ValueError:
            continue
        if mid in linked or mid in on_disk:
            continue
        nums = played.setdefault(mid, set())
        try:
            done = json.loads(done_s) if done_s else []
        except ValueError:
            done = []
        for x in done:
            if isinstance(x, (int, float)) and not isinstance(x, bool) and float(x).is_integer() and x >= 1:
                nums.add(int(x))
    out = []
    for mid, nums in sorted(played.items()):
        hit = database.cache_get_ts(f"release:v1:{mid}")
        m = (hit[0] or {}).get("media") if hit else None
        if not m:
            if hit is None:
                _fetch_meta_later(mid)
            continue
        link = {"media_id": mid, "query": None, "title": None, "mode": anicli.stream_prefs()["mode"],
                "episodes": [str(n) for n in range(1, max([release_aired(m)] + list(nums)) + 1)],
                "episodes_ts": time.time(), "meta": _release_display(m, None, art=False)}
        ready = bool(anicli.anicli_path())
        out.append(_stream_show(link, rows, {"provisional": True, "ready": ready,
                                             "unavailable": not ready or mid in stream_missed_ids()}))
    return out


def library_shows():
    """(disk shows, online shows) — the one view of "a show" every episode
    lookup goes through."""
    scan = library.scan_library()
    library.merge_db(scan)
    return scan, stream_shows(scan)


def stream_media_id(ref):
    """The AniList id inside "stream:<id>:<ep>" / "aid:<id>", else None."""
    try:
        return int(ref.split(":")[1])
    except (IndexError, ValueError):
        return None


def release_show(media_id):
    """The page for a release nobody linked yet: AniList's episodes as
    online episodes, while the link is made in the background. Their ids
    are already the final "stream:" ids, so a click plays them directly."""
    m = release_meta(media_id)
    if not m:
        return None
    disp = _release_display(m, None, art=False)
    link = {"media_id": media_id, "query": None, "title": None, "mode": anicli.stream_prefs()["mode"],
            "episodes": [str(n) for n in range(1, release_aired(m) + 1)], "episodes_ts": time.time(),
            "meta": disp}
    unavailable = not anicli.anicli_path() or media_id in stream_missed_ids()
    return _stream_show(link, _stream_rows(),
                        {"provisional": True, "unavailable": unavailable, "ready": bool(anicli.anicli_path())})


def trackable(s):
    """A show as progress sync and the completion check read it: whole
    episode numbers from 1 (a streamed episode 0 or 12.5 recap is no
    AniList progress)."""
    return dict(s, seasons=[dict(sea, episodes=[e for e in sea["episodes"]
                                                if isinstance(e["number"], int) and e["number"] >= 1])
                            for sea in s["seasons"]])


def session_label(sea, ep):
    """The now-playing label: S1 · E3, SP · E2, or E3 for a release page."""
    label = sea.get("label") or ""
    if label == "Episodes":
        return f"E{ep['number']}"
    if label.startswith("Season"):
        short = f"S{sea.get('shown') or sea['season']}"
    elif label == "Specials":
        short = "SP"
    else:
        short = label
    return f"{short} · E{ep['number']}"


def mpv_script_flag():
    """--script for the skip-credits hotkey, usable inside
    ANI_CLI_PLAYER_FLAGS: ani-cli splits that on whitespace, so a path with
    spaces goes through a symlink in the private runtime dir — the short
    8.3 name on Windows — or is left out (system.space_free_path)."""
    if not SKIP_CREDITS_LUA.exists():
        return None
    path = system.space_free_path(SKIP_CREDITS_LUA)
    return f"--script={path}" if path else None


_session_notice = {"msg": None, "ts": 0.0}


def _prepare_key(link, ep_id, mode):
    """What a prepared run was started for: any of it changing makes it the
    wrong run (another language, quality or search result)."""
    return (ep_id, mode, anicli.stream_prefs()["quality"], link["query"], link["title"], link["idx"])


# 0, 1, 3 and 7 s between tries, six rounds (seg_max_retry): over a minute for
# one piece. A site's own Retry-After is passed over: FFmpeg gives up at once on
# one longer than reconnect_delay_max, which skips pieces again.
STREAM_LAVF_OPTS = (
    "reconnect=1",
    "reconnect_on_network_error=1",
    "reconnect_on_http_error=429,500,502,503,504",
    "reconnect_delay_max=8",
    "reconnect_max_retries=8",
    "respect_retry_after=0",
)
_mpv_opt_cache = {}


def _mpv_supports(flag):
    """Whether the installed mpv accepts `flag` (probed once per binary)."""
    exe = system.find_program("mpv")
    if not exe:
        return False
    key = (exe, flag)
    if key in _mpv_opt_cache:
        return _mpv_opt_cache[key]
    try:
        r = subprocess.run([exe, "--no-config", flag, "--version"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=3, **system.quiet())
        ok = r.returncode == 0 and "mpv " in (r.stdout or "")
    except (OSError, subprocess.SubprocessError):
        ok = False
    except ValueError:
        return False
    _mpv_opt_cache[key] = ok
    return ok


def stream_reconnect_args():
    """HTTP backoff for online HLS streams: mpv 0.42+ defaults to stream_curl,
    which fails immediately on HTTP 429 without backing off so FFmpeg's HLS
    demuxer burns through seg_max_retry in milliseconds and skips minutes of
    segments into RAM cache. Switching to FFmpeg's http protocol with
    reconnect_on_http_error=429,5xx backs off cleanly on the same segment."""
    args = ["--curl-enabled=no"] if _mpv_supports("--curl-enabled=no") else []
    return args + [f"--stream-lavf-o-append={o}" for o in STREAM_LAVF_OPTS]


def stream_guard_args():
    """The script that flags skipped HLS segments."""
    script = system.space_free_path(STREAM_GUARD_LUA) if STREAM_GUARD_LUA.exists() else None
    return [f"--script={script}"] if script else []


def player_flags(ep_id, sock, from_start=False, handoff=None, start=None):
    """mpv's flags for an online episode (on top of ani-cli's own): the
    hub's socket, where it starts, Settings → mpv, the hub's scripts. The
    first one is the socket. seg_max_retry + stream_reconnect_args let
    FFmpeg's HLS demuxer back off and retry failed/rate-limited segments
    instead of skipping minutes of the episode into RAM cache."""
    flags = [f"--input-ipc-server={sock}", "--no-input-terminal",
             "--demuxer-lavf-o-append=seg_max_retry=5",
             *stream_reconnect_args(),
             *player.start_args(ep_id, from_start, handoff, start=start), *settings.mpv_flags()]
    script = mpv_script_flag()
    if script:
        flags.append(script)
    return (flags + stream_guard_args()
            + player.easy_read_args(system.space_free_path)
            + player.restyle_args(system.space_free_path)
            + player.sharp_args(system.space_free_path)
            + player.design_args(system.space_free_path)
            + player.mouse_args(system.space_free_path)
            + player.wait_args(system.space_free_path)
            + gpu.args(system.space_free_path)
            + keep_args())


def keep_args():
    """The script that keeps an episode closed midway ready (Decision 141)."""
    script = system.space_free_path(KEEP_READY_LUA) if KEEP_READY_LUA.exists() and settings.automation_enabled("prepare_online") else None
    return [f"--script={script}"] if script else []


def prepare_episode(ep_id, delay=0.0, place=prepare.NEXT, renewed=False):
    """Get an online episode ready to start, its mpv started ahead with the
    flags a click would give it now (prepare.spawn). Quietly nothing when it
    can't be, or may not: the click starts it the normal way then. A result
    ani-cli stopped listing is re-matched once, as a click would."""
    mid = stream_media_id(ep_id) if ep_id.startswith("stream:") else None
    link = stream_link_get(mid) if mid else None
    if not link or not settings.automation_enabled("prepare_online") or not settings.site_ok():
        return
    token = ep_id.split(":", 2)[2]

    def failed(text):
        msg = anicli.anicli_message(text)
        util.log("preparing %s failed: %s" % (ep_id, msg or "no message"))
        if renewed or "invalid anime selection" not in msg.lower() or not settings.site_ok():
            return
        try:
            stream_autolink(mid, rematch=True)
        except anicli.AniCliError:
            _stream_miss(mid, False)  # only a click may call a linked show unavailable
            return
        if not place.taken():  # something else was asked for meanwhile
            prepare_episode(ep_id, 0.0, place, renewed=True)

    if token in link["episodes"] and anicli.anicli_path():
        sock = player.ipc_socket_path()
        prepare.request(_prepare_key(link, ep_id, link["mode"]), link, token, link["mode"], sock,
                        player.mpv_env(sock), delay, ahead=player_flags(ep_id, sock), place=place, on_fail=failed)


def prepare_page(ep_id, point=False):
    """A page shows this episode as the next one. While something plays,
    the next episode's run (player.watch_process) keeps its place.
    `point`: the mouse rests on the episode; that has a place of its own,
    but never takes bandwidth from an online episode on screen."""
    with player._active_lock:
        busy, online = bool(player._active), any(x.startswith("stream:") for x in player._active)
    if point:
        if not ep_id.startswith("stream:"):
            player.warm(ep_id)
        elif not online:
            prepare_episode(ep_id, place=prepare.POINT)
    elif not busy:
        prepare_episode(ep_id, prepare.PAGE_DELAY)


def prepare_after(ep_id):
    """An episode is near its end: get what plays after it ready."""
    try:
        nxt = player.next_up(ep_id)
        if nxt["source"] == "online":
            prepare_episode(nxt["id"])
    except Exception as e:
        util.log("preparing after %s failed: %s" % (ep_id, e))


def _archive_prep_stderr(prep, title, code, play_mode):
    """Keep a prepared run's stderr in anicli-stderr.log when it wrote
    anything, before prepare.clean deletes its temp folder."""
    if prep.get("shared_log"):
        return  # it started the normal way: its words are there already
    try:
        data = prep["err"].read_bytes()
    except OSError:
        return
    if not data.strip():
        return
    try:
        config.DATA.mkdir(parents=True, exist_ok=True)
        with open(config.DATA / "anicli-stderr.log", "ab") as f:
            f.write(f"\n=== {util.utc_stamp()}  {title} {code} ({play_mode})\n".encode())
            f.write(data)
            if not data.endswith(b"\n"):
                f.write(b"\n")
    except OSError:
        pass


def start_stream(ep_id, mode=None, sub_once=False, rematched=False, from_start=False, cold=False,
                 handoff=None, start=None, expected_gen=None):
    """Play an online episode: link the release if nobody has yet, then let
    ani-cli resolve the episode and run mpv in the foreground
    (--exit-after-play) with the hub's IPC socket, resume point and
    skip-credits script in ANI_CLI_PLAYER_FLAGS. watch_process tracks the
    ani-cli process like a local mpv. A dub that isn't out yet falls back to
    the sub once; a result ani-cli stopped listing is re-matched once. A
    run prepared before the click (prepare.py) is used when it fits; cold
    skips that, for the retry after one failed. handoff: the player's
    Sub/Dub switch (player._switch) — its own prepared run, the spot
    to start at, and the old player left running until this one plays."""
    if expected_gen is not None and player.play_gen() != expected_gen:
        return {"ok": False, "aborted": True}
    player._note_manual_start(ep_id)
    mid = stream_media_id(ep_id)
    token = ep_id.split(":", 2)[2] if mid else ""
    if not mid or not anicli.STREAM_EP_RE.match(token):
        return {"error": "unknown episode"}
    if not system.find_program("mpv"):
        return {"error": "mpv was not found — install mpv and make sure it is on PATH."}
    try:
        link = stream_autolink(mid)
    except anicli.AniCliError as e:
        return anicli.error_dict(e, reach_error(str(e)))
    if mode in anicli.STREAM_MODES and mode != link["mode"]:
        if not handoff:
            stream_set_mode(mid, mode)
        link = dict(link, mode=mode)
    if token not in link["episodes"] and time.time() - link["episodes_ts"] > 60:
        try:
            stream_refresh(mid)
            link = stream_link_get(mid)
        except anicli.AniCliError:
            pass
    if token not in link["episodes"]:
        return {"error": f"E{token} isn't out yet."}
    s, ep = library.episode_by_id(ep_id)
    if not ep:
        return {"error": "unknown episode"}
    sea = next(x for x in s["seasons"] if any(e is ep for e in x["episodes"]))
    label = session_label(sea, ep)
    code = f"E{token}"
    play_mode = "sub" if sub_once else (mode if mode in anicli.STREAM_MODES else link["mode"])
    if handoff:
        prep = handoff.pop("slot", None) if not cold else None
    else:
        player.await_closing()
        prep = None if cold else prepare.take(_prepare_key(link, ep_id, play_mode))
    sock = prep["sock"] if prep else player.ipc_socket_path()
    flags = player_flags(ep_id, sock, from_start, handoff, start=start)
    with database.db() as c:
        # Identity stamp (TODO 25): history stays readable without the link.
        c.execute("INSERT INTO episodes(id,show_id,label) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE"
                  " SET show_id=excluded.show_id, label=excluded.label", (ep_id, s["id"], label))
    errlog = config.DATA / "anicli-stderr.log"
    # Answers the site gave a moment ago (anicli.kept_env); cold asks afresh.
    kept = {} if cold else anicli.kept_env()
    had_kept = bool(kept) and anicli.has_kept()

    def spawn_cold():
        user_flags = os.environ.get("ANI_CLI_PLAYER_FLAGS", "").strip()
        use_fallback = anicli.can_fallback() and bool(mpv_script_flag())
        extra = anicli.fallback_env(sock) if use_fallback else {}
        env = anicli.anicli_env(link, ANI_CLI_PLAYER="mpv", ANI_CLI_PLAYER_FLAGS=" ".join([*flags, user_flags]).strip(),
                                ANI_CLI_MODE=play_mode, **player.mpv_env(sock), **extra, **kept)
        err, off = None, 0
        try:
            err = open(errlog, "ab")
            err.write(f"\n=== {util.utc_stamp()}  {s['title']} {code} ({play_mode})\n".encode())
            err.flush()
            off = err.tell()
        except OSError:
            err = None
        try:
            run_flag = "--no-detach" if use_fallback else "--exit-after-play"
            return anicli.anicli_spawn([run_flag, "-e", token, link["query"]], env,
                                       subprocess.DEVNULL, err or subprocess.DEVNULL), off
        finally:
            if err:
                err.close()

    if prep:
        # Step 1: retire the old session and claim a generation under _launch_lock,
        # then release _launch_lock across prepare.go()'s SHOW_WAIT so another click
        # isn't blocked up to 11.5 s.
        with player._launch_lock:
            if expected_gen is not None and player.play_gen() != expected_gen:
                prepare.end(prep)
                return {"ok": False, "aborted": True}
            my_gen = player._bump_play_gen()
            with player._active_lock:
                old = next(iter(player._active.values()), None)
            if old:
                player.finish_superseded(old, ep_id, handoff)
                player.retire_session(old["proc"], handoff)
        if not handoff:
            player.coming(ep_id, sock)
        if not prepare.go(prep, flags):
            player.came(sock)
            prepare.end(prep)
            prep = None
            sock = player.ipc_socket_path()
            flags[0] = f"--input-ipc-server={sock}"
        with player._launch_lock:
            if player.play_gen() != my_gen:
                if prep:
                    player.came(sock)
                    prepare.end(prep)
                return {"ok": False, "aborted": True}
            if prep:
                proc, errlog, offset = prep["proc"], prep["err"], prep.get("offset", 0)
            else:
                try:
                    proc, offset = spawn_cold()
                except anicli.AniCliError as e:
                    return anicli.error_dict(e, friendly_stream_error(str(e), code))
            with player._active_lock:
                player._session_error.update(ep_id=None, error=None, ts=0.0)
                player._active.clear()
                player._active[ep_id] = {"proc": proc, "ep_id": ep_id, "show_title": s["title"],
                                         "label": label, "percent": 0, "version": 0, "loading": True,
                                         "mode": play_mode, "gen": my_gen, "starts": sock}
            player.came(sock)
    else:
        with player._launch_lock:
            if expected_gen is not None and player.play_gen() != expected_gen:
                return {"ok": False, "aborted": True}
            my_gen = player._bump_play_gen()
            with player._active_lock:
                old = next(iter(player._active.values()), None)
            if old:
                player.finish_superseded(old, ep_id, handoff)
                player.retire_session(old["proc"], handoff)
            try:
                proc, offset = spawn_cold()
            except anicli.AniCliError as e:
                return anicli.error_dict(e, friendly_stream_error(str(e), code))
            with player._active_lock:
                player._session_error.update(ep_id=None, error=None, ts=0.0)
                player._active.clear()
                player._active[ep_id] = {"proc": proc, "ep_id": ep_id, "show_title": s["title"],
                                         "label": label, "percent": 0, "version": 0, "loading": True,
                                         "mode": play_mode, "gen": my_gen, "starts": sock}

    def failure(rc):
        try:
            with open(errlog, "rb") as f:
                f.seek(offset)
                text = f.read().decode(errors="replace")
        except OSError:
            text = ""
        msg = anicli.anicli_message(text)
        util.log("stream %s failed: %s" % (ep_id, msg or "exit code %s" % rc))
        if handoff:
            # The player's Sub/Dub switch: no retry, the old player is still
            # on screen and plays on (player._await_takeover gives it back).
            return friendly_stream_error(msg, code)
        if play_mode == "dub" and "no sources found for dub" in msg.lower():
            _session_notice.update(msg=f"{code} isn't dubbed yet — playing it subbed.", ts=time.time())
            r = start_stream(ep_id, sub_once=True, from_start=from_start, handoff=handoff,
                             start=start, expected_gen=my_gen)
            return r.get("error")
        if "invalid anime selection" in msg.lower() and not rematched:
            try:
                stream_autolink(mid, rematch=True)
            except anicli.AniCliError as e:
                return str(e)
            r = start_stream(ep_id, mode, sub_once, rematched=True, from_start=from_start, handoff=handoff,
                             start=start, expected_gen=my_gen)
            return r.get("error")
        if prep or had_kept:  # its link, or a kept answer, may have gone stale: asking afresh decides
            anicli.forget_kept()
            r = start_stream(ep_id, mode, sub_once, rematched, from_start, cold=True, handoff=handoff,
                             start=start, expected_gen=my_gen)
            return r.get("error")
        return friendly_stream_error(msg, code)

    def keep(position):
        now = player_flags(ep_id, sock)
        if not prepare.same_settings(now, [f for f in flags if f != "--fullscreen"]):
            return False  # a setting was changed meanwhile: it starts afresh
        slot = prep or prepare.adopt(proc, sock, errlog, offset)
        return bool(slot) and prepare.keep({**slot, "key": _prepare_key(link, ep_id, play_mode), "ahead": now,
                                            "ts": time.time(), "pos": position, "kept": True})

    def watch():
        kept = False
        try:
            kept = player.watch_process(proc, ep_id, sock, startup=anicli.STREAM_STARTUP_TIMEOUT, failure=failure, keep=keep)
        finally:
            if prep and kept is not True:
                _archive_prep_stderr(prep, s["title"], code, play_mode)
                prepare.clean(prep)

    threading.Thread(target=watch, daemon=True).start()
    prepare.drop(_prepare_key(link, ep_id, play_mode))
    return {"ok": True, "stream": True}
