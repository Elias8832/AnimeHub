"""Show metadata: matching folders to AniList, posters, episode thumbnails."""

import contextlib
import hashlib
import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from . import anilist, database, franchise, library, mapping, pages, settings, system, titles, upscale, util
from .config import config


EPISODE_META_TTL = 12 * 3600
# Metadata-fetch visibility (Elias, laptop-era finding): the UI must show
# what the background pass is doing — a guessing game between "not found"
# and "still loading" is not acceptable. pending/current/phase feed
# /api/library's meta_pending payload.
# matching: the shows this pass is still matching to AniList (TODO 222): not
# "Needs a look" yet, only once the pass couldn't place them.
_meta_status = {"running": False, "pending": 0, "total": 0, "current": None, "phase": None, "matching": []}


# One change to overrides.json at a time: read, change, write.
_overrides_lock = threading.Lock()


def load_overrides():
    f = config.DATA / "overrides.json"
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            util.log_once("overrides.json can't be read, your own matches don't count: %r" % e)
            return {}
    return {}


def _save_overrides(overrides):
    """Atomic: a torn file reads as {} and the next pin would write that
    over every manual match."""
    f = config.DATA / "overrides.json"
    tmp = f.with_name(f".overrides.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(overrides, indent=1), encoding="utf-8")
        system.replace(tmp, f)
    finally:
        tmp.unlink(missing_ok=True)


def fetch_media_full(id=None, search=None):
    key = f"media:v1:{'id:' + str(id) if id is not None else 'search:' + (search or '').lower()}"
    cached = database.cache_get(key, EPISODE_META_TTL)
    if cached is not None:
        return cached.get("media")
    if id is not None:
        payload = {"query": anilist.MEDIA_QUERY_ID, "variables": {"id": id}}
    else:
        payload = {"query": anilist.MEDIA_QUERY_SEARCH, "variables": {"search": search}}
    try:
        data = anilist.anilist_request(payload)
    except HTTPError as e:
        if e.code == 404:  # AniList signals "no match" with 404, not null data
            database.cache_put(key, {"media": None})
            return None
        raise
    media = (data.get("data") or {}).get("Media")
    database.cache_put(key, {"media": media})
    return media


def parse_seps(seps):
    """Parse streamingEpisodes without downloading: thumbs keyed by episode
    number (raw CDN urls) plus cleaned titles, both {str(n): value}."""
    thumbs, titles = {}, {}
    pos = 0
    for e in seps or []:
        pos += 1
        raw = anilist.strip_html(e.get("title") or "")
        m = library.SEP_NUM_RE.match(raw)
        n = int(m.group(1)) if m else pos
        if n >= 1 and str(n) not in titles:
            titles[str(n)] = raw.split(" - ", 1)[-1] or None
        url = e.get("thumbnail")
        if not url or n < 1 or str(n) in thumbs:
            continue
        thumbs[str(n)] = url
    return {"thumbs": thumbs or None, "titles": titles or None}


def commit_thumbs(anilist_id, parsed, prefix=""):
    """Download parsed thumbnail urls into EPIMGS in parallel; returns {int(n): "/epimg/..."}.
    `prefix` keeps a second source's files apart from AniList's."""
    items = list((parsed["thumbs"] or {}).items())
    if not items:
        return {}

    def fetch_one(kv):
        k, url = kv
        # The url is part of the name: a corrected listing must not reuse
        # the picture an earlier, wrong one left under the same number.
        fname = f"{prefix}{anilist_id}.{k}.{hashlib.sha1(url.encode()).hexdigest()[:8]}.jpg"
        dest = config.EPIMGS / fname
        if (dest.exists() and dest.stat().st_size) or download(url, dest):
            return int(k), f"/epimg/{fname}"
        return None

    if len(items) <= 2:
        results = (fetch_one(kv) for kv in items)
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
            results = pool.map(fetch_one, items)
    return dict(r for r in results if r)


def episode_thumbs_meta(anilist_id, seps):
    """Download per-episode thumbnails from AniList streamingEpisodes.
    Returns {"thumbs": {str(n): "/epimg/..."}, "titles": {str(n): ...}} (None values when empty)."""
    parsed = parse_seps(seps)
    if not parsed["thumbs"]:
        return {"thumbs": None, "titles": parsed["titles"]}
    got = commit_thumbs(anilist_id, parsed)
    thumbs = {str(n): u for n, u in got.items()}
    titles = parsed["titles"]
    return {"thumbs": thumbs or None, "titles": titles}


def media_episode_art(media):
    """Use only this entry's episode listing; mismatched franchise feeds use banners."""
    seps = media.get("streamingEpisodes") or []
    count = media.get("episodes")
    if count and len(seps) > count:
        return {"thumbs": None, "titles": None}
    return episode_thumbs_meta(media["id"], seps)

def fetch_media_candidates(title, fresh=False):
    """A bounded title search over the AniList catalog, cached. fresh=True
    skips the cache (the To match tab's per-show refresh, TODO 12b)."""
    query = re.sub(r"\s*\([^)]*\)", "", title).strip()
    query = re.sub(r"(\d+)(?:st|nd|rd|th)\s+Season", r"Season \1", query, flags=re.I)
    if not query:
        return []
    key = "media-candidates:v1:" + query.lower()
    cached = None if fresh else database.cache_get(key, EPISODE_META_TTL)
    if cached is not None:
        return cached
    data = anilist.anilist_request({"query": anilist.MEDIA_QUERY_CANDIDATES, "variables": {"search": query}})
    candidates = ((data.get("data") or {}).get("Page") or {}).get("media") or []
    database.cache_put(key, candidates)
    return candidates


def typo_edits(word, text):
    """Fewest letter changes (a swap of two neighbours counts as one) that
    make `word` appear somewhere in `text`."""
    n = len(text)
    prev2, prev = None, [0] * (n + 1)
    for i in range(1, len(word) + 1):
        cur = [i] + [0] * n
        for j in range(1, n + 1):
            same = word[i - 1] == text[j - 1]
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (0 if same else 1))
            if prev2 and i > 1 and j > 1 and word[i - 1] == text[j - 2] and word[i - 2] == text[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return min(prev)


def typo_score(query, text, shortest=4):
    """How far `query` is from `text`, word by word: None when a word is too
    far off (words under `shortest` letters must be exact, up to 7 letters
    may have one slip, longer ones two). Lower is closer."""
    text = _fold(text)
    total = 0
    for w in _fold(query).split():
        if w in text:
            continue
        d = typo_edits(w, text) if len(w) >= shortest else 99
        if d > (1 if len(w) < 8 else 2):
            return None
        total += d
    return total


_fold = titles.fold


def _typo_variants(query, cap=40):
    """Spellings AniList's exact word search might know when `query` has a
    typo: a word left out, two letters swapped, a word cut short (AniList
    finishes the last word only after another word), a letter too many, a
    missing or wrong vowel. Most likely first."""
    words = _fold(query).split()
    out = []

    def add(ws):
        v = " ".join(w for w in ws if w)
        if v and v != " ".join(words) and v not in out:
            out.append(v)

    def each(make):
        for i, w in enumerate(words):
            if len(w) >= 3:
                for nw in make(i, w):
                    add(words[:i] + [nw] + words[i + 1:])

    if len(words) > 1:
        for i in range(len(words)):
            add(words[:i] + words[i + 1:])
    each(lambda i, w: [w[:k] + w[k + 1] + w[k] + w[k + 2:] for k in range(len(w) - 1) if w[k] != w[k + 1]])
    each(lambda i, w: [w[:k] for k in range(len(w) - 1, 1, -1)] if i > 0 else [])
    each(lambda i, w: [w[:k] + w[k + 1:] for k in range(len(w))])
    each(lambda i, w: [w[:k] + c + w[k:] for k in range(1, len(w) + 1) for c in "aeiou"])
    each(lambda i, w: [w[:k] + c + w[k + 1:] for k in range(len(w)) if w[k] in "aeiouy" for c in "aeiou" if c != w[k]])
    return out[:cap]


def fuzzy_media_candidates(title):
    """The search box's second try when AniList found nothing: AniList only
    matches exact words, so one typo ("freiren", "one pice") empties the
    list. Ask for a few likely spellings in one request, keep the shows whose
    titles are within a letter or two of what was typed, closest first, and
    fetch those in full. Cached like the plain search."""
    query = re.sub(r"\s*\([^)]*\)", "", title).strip()
    variants = _typo_variants(query)
    if not variants:
        return []
    key = "media-candidates-typo:v2:" + _fold(query)
    cached = database.cache_get(key, EPISODE_META_TTL)
    if cached is not None:
        return cached
    light = "".join('v%d:Page(perPage:5){media(search:%s,type:ANIME){id title{romaji english} synonyms}}' % (i, json.dumps(v))
                    for i, v in enumerate(variants))
    data = anilist.anilist_request({"query": "query{" + light + "}"}).get("data") or {}
    best = {}
    for i in range(len(variants)):
        for rank, m in enumerate((data.get("v%d" % i) or {}).get("media") or []):
            # Three-letter words may slip here too: AniList already narrowed
            # the shows down. A hit on a main title beats one on a synonym.
            t = m.get("title") or {}
            names = [(t.get("romaji"), 0), (t.get("english"), 0)] + [(n, 0.5) for n in m.get("synonyms") or []]
            scores = [s + extra for s, extra in ((typo_score(query, n, 3), extra) for n, extra in names if n) if s is not None]
            if scores and m.get("id"):
                k = (min(scores), i, rank)
                if m["id"] not in best or k < best[m["id"]]:
                    best[m["id"]] = k
    ids = sorted(best, key=best.get)[:10]
    found = []
    if ids:
        full = anilist.anilist_request({"query": "query($ids:[Int]){Page(perPage:10){media(id_in:$ids,type:ANIME){" + anilist.MEDIA_FIELDS + "}}}",
                                        "variables": {"ids": ids}})
        got = {m["id"]: m for m in ((full.get("data") or {}).get("Page") or {}).get("media") or [] if m.get("id")}
        found = [got[i] for i in ids if i in got]
    database.cache_put(key, found)
    return found


def _title_hits(title):
    query = re.sub(r"\s*\([^)]*\)", "", title).strip()
    if len(titles.fold(query)) < 3:
        return None  # one or two letters: AniList's own ranking does better
    return titles.search(query, 30)


def _card_key(mid):
    return "media-card:v1:%d" % mid


def instant_media_candidates(title):
    """The search box's first answer (Decision 68), straight from the local
    title list, no AniList: shows AniList filled in before come whole, the
    rest as stand-ins ("stub") with the list's title, format and year. Each
    says how far it is from what was typed ("slips"; under 0: the very title,
    in any language). None while the list isn't here yet."""
    hits = _title_hits(title)
    if hits is None:
        return None
    stored, now = database.cache_get_ts_many(_card_key(row[0]) for row, _ in hits), time.time()
    cards = []
    for row, score in hits:
        got = stored.get(_card_key(row[0]))
        card = got[0] if got and now - got[1] < EPISODE_META_TTL else titles.card(row)
        cards.append((score, {**card, "slips": score}))
    gap = next((c for _, c in cards if c.get("stub")), None)
    if not gap:  # searched before: the same order as the second answer, which the page then never asks for
        return [c for _, c in sorted(cards, key=lambda x: (x[0], -(x[1].get("popularity") or 0)))][:10]
    out = [c for _, c in cards[:10]]
    if gap not in out:
        out[-1] = gap  # a stand-in on the page is what makes it ask AniList for the rest
    return out


def local_media_candidates(title):
    """The search box's second answer: the same hits with AniList's details
    (one `id_in` request for the ones not filled in before), fewest slips
    first, then the best-known show. None while the list isn't here yet;
    [] when nothing is close."""
    hits = _title_hits(title)
    if not hits:
        return hits
    score = {row[0]: sc for row, sc in hits}
    # One connection for every card (a connection per key costs seconds on Windows).
    stored, now = database.cache_get_ts_many(_card_key(mid) for mid in score), time.time()
    cards = {}
    for mid in score:
        got = stored.get(_card_key(mid))
        cards[mid] = got[0] if got and now - got[1] < EPISODE_META_TTL else None
    missing = [mid for mid, c in cards.items() if c is None]
    if missing:
        data = anilist.anilist_request({"query": "query($ids:[Int]){Page(perPage:50){media(id_in:$ids,type:ANIME){"
                                                 + anilist.MEDIA_FIELDS + "}}}", "variables": {"ids": missing}})
        for m in ((data.get("data") or {}).get("Page") or {}).get("media") or []:
            if m.get("id") in cards:
                cards[m["id"]] = m
                database.cache_put(_card_key(m["id"]), m)
    found = [{**c, "slips": score[mid]} for mid, c in cards.items() if c]
    found.sort(key=lambda m: (m["slips"], -(m.get("popularity") or 0)))
    return found[:10]


# What a "Season N" folder can be: mapping.LINE_FORMATS' first group (a
# copy: mapping imports this module).
SEASON_FORMATS = ("TV", "TV_SHORT", "ONA", None)


def sequel_id(media_id):
    """The next season after a release: its SEQUEL that is a TV/ONA entry,
    stepping through a movie or OVA in between (Made in Abyss S1 → Dawn of
    the Deep Soul → S2), as mapping.main_line does. None when there is none."""
    mid = media_id
    for _ in range(3):
        m = fetch_media_full(id=mid)
        if not m:
            return None
        sequels = [e for e in (m.get("relations") or {}).get("edges") or []
                   if e.get("relationType") == "SEQUEL" and (e.get("node") or {}).get("id")]
        hit = next((e for e in sequels if e["node"].get("format") in SEASON_FORMATS), None)
        if hit:
            return hit["node"]["id"]
        if not sequels:
            return None
        mid = sequels[0]["node"]["id"]
    return None


# Largest picture fetched (upscaled banners are ~3 MB; AniList's are far
# smaller): a bigger answer is dropped without reading it all.
IMAGE_MAX = 25 * 1024 * 1024


def _fetch_image(url):
    """The picture behind `url`, or None. Only real images (jpg/png/gif/
    webp): a poisoned or spoofed source must never be able to drop
    arbitrary bytes into POSTERS."""
    if not url:
        return None
    try:
        req = Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) anime-hub/1.0"})
        with urlopen(req, timeout=30) as r:
            try:
                size = int(r.headers.get("Content-Length") or 0)
            except (TypeError, ValueError, AttributeError):
                size = 0
            if size > IMAGE_MAX:
                return None
            body = r.read(IMAGE_MAX + 1)
    except Exception:
        return None
    if body and len(body) > IMAGE_MAX:
        return None  # a picture this big is not artwork; never hold more
    if not body or (body[:3] != b"\xff\xd8\xff" and body[:4] not in (b"\x89PNG", b"GIF8", b"RIFF")):
        return None
    return body


