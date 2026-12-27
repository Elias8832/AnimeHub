"""The franchise page model the UI draws."""

import json
import threading
import time

from . import anicli, anilist, database, franchise, library, mapping, progress, settings, streaming, subtitles, upscale, util
from .config import config


# --- Franchise page (docs/franchise-page-plan.md, phase 4) ------------------
# One page per franchise: every entry with its facts and art, and each
# entry's episodes as one list of slots where a local file and an online
# episode are the same thing with a different source. Built from stored
# data only (franchise, mapping, links, watch facts, art); what is missing
# (the franchise itself, an entry's online episode list, its stills) is
# fetched in the background and the page is asked for again.

FORMAT_LABELS = {"TV": "TV", "TV_SHORT": "Short", "ONA": "ONA", "OVA": "OVA", "SPECIAL": "Special",
                 "MOVIE": "Movie", None: "Announced"}
# What AniList calls an entry, shown on the small tiles of the watch order
# (TODO 132). First match wins.
ORDER_NOTES = {"SUMMARY": "Recap", "SIDE_STORY": "Side story", "SPIN_OFF": "Spin-off",
               "ALTERNATIVE": "Other version", "PREQUEL": "Prequel"}
BELONGS = {"ALTERNATIVE", "SUMMARY", "SIDE_STORY", "PARENT"}
STORY_FORMATS = (("TV", "TV_SHORT", "ONA", "MOVIE", None), ("SPECIAL", "OVA"))


def franchise_root(entries):
    """The entry the main seasons start from and the page is named after:
    the first-aired TV/ONA entry (Bakemonogatari, though AniList calls the
    later Nekomonogatari its prequel), else the oldest entry."""
    return next((m for m in entries if m.get("format") in mapping.LINE_FORMATS[0] and m.get("format")),
                entries[0] if entries else None)


def _title_rest(m, roots):
    """What an entry's title adds to the franchise's: "Season 3 Part 2" for
    "Attack on Titan Season 3 Part 2"; "" when that is nothing worth
    showing ("Kaguya-sama: Love is War?", "Cyberpunk: Edgerunners 2");
    None when the title isn't the franchise's at all (Nisemonogatari)."""
    found = None
    for title in franchise._titles(m):
        for root in roots:
            if title.lower().startswith(root.lower()):
                rest = title[len(root):].strip(" :-–—~!?.,")
                if sum(ch.isalnum() for ch in rest) >= 3:
                    return rest
                found = ""
    return found


def entry_label(m, roots, season_no):
    """A short display label: what the title adds to the franchise's
    ("Season 3 Part 2", "The Golden City of the Scorching Sun"); a main
    season adding nothing is "Season N" by its place in the line; an entry
    with a title of its own keeps it (Nisemonogatari). Display only
    (rule 4): a miss is a longer label, never a wrong page."""
    rest = _title_rest(m, roots)
    if rest:
        return rest
    if rest == "" and season_no:
        return f"Season {season_no}"
    return (franchise._titles(m) or [FORMAT_LABELS.get(m.get("format"), "Extra")])[0]


def _local_banner(aid):
    """The hub's own copy of an AniList entry's banner (a matched folder's
    or a linked release's), so the show page shows the same picture as Home
    — upscaled when Settings → Sharper banners is on."""
    return _local_banners([aid]).get(aid)


def _local_banners(aids):
    """_local_banner for many entries, read in one go: a franchise page is
    rebuilt on every poll while it resolves, and a connection per entry
    costs seconds on Windows (TODO 305)."""
    aids = list(dict.fromkeys(aids))
    saved = {}
    if aids:
        with database.db() as c:
            for i in range(0, len(aids), 500):
                part = aids[i:i + 500]
                for aid, banner in c.execute("SELECT anilist_id, banner FROM shows_meta WHERE anilist_id IN (%s) "
                                             "AND banner IS NOT NULL" % ",".join("?" * len(part)), part):
                    saved.setdefault(aid, banner)
    out = {}
    for aid in aids:
        for name in ((saved[aid],) if aid in saved else ()) + (f"/img/stream-{aid}.banner.jpg",):
            if (config.POSTERS / name.rsplit("/", 1)[-1]).is_file():
                out[aid] = library.img_url(name)
                break
    return out