def _write_image(dest, body):
    temporary = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(body)
        system.replace(temporary, dest)
        return True
    except Exception:
        return False
    finally:
        temporary.unlink(missing_ok=True)


def download(url, dest):
    body = _fetch_image(url)
    return bool(body) and _write_image(Path(dest), body)


def _art_source(name, url=None):
    with database.db() as c:
        if url is None:
            row = c.execute("SELECT url FROM art_sources WHERE file=?", (name,)).fetchone()
            return row[0] if row else None
        c.execute("INSERT INTO art_sources(file,url) VALUES(?,?) ON CONFLICT(file) DO UPDATE SET url=excluded.url",
                  (name, url))
    return url


def save_art(url, dest):
    """Keep `dest` on AniList's current picture (TODO 179). AniList gives a
    replaced banner or cover a new link, so the link it came from is
    remembered: the same link costs nothing, a new one fetches the picture
    again. A banner fetched again with the same picture keeps its upscale
    (Settings → Sharper banners); a new one drops the old original and is
    upscaled afresh. True when `dest` holds a picture afterwards."""
    dest = Path(dest)
    if not url:
        return False
    if dest.is_file() and _art_source(dest.name) == url:
        return True
    body = _fetch_image(url)
    if not body:
        return dest.is_file()  # AniList unreachable: the saved picture stays
    banner = dest.name.endswith(".banner.jpg")
    orig = upscale.original_of(dest) if banner else None
    held = orig if orig and orig.is_file() else dest
    try:
        same = held.is_file() and held.read_bytes() == body
    except OSError:
        same = False
    if not same:
        # An existing banner waits for an upscale in progress: else that run
        # would put its upscale of the old picture over the new one when it
        # ends. A brand-new file can't be on the GPU yet, so save it at once.
        need_lock = banner and (dest.exists() or (orig and orig.exists()))
        with upscale._run_lock if need_lock else contextlib.nullcontext():
            if not _write_image(dest, body):
                return dest.is_file()
            if orig:
                try:  # Windows: a picture being served can't be removed yet
                    orig.unlink(missing_ok=True)
                except OSError:
                    pass
                upscale.replaced(dest)
    _art_source(dest.name, url)
    if banner:
        upscale.queue_banner(dest)
    return True


ART_QUERY = ("query($ids:[Int]){Page(perPage:50){media(id_in:$ids,type:ANIME){"
             "id popularity bannerImage coverImage{extraLarge}}}}")


def refresh_art():
    """Matched shows and linked releases check their poster and banner
    against AniList (TODO 179): one request per 50 entries, and a picture
    is fetched again only when AniList's link for it changed."""
    with database.db() as c:
        shows = c.execute("SELECT show_id, anilist_id, banner FROM shows_meta WHERE anilist_id IS NOT NULL").fetchall()
        links = c.execute("SELECT media_id, meta FROM stream_links").fetchall()
    wanted = {}
    for show_id, aid, banner in shows:
        wanted.setdefault(aid, []).append(("show", show_id, banner))
    for mid, meta in links:
        try:
            meta = json.loads(meta or "{}")
        except ValueError:
            continue
        if (meta.get("poster") or "").startswith("/img/"):  # art=True: saved here
            wanted.setdefault(mid, []).append(("link", mid, meta))
    ids = sorted(wanted)
    for i in range(0, len(ids), 50):
        data = anilist.anilist_request({"query": ART_QUERY, "variables": {"ids": ids[i:i + 50]}})
        for m in ((data.get("data") or {}).get("Page") or {}).get("media") or []:
            pop = m.get("popularity")
            for kind, key, held in wanted.get(m.get("id"), ()):
                name = str(key) if kind == "show" else f"stream-{key}"
                save_art((m.get("coverImage") or {}).get("extraLarge"), config.POSTERS / f"{name}.jpg")
                bname = f"{name}.banner.jpg"
                new_banner = save_art(m.get("bannerImage"), config.POSTERS / bname)
                if kind == "show":
                    if new_banner and not held:
                        with database.db() as c:  # AniList added a banner the show had none of
                            c.execute("UPDATE shows_meta SET banner=?, popularity=COALESCE(?, popularity) WHERE show_id=?",
                                      (f"/img/{bname}", pop, key))
                    elif pop is not None:
                        with database.db() as c:
                            c.execute("UPDATE shows_meta SET popularity=? WHERE show_id=?", (pop, key))
                elif kind == "link":
                    changed = False
                    if new_banner and held.get("banner") != f"/img/{bname}":
                        held["banner"] = f"/img/{bname}"
                        changed = True
                    if pop is not None and held.get("popularity") != pop:
                        held["popularity"] = pop
                        changed = True
                    if changed:
                        with database.db() as c:
                            c.execute("UPDATE stream_links SET meta=? WHERE media_id=?", (json.dumps(held), key))