def _entry_facts(m, banners=None):
    """banners: _local_banners for the page's entries, when it has them."""
    t = m.get("title") or {}
    nxt = m.get("nextAiringEpisode") or {}
    return {"id": m["id"], "title": t.get("english") or t.get("romaji"), "romaji": t.get("romaji"),
            "format": m.get("format"), "format_label": FORMAT_LABELS.get(m.get("format"), m.get("format")),
            "status": m.get("status"), "episodes": m.get("episodes"),
            "aired": streaming.release_aired(m) if m.get("status") else 0,
            "next_airing": {"episode": nxt.get("episode"), "at": nxt.get("airingAt")} if nxt else None,
            "year": (m.get("startDate") or {}).get("year") or m.get("seasonYear"),
            "season": m.get("season"), "start_date": m.get("startDate"),  # additive: {year,month,day}, parts may be null
            "end_date": m.get("endDate"),  # additive, the same shape
            "score": m.get("averageScore"),
            "duration": m.get("duration"), "overview": anilist.strip_html(m.get("description")),
            "poster": (m.get("coverImage") or {}).get("extraLarge"),
            "banner": ((banners.get(m["id"]) if banners is not None else _local_banner(m["id"]))
                       if m.get("bannerImage") else None) or m.get("bannerImage"),
            "color": (m.get("coverImage") or {}).get("color")}  # additive (TODO 60): the accent


def _watch(src):
    return {k: src.get(k) for k in ("watched", "position", "duration", "last_played")}


def entry_slots(m, local, link, rows, art, online_ok, custom_subs=None, custom_ep_subs=None, prefer_online=False):
    """One entry's episodes, in order: a slot per episode number that is on
    disk (`local`: number → scanned episode), in the online episode list
    (`link`, once ani-cli linked the entry), or aired by AniList (until
    then: "stream:<id>:<n>" plays it and links on the way). A slot is
    {"number", "title", "thumb", "id" (what Play plays: the file if there
    is one, or the online id when prefer_online is set), "source"
    ("local"/"online"/None), "local", "online", watch facts}. It is watched
    when any of its sources is; position and duration come from the source
    played last."""
    mid = m["id"]
    online = {}
    if link:
        for token in link["episodes"]:
            online[streaming._stream_num(token)] = token
    elif online_ok:
        online = {n: str(n) for n in range(1, (streaming.release_aired(m) if m.get("status") else 0) + 1)}
    thumbs, titles = (art or {}).get("thumbs") or {}, (art or {}).get("titles") or {}
    slots = []
    for n in sorted(set(local) | set(online)):
        ep, token = local.get(n), online.get(n)
        sid = f"stream:{mid}:{token}" if token is not None else None
        r = rows.get(sid) if sid else None
        srcs = [x for x in (_watch(ep) if ep else None,
                            {"watched": bool(r[0]), "position": r[1], "duration": r[2], "last_played": r[3]}
                            if r else None) if x]
        last = max(srcs, key=lambda x: x.get("last_played") or "", default={})
        csubs = list((custom_subs or {}).get(str(n)) or ())
        if ep and custom_ep_subs and ep["id"] in custom_ep_subs:
            seen_ids = {c["id"] for c in csubs}
            csubs += [c for c in custom_ep_subs[ep["id"]] if c["id"] not in seen_ids]
        use_online = prefer_online and sid is not None
        slots.append({"number": n, "title": titles.get(str(n)), "thumb": thumbs.get(str(n)),
                      "id": sid if use_online else (ep["id"] if ep else sid),
                      "source": "online" if use_online else ("local" if ep else "online" if sid else None),
                      "local": {"id": ep["id"], "files": ep["files"], "show_id": ep.get("show_id"),
                                "season": ep.get("sea_key"), "folder": ep.get("folder"),
                                "season_label": ep.get("season_label")} if ep else None,
                      "online": {"id": sid, "token": token} if sid else None,
                      "watched": any(x.get("watched") for x in srcs),
                      "position": last.get("position") or 0, "duration": last.get("duration") or 0,
                      "last_played": last.get("last_played"),
                      # additive: the file's measured length (lengths.py)
                      **({"length": ep["length"]} if ep and ep.get("length") else {}),
                      # additive: attached custom subtitles (subtitles.py)
                      **({"custom_subs": csubs} if csubs else {})})
    return slots