def search_candidates(show, season):
    title = show["title"]
    # Batch-torrent folders ("[SubsPlease] Frieren (01-28) (1080p) [Batch]")
    # carry group/quality tags AniList search won't match: also search without them.
    clean = " ".join(library.QUALITY_RE.sub(" ", library.TAGS_RE.sub(" ", title)).split())
    cands = []
    def add(q):
        if q and q not in cands:
            cands.append(q)
    if show["kind"] == "movie":
        if show.get("collection"):
            add(f"{show['collection']} {title}")
        add(title)
        if clean and clean != title:
            if show.get("collection"):
                add(f"{show['collection']} {clean}")
            add(clean)
        return cands
    if show.get("collection"):
        add(f"{show['collection']} {title}")
    add(title)
    if clean and clean != title:
        if show.get("collection"):
            add(f"{show['collection']} {clean}")
        add(clean)
    if season and season > 1:
        add(f"{title} season {season}")
        if clean and clean != title:
            add(f"{clean} season {season}")
    return cands


def norm_match_title(s):
    """Title normalization for match comparisons: lowercase, parenthetical
    qualifiers dropped, punctuation to spaces."""
    s = (s or "").lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_any_title(s):
    """norm_match_title for a name in any script ("鬼滅の刃 刀鍛冶の里編",
    "Ромео"): letters of every alphabet kept, compared with native titles."""
    s = (s or "").lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[\W_]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def pick_candidate(candidates, show, installed):
    """Score AniList candidates for a local show; the best confident one
    wins, None = unmatched (TODO 28, Decision 18.4: no automatic write on
    an unreliable match — the old code accepted Media(search:)'s first hit,
    which is how Frieren S1 / HxH 1999 got matched wrong and compilation
    movies grabbed whatever shared their title).

    Hard gates (disqualify, never merely demote):
      format — a movie folder matches a MOVIE release, a show folder a
        non-MOVIE release; compilations can't steal show matches.
      count  — single-season shows only: a release with fewer episodes
        than installed files cannot be the match (HxH 1999's 92 eps
        against a 148-file library). Multi-season containers hold several
        releases' worth of files, so the gate would reject every real
        candidate — it stays off for them.
    Score: exact normalized title (english/romaji, with collection
    prefixed) > substring identity; exact episode count breaks ties.
    Ambiguous leftovers (partial installs with two same-titled releases)
    stay unmatched on purpose — the manual override resolves them."""
    want_movie = show["kind"] == "movie"
    single_season = len(show["seasons"]) == 1
    coll = show.get("collection")
    # A name with no Latin letters or digits normalises to "" here, and ""
    # is "in" every title: it is compared in its own script, with the
    # candidates' native titles, instead.
    norm = norm_match_title if norm_match_title(show["title"]) else norm_any_title
    show_n = norm(show["title"])
    if not show_n:
        return None
    combined_n = norm(f"{coll} {show['title']}") if coll else show_n
    best, best_score = None, 0
    for m in candidates or []:
        fmt = m.get("format")
        if want_movie != (fmt == "MOVIE"):
            continue
        eps = m.get("episodes")
        if single_season and eps and installed and eps < installed:
            continue
        titles = {(m.get("title") or {}).get("english"),
                  (m.get("title") or {}).get("romaji")}
        if norm is norm_any_title:
            titles.add((m.get("title") or {}).get("native"))
        normed = {norm(t) for t in titles if t}
        if show_n in normed or combined_n in normed:
            score = 100
        elif any(show_n in t or t in show_n for t in normed if t):
            score = 50
        else:
            continue
        if eps and installed and eps == installed:
            score += 5
        # Ties resolve on the candidate's own identity (lower AniList id),
        # never on search-result order — the same pool must always pick
        # the same release no matter which query surfaced it first.
        if score > best_score or (score == best_score and best is not None
                                  and m["id"] < best["id"]):
            best, best_score = m, score
    return best


def resolve_match(show, override=None):
    """The media anilist_id for a local show, validated; None = unmatched.
    Explicit overrides (anilistId/query) bypass scoring — they are the
    user's manual answer. The automatic path gathers candidates from every
    query variant and picks by confidence, never by search order."""
    seasons = show.get("seasons") or []
    season = next((x.get("season") for x in seasons), 1)
    if override and override.get("anilistId"):
        return fetch_media_full(id=override["anilistId"])
    if override and override.get("query"):
        return fetch_media_full(search=override["query"])
    installed = sum(len(x.get("episodes") or []) for x in seasons)
    seen, pool = set(), []
    for cand in search_candidates(show, season):
        # One query failing (network hiccup, rate limit) must not abort the
        # whole pool — the remaining variants still get their say.
        try:
            found = fetch_media_candidates(cand)
        except Exception:
            continue
        for m in found:
            if m["id"] not in seen:
                seen.add(m["id"])
                pool.append(m)
    m = pick_candidate(pool, show, installed)
    if m and show["kind"] == "show":
        hops = max(0, (season or 1) - 1)
        for _ in range(hops):
            nxt = sequel_id(m["id"])
            if not nxt:
                break
            nxt_m = fetch_media_full(id=nxt)
            if not nxt_m:
                break  # the sequel couldn't be read: keep the last season found
            m = nxt_m
            time.sleep(2)
    return m