def story_line(entries):
    """The main story: from the franchise's first season along AniList's
    sequel links, movies included, the earliest sequel first (a recap
    special only when nothing else follows). Unlike mapping.main_line,
    which numbers seasons, this keeps Sword Art Online's Ordinal Scale.
    An entry saying "my prequel is X" counts as X's sequel link too. A
    movie with a series version not yet on the line gives way to the
    series (Demon Slayer's Mugen Train), and the walk goes on from
    whichever of the two has a sequel."""
    by_id = {m["id"]: m for m in entries}
    seen = set()

    def after(cur):
        near = [(e["relationType"], by_id[e["node"]["id"]]) for e in mapping._edges(cur)
                if e["node"]["id"] in by_id and e["node"]["id"] not in seen]
        next_up = [m for rel, m in near if rel == "SEQUEL"]
        next_up += [m for m in entries if m["id"] not in seen and m not in next_up and any(
            e["relationType"] == "PREQUEL" and e["node"]["id"] == cur["id"] for e in mapping._edges(m))]
        for formats in STORY_FORMATS:
            group = [m for m in next_up if m.get("format") in formats]
            if group:
                return min(group, key=franchise._franchise_order)
        return next((m for rel, m in near if rel == "OTHER" and m.get("format") in STORY_FORMATS[0]
                     and franchise.numbered_season_of(cur, m)), None)

    def series_of(movie):
        ids = {e["node"]["id"] for e in mapping._edges(movie) if e["relationType"] == "ALTERNATIVE"}
        ids |= {m["id"] for m in entries if any(e["relationType"] == "ALTERNATIVE" and e["node"]["id"] == movie["id"]
                                                for e in mapping._edges(m))}
        return next((m for m in entries if m["id"] in ids and m["id"] not in seen and m.get("format") == "TV"), None)

    line, cur = [], franchise_root(entries)
    while cur:
        series = series_of(cur) if cur.get("format") == "MOVIE" else None
        seen.add(cur["id"])
        if series:
            seen.add(series["id"])
        line.append(series or cur)
        cur = (series and after(series)) or after(cur)
    return line


def watch_order(entries):
    """The show's watch order (TODO 132): the main story (`main`), each
    other entry right after the part of it AniList links it to, then what
    links to none of it, then spin-offs and other versions with pages of
    their own. AniList's links only: nothing here reads a title or guesses
    where a movie fits, and `note` is AniList's name for the relation."""
    if not entries:
        return []
    line = story_line(entries)
    place = {m["id"]: i for i, m in enumerate(line)}
    # What an entry is a version, recap or side story of says more than what
    # follows it: Mugen Train's TV cut is Entertainment District's prequel,
    # but it belongs beside the movie it re-tells.
    close, links = {}, {}  # entry id -> entries linked to it, either way
    for m in entries:
        for e in mapping._edges(m):
            nid = (e.get("node") or {}).get("id")
            for table in (close, links) if e.get("relationType") in BELONGS else (links,):
                table.setdefault(nid, set()).add(m["id"])
                table.setdefault(m["id"], set()).add(nid)
    # Nearest to the main story first: Fate/Zero links to its Season 2 only.
    todo = [m["id"] for m in entries if m["id"] not in place]
    while True:
        found = {}
        for i in todo:
            spots = [place[o] for o in close.get(i, ()) if o in place] or [place[o] for o in links.get(i, ()) if o in place]
            if spots:
                found[i] = max(spots)
        if not found:
            break
        place.update(found)
        todo = [i for i in todo if i not in found]
    ids = {m["id"] for m in entries}
    main = {m["id"] for m in line}
    notes, linked = {}, {}
    for m in entries:
        for e in mapping._edges(m):
            node, rel = e.get("node") or {}, e.get("relationType")
            if node.get("type") == "ANIME" and rel in ("SPIN_OFF", "ALTERNATIVE") and node.get("id") not in ids \
                    and node.get("format") in franchise.FRANCHISE_FORMATS:
                linked.setdefault(node["id"], node)
            if rel in ORDER_NOTES:
                notes.setdefault(node.get("id"), set()).add(rel)
    def key(m):
        spot = place.get(m["id"], len(line) if m["id"] in ids else len(line) + 1)
        return (spot, m["id"] not in main, franchise._franchise_order(m))
    def row(m):
        said = notes.get(m["id"], ())
        return {"id": m["id"], "title": (franchise._titles(m) or [None])[0],
                "format_label": FORMAT_LABELS.get(m.get("format"), m.get("format")),
                "year": (m.get("startDate") or {}).get("year"), "status": m.get("status"),
                "poster": (m.get("coverImage") or {}).get("extraLarge"), "main": m["id"] in main,
                "note": None if m["id"] in main else next((v for k, v in ORDER_NOTES.items() if k in said), None),
                "on_page": m["id"] in ids}
    return [row(m) for m in sorted([*entries, *linked.values()], key=key)]