def store_show_meta(show, m):
    """Write a resolved match: artwork downloads + shows_meta upsert."""
    year = (m.get("startDate") or {}).get("year")
    poster_name = f"{show['id']}.jpg"
    banner_name = f"{show['id']}.banner.jpg"
    poster = f"/img/{poster_name}" if save_art((m.get("coverImage") or {}).get("extraLarge"), config.POSTERS / poster_name) else None
    # save_art queues the banner for the opt-in upscaler (Settings →
    # Appearance, config 'upscale_banners'): a background worker, one banner
    # at a time, so the metadata queue keeps moving.
    banner = f"/img/{banner_name}" if save_art(m.get("bannerImage"), config.POSTERS / banner_name) else None
    seps = m.get("streamingEpisodes") or []
    eps_meta = [anilist.strip_html(e["title"]).split(" - ", 1)[-1] for e in seps] if seps else None
    thumbs = media_episode_art(m)["thumbs"]
    title = (m.get("title") or {}).get("english") or (m.get("title") or {}).get("romaji")
    with database.db() as c:
        c.execute(
            """INSERT INTO shows_meta(show_id,anilist_id,title,year,score,popularity,overview,poster,banner,episodes_meta,format,episode_thumbs,fetched_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))
               ON CONFLICT(show_id) DO UPDATE SET anilist_id=excluded.anilist_id,title=excluded.title,year=excluded.year,
               score=excluded.score,popularity=excluded.popularity,overview=excluded.overview,poster=excluded.poster,
               banner=excluded.banner,episodes_meta=excluded.episodes_meta,format=excluded.format,
               episode_thumbs=excluded.episode_thumbs,fetched_at=excluded.fetched_at""",
            (show["id"], m["id"], title, year, m.get("averageScore"), m.get("popularity"),
             anilist.strip_html(m.get("description")), poster, banner,
             json.dumps(eps_meta) if eps_meta else None, m.get("format"),
             json.dumps(thumbs) if thumbs else None),
        )
    return True