def franchise_page(entries, scan, links, rows, arts, online_ok=True, missed=frozenset(), rewatches=None, custom_subs=None, source_prefs=None):
    """The page model (pure): `entries` in page order (franchise_of), `scan`
    after merge_db (season ranges, watch facts), `links` media id → ani-cli
    link, `rows` "stream:" id → (watched, position, duration,
    last_played), `arts` media id → stills/titles, `online_ok` ani-cli is
    there, `missed` entries ani-cli has no match for. Returns {"title",
    "poster", "banner", "entries": [facts + "group" ("main" seasons /
    "extra"), "label", "season", "slots", "online", "rewatch"], "other_local":
    [{"show_id", "season", "label", "episodes"}]: files of the
    franchise's folders that are no entry, never hidden; "order":
    watch_order}."""
    ids = {m["id"] for m in entries}
    root = franchise_root(entries)
    line = [m["id"] for m in mapping.main_line(root["id"], entries)] if root else []
    roots = franchise._titles(root) if root else []
    local, other = {}, []
    for s in scan:
        units = mapping.release_units(s)
        mine = [u for u in units if u["media_id"] in ids]
        if not mine and (s.get("meta") or {}).get("anilist_id") not in ids:
            continue
        for u in mine:
            held = local.setdefault(u["media_id"], {})
            for ep, n in u["eps"]:
                if streaming.disk_ep(ep):
                    held.setdefault(n, dict(ep, show_id=s["id"], folder=s["title"],
                                            sea_key=f"{ep['season']}|{ep['season_label']}"))
        mapped = {ep["id"] for u in units for ep, _ in u["eps"]}
        for sea in s["seasons"]:
            loose = [dict(ep, **_watch(ep)) for ep in sea["episodes"] if streaming.disk_ep(ep) and ep["id"] not in mapped]
            if loose:
                other.append({"show_id": s["id"], "season": mapping.season_key(sea), "label": sea["label"],
                              "folder": s["title"], "episodes": loose})
    ep_csubs = {ep["id"]: ep["custom_subs"] for s in scan for sea in s["seasons"] for ep in sea["episodes"] if ep.get("custom_subs")}
    banners = _local_banners([m["id"] for m in list(entries) + ([root] if root else []) if m.get("bannerImage")])
    out = []
    for m in entries:
        no = line.index(m["id"]) + 1 if m["id"] in line else None
        mid = m["id"]
        reachable = online_ok and mid not in missed
        avail = bool(links.get(mid)) or reachable
        prefer_online = (source_prefs or {}).get(mid) == "online" and avail
        rw = (rewatches or {}).get(f"aid:{mid}")
        out.append(dict(_entry_facts(m, banners), group="main" if no else "extra", season=no,
                        label=entry_label(m, roots, no),
                        online={"linked": mid in links, "available": avail,
                                "mode": (links.get(mid) or {}).get("mode"),
                                # additive (TODO 324): per-entry playback source preference
                                "source": "online" if prefer_online else "local"},
                        rewatch={"started_at": rw["started_at"], "done": rw["done"]} if rw else None,
                        slots=entry_slots(m, local.get(mid, {}), links.get(mid), rows, arts.get(mid), reachable,
                                          (custom_subs or {}).get(mid), ep_csubs, prefer_online=prefer_online)))
    # Seasons named on their own (Monogatari: Nisemonogatari, Owarimonogatari)
    # leave the first one its own name too, not "Season 1".
    main = [(e, m) for e, m in zip(out, entries) if e["group"] == "main"]
    if len(main) == 1:
        # Nothing to number it against (or the franchise is still being
        # found: a "Season 2" opened from search must not read "Season 1").
        main[0][0]["label"] = (franchise._titles(main[0][1]) or [main[0][0]["label"]])[0]
    elif len(main) > 1 and all(_title_rest(m, roots) is None for _, m in main[1:]):
        main[0][0]["label"] = franchise._titles(main[0][1])[0]
    facts = _entry_facts(root, banners) if root else {}
    return {"title": facts.get("title"), "poster": facts.get("poster"), "banner": facts.get("banner"),
            "entries": out, "other_local": other, "order": watch_order(entries)}  # order: additive (TODO 132)