def clear_match(show_id):
    """Remove a (wrong) match: the shows_meta row goes, the optional title
    override goes with it. Fetched metadata only — watch facts are in
    `episodes` and untouched (Decision 17.2). The next pass re-attempts."""
    with database.db() as c:
        c.execute("DELETE FROM shows_meta WHERE show_id=?", (show_id,))
        # Old per-season art (season_thumbs, no longer written) goes with it.
        # Season pins stay: they name entries, not the folder's match.
        c.execute("DELETE FROM season_thumbs WHERE show_id=?", (show_id,))
    keys = [key for show in library.scan_library() if show["id"] == show_id
            for key in (show["title"], show.get("path")) if key]
    with _overrides_lock:
        overrides = load_overrides()
        changed = False
        for key in keys:
            if overrides.pop(key, None) is not None:
                changed = True
        if changed:
            _save_overrides(overrides)


def kept_local():
    """Show ids the user marked "Not on AniList — keep local" (TODO 12c):
    they leave the To match tab and the automatic matcher stops asking
    AniList about them. Matching one by hand ends it."""
    try:
        return set(json.loads(settings.get_setting("kept_local") or "[]"))
    except ValueError:
        return set()


def set_kept_local(show_id, keep=True):
    if not any(s["id"] == show_id for s in library.scan_library()):
        return {"error": "unknown show"}
    ids = kept_local()
    if keep:
        ids.add(show_id)
    else:
        ids.discard(show_id)
    settings.set_setting("kept_local", json.dumps(sorted(ids)))
    return {"ok": True, "kept_local": keep}


def pin_match(path, anilist_id):
    """A folder's release, written down before anything is fetched: every
    metadata pass reads it (refresh_meta), so a match AniList couldn't
    answer for now is made on the next one."""
    with _overrides_lock:
        overrides = load_overrides()
        overrides[path] = {"anilistId": anilist_id}
        _save_overrides(overrides)


def set_match(show_id, anilist_id=None, query=None):
    """Manual match repair (TODO 28 minimal): commit a user-chosen AniList
    id (or raw search query) for a show and refetch its metadata. The
    manual answer bypasses confidence scoring (it IS the confidence), so
    the surface stays usable even where the automatic matcher stays silent.
    A query alone matches AniList's top hit for it; neither clears the
    match. The override is keyed by folder path — two folders sharing a
    name no longer share a match (TODO 52e)."""
    show = next((s for s in library.scan_library() if s["id"] == show_id), None)
    if not show:
        return {"error": "unknown show"}
    if anilist_id is None and not query:
        clear_match(show_id)
        return {"ok": True, "cleared": True}
    m = fetch_media_full(id=anilist_id) if anilist_id is not None else fetch_media_full(search=query)
    if not m:
        return {"error": f"AniList has no media with id {anilist_id}" if anilist_id is not None
                else f"AniList has nothing for “{query}”"}
    anilist_id = m["id"]
    pin_match(show.get("path") or show["title"], anilist_id)
    with database.db() as c:
        c.execute("DELETE FROM season_thumbs WHERE show_id=?", (show_id,))
    store_show_meta(show, m)
    if show_id in kept_local():
        set_kept_local(show_id, False)
    return {"ok": True, "anilist_id": anilist_id,
            "title": (m.get("title") or {}).get("english") or (m.get("title") or {}).get("romaji")}


def fetch_show_meta(show, override=None):
    with database.db() as c:
        row = c.execute("SELECT poster FROM shows_meta WHERE show_id=?", (show["id"],)).fetchone()
    if row and row[0] and not override:
        return True
    m = resolve_match(show, override)
    if not m:
        return False
    return store_show_meta(show, m)


_meta_lock = threading.Lock()
_meta_rerun = False


def _relink(scan):
    """A restored show in another folder finds its files (Decision 134)."""
    from . import backup  # backup.py needs this module
    try:
        backup.relink(scan)
    except Exception as e:
        util.log("restored episodes not matched: %s" % e)


def refresh_meta():
    global _meta_rerun
    with _meta_lock:
        if _meta_status["running"]:
            _meta_rerun = True
            return
        _meta_status["running"] = True
        _meta_rerun = False
    try:
        while True:
            scan = library.scan_library()
            library.merge_db(scan)
            overrides = load_overrides()
            kept = kept_local()
            missing = [s for s in scan if not s.get("poster") and s["id"] not in kept]
            _meta_status["pending"] = _meta_status["total"] = len(missing)
            _meta_status["matching"] = [s["id"] for s in missing]
            _meta_status["phase"] = "show metadata"
            for s in missing:
                try:
                    _meta_status["current"] = s["title"]
                    fetch_show_meta(s, overrides.get(s["path"]) or overrides.get(s["title"]))
                except Exception as e:
                    util.log_once("no details found for %s: %r" % (s["title"], e))
                _meta_status["pending"] -= 1
                time.sleep(2.2)
            library.merge_db(scan)
            _meta_status["matching"] = []
            _meta_status["phase"] = "franchises"
            _meta_status["current"] = None
            try:
                franchise.refresh_franchises(franchise.franchise_seeds(scan))
                pages.drop_premature_links(force=True)
            except Exception as e:
                util.log("franchise refresh failed: %s" % e)
            # Missing episode art is a normal poster fallback, retried later.
            _meta_status["phase"] = "episode art"
            try:
                library.merge_db(scan)  # seasons map onto the franchises just built
                _relink(scan)
                mapping.refresh_entry_art(scan)
            except Exception as e:
                util.log("episode art failed: %s" % e)
            _meta_status["phase"] = "posters and banners"
            try:
                refresh_art()
            except Exception as e:
                util.log("art check failed: %s" % e)
            with _meta_lock:
                if not _meta_rerun:
                    break
                _meta_rerun = False
    finally:
        with _meta_lock:
            _meta_status["running"] = False
            _meta_rerun = False
        _meta_status["pending"] = _meta_status["total"] = 0
        _meta_status["current"] = None
        _meta_status["phase"] = None
        _meta_status["matching"] = []