_building = set()
_jobs_lock = threading.Lock()  # one check-and-claim for _building and _freshening
# Franchises whose last build failed (AniList unreachable): id -> (time,
# reason). For BUILD_RETRY seconds the page answers "unavailable" instead of
# "building" forever, so the UI can fall back to the folder's show page
# (TODO 57); opening it after that tries AniList again.
_build_failed = {}
BUILD_RETRY = 60


def franchise_build_async(mid):
    """Build and store a franchise nobody has opened yet (a search result),
    in the background; the page asks again until it is there."""
    with _jobs_lock:
        if mid in _building or time.time() - _build_failed.get(mid, (0, None))[0] < BUILD_RETRY:
            return
        _building.add(mid)

    def run():
        try:
            entries = franchise.build_franchise(mid, franchise.media_entry, franchise.prefetch_media)  # paced by _anilist_slot
            if entries:
                franchise.store_franchise(entries)
            _build_failed.pop(mid, None)
        except Exception as e:
            util.log("building franchise of %s failed: %s" % (mid, e))
            _build_failed[mid] = (time.time(), anilist.friendly_error(e))
        finally:
            _building.discard(mid)

    threading.Thread(target=run, daemon=True).start()


def entry_watched(mid, watched, numbers=None):
    """The franchise page's watched marks: every source of the entry's
    slots (`numbers`, or all) flips at once — a slot is one episode, file
    or online. Marking watched then publishes the entry's progress like a
    bulk mark (Decision 27: a click is the user acting), with the same fit
    rule; unwatching stays local. During an active rewatch run, marks update
    that run's progress without erasing original watched facts."""
    page = franchise_view(mid, background=False)
    entry = next((e for e in page["entries"] if e["id"] == mid), None)
    if not entry:
        return {"error": "unknown entry"}
    pick = set(numbers) if numbers is not None else None
    slots = [x for x in entry["slots"] if pick is None or x["number"] in pick]
    ids = [src["id"] for x in slots for src in (x["local"], x["online"]) if src]
    ref = f"aid:{mid}"
    rw = progress.rewatch_get(ref)
    if rw and (pick is not None or watched):
        with database.db() as c:
            c.executemany("UPDATE episodes SET position=0 WHERE id=?", [(i,) for i in ids])
        updated = progress.rewatch_mark(ref, [x["number"] for x in slots], bool(watched))
        synced = None
        if watched:
            eps = [{"id": x["id"], "number": x["number"], "watched": True}
                   for x in entry["slots"] if isinstance(x["number"], int) and x["number"] >= 1]
            show = {"seasons": [{"episodes": eps, "releases": [
                {"id": mid, "first_ep": 1, "last_ep": None, "offset": 0, "total": entry["episodes"]}]}]}
            try:
                synced = progress.anilist_track_show(show, manual=True)
            except Exception as e:
                util.log("entry sync failed: %s" % e)
            playable = [x["number"] for x in entry["slots"]
                        if x.get("local") or (x.get("online") and entry["online"]["available"])]
            nums_all = playable or [x["number"] for x in entry["slots"]]
            if updated and nums_all and all(n in set(updated["done"]) for n in nums_all):
                progress.rewatch_end(ref)
                updated = None
        return {"ok": True, "episodes": len(slots), "ids": ids, "watched": bool(watched),
                "synced": synced, "rewatch": updated}
    if rw and not watched:
        progress.rewatch_end(ref)
    with database.db() as c:
        # any mark drops the stop point: watched means done, unwatched starts over (Elias, 2026-10-24, 2026-11-06)
        c.executemany("INSERT INTO episodes(id,watched) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET watched=excluded.watched, position=0",
                      [(i, int(bool(watched))) for i in ids])
    synced = None
    if watched:
        done = {x["number"] for x in slots}
        eps = [{"id": x["id"], "number": x["number"], "watched": x["watched"] or x["number"] in done}
               for x in entry["slots"] if isinstance(x["number"], int) and x["number"] >= 1]
        show = {"seasons": [{"episodes": eps, "releases": [
            {"id": mid, "first_ep": 1, "last_ep": None, "offset": 0, "total": entry["episodes"]}]}]}
        try:
            # `only`, as the folder page's marks: an entry the user set to
            # Rewatching on AniList gets the episode marked, not the first
            # run's finale (Decision 107).
            synced = progress.anilist_track_show(show, manual=True, only={x["id"] for x in slots})
        except Exception as e:
            util.log("entry sync failed: %s" % e)
    return {"ok": True, "episodes": len(slots), "ids": ids, "watched": bool(watched), "synced": synced}


_PREMATURE = """FROM stream_links WHERE COALESCE(matched_by, 'auto') = 'auto' AND media_id IN
                 (SELECT id FROM media WHERE json_extract(data, '$.status') = 'NOT_YET_RELEASED')"""


def drop_premature_links(force=False):
    """An automatic ani-cli link for an entry that hasn't aired is another
    show's episodes (older versions made them: the announced "Chainsaw Man:
    Shikaku-hen" played Chainsaw Man's season 1): drop them. Links the user
    chose stay. Looks before it deletes: the franchise page asks every
    1.5 s while it resolves, and a read takes no write lock (TODO 61)."""
    with database.db() as c:
        if force or c.execute("SELECT 1 " + _PREMATURE + " LIMIT 1").fetchone():
            c.execute("DELETE " + _PREMATURE)


_freshening = set()
_freshen_failed = {}  # media_id -> unix ts; stops frLoad's 400ms poll from re-spawning a failing refresh
_freshen_error = {}  # media_id -> (unix ts, what went wrong): the show page says it (TODO 323)
FRESHEN_RETRY = 60
_OFFLINE = ("connection error", "curl exit", "name resolution", "could not resolve", "timed out", "unreachable")


BEHIND_TTL = 30 * 60  # a list missing an aired episode: the site may have it by now


def list_stale(m, link):
    """Is the online episode list due to be asked again? After 6 h, or
    after 30 min while AniList says more episodes are out than it holds
    (asked right as one aired, the site often hasn't got it yet)."""
    behind = bool(m) and streaming.release_aired(m) > len(link["episodes"])
    return time.time() - link["episodes_ts"] > (BEHIND_TTL if behind else anicli.STREAM_EPISODES_TTL)


def vpn_held(m, link):
    """The online episode list is due, AniList says more episodes are out
    than it holds, and the VPN rule keeps the hub from asking (Decision 49:
    nothing reaches the site before a click): the page says so and offers a
    Check now click instead of staying quietly behind (TODO 183)."""
    if not link or settings.site_ok() or not anicli.anicli_path():
        return False
    return streaming.release_aired(m) > len(link["episodes"]) and list_stale(m, link)


def _failed_why(err):
    """A failed episode-list load in a few words for the show page."""
    msg = str(err).strip()
    if any(w in msg.lower() for w in _OFFLINE):
        return "The site didn't answer. Check your connection."
    msg = msg.split("\n")[0].removeprefix("ani-cli: ").strip()
    return (msg[:117] + "…") if len(msg) > 120 else msg or "Loading them failed."


def list_failed(m, link):
    """Why the last background load of the online episode list failed, while
    AniList says more episodes are out than it holds and no load has worked
    since (TODO 323: a failed load was silent, the new episode just missing).
    None otherwise."""
    if not link or not m:
        return None
    err = _freshen_error.get(m["id"])
    if not err or err[0] <= (link.get("episodes_ts") or 0):
        return None
    return err[1] if streaming.release_aired(m) > len(link["episodes"]) else None


def stream_freshen_async(media_id):
    """Ask ani-cli again for an entry's online episodes once its list is
    stale (airing entries gain episodes), in the background."""
    if not anicli.anicli_path() or not settings.site_ok():
        return
    with _jobs_lock:
        if media_id in _freshening or time.time() - _freshen_failed.get(media_id, 0) < FRESHEN_RETRY:
            return
        _freshening.add(media_id)

    def run():
        try:
            r = streaming.stream_refresh(media_id)
            if isinstance(r, dict) and r.get("error"):
                _freshen_failed[media_id] = time.time()
                _freshen_error[media_id] = (time.time(), _failed_why(r["error"]))
            else:
                _freshen_failed.pop(media_id, None)
                _freshen_error.pop(media_id, None)
        except Exception as e:
            util.log("refreshing %s failed: %s" % (media_id, e))
            _freshen_failed[media_id] = time.time()
            _freshen_error[media_id] = (time.time(), _failed_why(e))
        finally:
            _freshening.discard(media_id)

    threading.Thread(target=run, daemon=True).start()


def prepare_next_slot(page, mid):
    """Get the entry's next episode ready when it would play online."""
    e = next((x for x in page["entries"] if x["id"] == mid), None)
    if not e:
        return
    rw = e.get("rewatch")
    if rw:
        done = set(rw.get("done") or ())
        x = next((x for x in e["slots"] if x["number"] not in done), None)
    else:
        x = next((x for x in e["slots"] if not x["watched"]), None)
    if x and x["online"] and (not x["local"] or x.get("source") == "online"):
        streaming.prepare_page(x["online"]["id"])


def _sharpen_first(page, mid):
    """The opened page's banner is upscaled next (Settings → Sharper
    banners). An entry without a banner of its own shows the page's."""
    sel = next((e for e in page["entries"] if e["id"] == mid), None)
    banner = (sel and sel.get("banner")) or page.get("banner")
    if not banner:
        return
    if banner.startswith("/img/"):
        upscale.prioritize(config.POSTERS / banner.partition("?")[0].rsplit("/", 1)[-1])
        return
    # Still AniList's own link: saved under the entry it belongs to, where
    # _local_banners finds it from then on.
    owner = sel if sel and sel.get("banner") else next((e for e in page["entries"] if e.get("banner") == banner), None)
    if owner:
        upscale.prioritize(config.POSTERS / f"stream-{owner['id']}.banner.jpg", banner)


def franchise_view(mid, background=True, peek=False):
    """GET /api/franchise?id=<entry>: the page holding this entry, with it
    selected. Never waits on the network: a franchise not built yet comes
    back as the entry alone with "building" (stored facts, when there are
    any), and the selected entry's online episode list and stills are
    fetched in the background ("resolving"). An entry with nothing stored
    whose build just failed comes back "unavailable" (the reason).
    `peek`: the same answer, but nothing is started (a hover prefetch)."""
    fr = franchise.franchise_of(mid)
    if fr:
        fid, entries = fr
    else:
        if background and not peek:
            franchise_build_async(mid)
        with database.db() as c:
            row = c.execute("SELECT data FROM media WHERE id=?", (mid,)).fetchone()
        fid, entries = None, [json.loads(row[0])] if row else []
    building = fr is None
    scan = library.scan_library()
    library.merge_db(scan)
    drop_premature_links()
    links = {link["media_id"]: link for link in streaming.stream_links_all()}
    ids = [m["id"] for m in entries]
    arts = mapping.entry_art_all(ids)
    online_ok = bool(anicli.anicli_path())
    page = franchise_page(entries, scan, links, streaming._stream_rows(), arts, online_ok,
                          streaming.stream_missed_ids(), progress.rewatches_all(),
                          subtitles.summary_for_entries(ids), streaming.source_pref_map())
    if not background:
        return dict(page, id=fid, selected=mid)
    sel = next((m for m in entries if m["id"] == mid), None)
    if peek:
        pass
    elif sel and mid not in links and sel.get("status") != "NOT_YET_RELEASED":
        streaming.stream_resolve_async(mid)
    elif mid in links and list_stale(sel, links[mid]):
        stream_freshen_async(mid)
    if mid in links and not peek:
        prepare_next_slot(page, mid)
    if entries and mid not in arts and not peek:
        threading.Thread(target=mapping.refresh_entry_art, kwargs={"ids": {mid}}, daemon=True).start()
    if not peek:
        _sharpen_first(page, mid)
    failed = _build_failed.get(mid) if building and not entries and mid not in _building else None
    return dict(page, id=fid, selected=mid, building=building or mid in _building,
                vpn_held=[mid] if sel and vpn_held(sel, links.get(mid)) else [],
                # additive (TODO 323): [{id, error}] when the last load of the list failed
                list_failed=[{"id": mid, "error": why}] if (why := list_failed(sel, links.get(mid))) else [],
                resolving=sorted(i for i in ids if i in streaming._resolving or i in _freshening), stream_ready=online_ok,
                unavailable=failed[1] if failed else None)
