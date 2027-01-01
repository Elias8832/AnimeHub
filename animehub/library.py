"""The local library: folder scan, database merge and the library spine."""

import hashlib
import json
import os
import re
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import alpics, anicli, anilist, damage, database, franchise, lengths, mapping, metadata, player, playlists, progress, settings, streaming, subtitles, util
from .config import config


VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".webm", ".m4v"}
MOVIE_RE = re.compile(r"^(?:movies?|films?)$", re.I)
SPECIAL_RE = re.compile(r"^(?:specials?|ova|oav)$", re.I)
PART_RE = re.compile(r"^part\s*(\d+)$", re.I)
_NOT_DEC = r"(?!\.\d(?:v\d+)?(?![\da-zA-Z]))"
EP_RE = re.compile(r"\bE(\d{1,4})(?:v\d+)?" + _NOT_DEC + r"\b", re.I)
SE_EP_RE = re.compile(r"\bS(\d{1,3})\s*E(\d{1,4})(?:v\d+)?" + _NOT_DEC + r"\b", re.I)
SEP_NUM_RE = re.compile(r"^(?:ep(?:isode)?)\.?\s*(\d{1,4})", re.I)
# "<title> Episode 5.mp4" — the name ani-cli gives its downloads.
# Guard fractional ".5" recaps ("Episode 12.5.mp4") while still allowing
# dotted quality/year tags ("S01E05.1080p.mkv", "E05.2024.mkv").
EPISODE_WORD_RE = re.compile(r"\bEpisode\s*(\d{1,4})(?:v\d+)?" + _NOT_DEC + r"\b", re.I)
# "[Group] Title - 05v2 (1080p).mkv" — the usual release naming: the number
# after a spaced dash, once [..] / (..) tags are gone (group, resolution,
# checksum, year). The last one wins: "86 - 01", "Mob Psycho 100 - 03".
# "12.5" (a recap between 12 and 13) is no number: never episode 12.
TAGS_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")
DASH_NUM_RE = re.compile(r"(?:^|\s)-\s+(\d{1,4})(?:v\d+)?(?=$|[\s\-_]|\.(?!\d))", re.I)
# More names that say the number outright: "Show EP05", "Show Ep.05",
# "Show - 1x05", "Show 第05話". Read without the [..] / (..) tags.
EP_WORD_RE = re.compile(r"\bEP\.?\s?(\d{1,4})(?:v\d+)?" + _NOT_DEC + r"\b", re.I)
X_EP_RE = re.compile(r"(?<![\w.])\d{1,2}x(\d{2,3})(?![\w.])", re.I)
JP_EP_RE = re.compile(r"第\s*(\d{1,4})\s*[話话集]")
# Season number carried in a filename before its episode number ("Show S2 - 01",
# "Show Season 2 - 01", "Show 2nd Season - 01") or in a folder title.
SEASON_HINT_RE = re.compile(
    r"(?:\bSeason\s*0*([1-9]\d?)\b|\b0*([1-9]\d?)(?:st|nd|rd|th)\s+Season\b|\bS0*([1-9]\d?)\b)",
    re.I,
)
# Names with a bare number ("[Group] Show 05 [1080p]", "Show.Name.05.1080p",
# "05.mkv", "05 - Title.mkv") are read per folder, never for a lone file
# ("Mob Psycho 100.mkv" is no episode 100): see folder_numbers.
QUALITY_RE = re.compile(r"\b(?:\d{3,4}[pi]|\d{3,4}x\d{3,4}|[xh]\.?26[45]|hevc|avc|(?:8|10)[- ]?bits?"
                        r"|(?:dd|ddp|aac|ac3|eac3|flac|opus|dts)\s?\d\.\d|(?:19|20)\d{2})\b", re.I)
LEAD_NUM_RE = re.compile(r"^(\d{1,4})(?:v\d+)?(?:$|\s*[-.]\s|\s+-)")
BARE_NUM_RE = re.compile(r"(?<![\w.])(\d{1,4})(?:v\d+)?(?![\w.])")
MIN_VALID_SCAN = 10
# Last scan's health (TODO 23): "ok", "missing" (root not a directory),
# "partial" (some directories unreadable). "root" is "changed" when the configured
# root differs from the one the database was indexed under. Surfaced in the
# library payload so the UI can show readable states instead of nothing.
scan_state = {"state": "ok", "walk_errors": 0, "root": "ok",
              # extra folders (Decision 42): number -> "ok" / "missing"
              "extra": {}}
_scan_lock = threading.Lock()


EXTRA_REL = re.compile(r"^@(\d+)/(.*)$", re.S)


def hide_continue(show_id, hide=True):
    """Take a show off Home's Continue watching until it plays again
    (Decision 81), or put it back (Undo). An Undo is remembered
    (`sync_gone` "continue") so it reaches a paired device too (Decision 99)."""
    now = util.utc_stamp()
    with database.db() as c:
        if hide:
            c.execute("INSERT INTO continue_hidden(show_id, at) VALUES(?,?)"
                      " ON CONFLICT(show_id) DO UPDATE SET at=excluded.at", (show_id, now))
            c.execute("DELETE FROM sync_gone WHERE kind='continue' AND key=?", (show_id,))
        else:
            c.execute("DELETE FROM continue_hidden WHERE show_id=?", (show_id,))
            c.execute("INSERT INTO sync_gone(kind, key, ts) VALUES('continue', ?, ?)"
                      " ON CONFLICT(kind, key) DO UPDATE SET ts=excluded.ts", (show_id, now))
    return {"ok": True}


def roots():
    """(prefix, folder) for every library folder: the main one ("") first,
    then the extra ones ("@2/", …; Decision 42). Empty without a main one."""
    if config.LIBRARY is None:
        return []
    return [("", config.LIBRARY)] + [(f"@{n}/", p) for n, p in config.EXTRA]


def abs_path(rel):
    """A library path ("Show/E01.mkv", or "@2/Show/E01.mkv" in an extra
    folder) as a real Path; None when its folder isn't configured."""
    if not rel or config.LIBRARY is None:
        return None
    m = EXTRA_REL.match(rel)
    if not m:
        return config.LIBRARY / rel
    root = dict(config.EXTRA).get(int(m.group(1)))
    return root / m.group(2) if root else None


def rel_of(path):
    """abs_path's inverse: a real path inside a library folder → its library
    path, or None."""
    path = Path(path)
    for prefix, root in roots():
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        return prefix + ("" if rel == "." else rel)
    return None


def path_label(rel):
    """How an extra folder's path reads in the UI: "<folder name>/Show"."""
    m = EXTRA_REL.match(rel or "")
    if not m:
        return rel
    root = dict(config.EXTRA).get(int(m.group(1)))
    return f"{root.name}/{m.group(2)}" if root else m.group(2)


def _ep_match(bare):
    """First episode-number match in a tag-stripped stem (for parse_ep_number
    and to stop _file_season before the episode title)."""
    m_ep = EP_RE.search(bare)
    m_word = EPISODE_WORD_RE.search(bare)
    # "_" read as a space ("Show_-_05_"); same length, so positions compare.
    m_dash = DASH_NUM_RE.search(bare.replace("_", " "))
    if m_dash and (not m_ep or m_dash.start() < m_ep.start()) and (not m_word or m_dash.start() < m_word.start()):
        return m_dash
    if m_ep and (not m_word or m_ep.start() < m_word.start()):
        return m_ep
    if m_word:
        return m_word
    for rx in (EP_WORD_RE, X_EP_RE, JP_EP_RE):
        m = rx.search(bare)
        if m:
            return m
    return None


def parse_ep_number(name):
    """Episode number from a filename: S01E02-style first (more specific),
    then whichever of a dash-number ("Show - 02 - 1 Year Later"), standalone
    E-token or "Episode N" comes first in the tag-stripped stem."""
    m = SE_EP_RE.search(name)
    if m:
        return int(m.group(2))
    bare = TAGS_RE.sub(" ", Path(name).stem)
    m = _ep_match(bare)
    if m:
        return int(m.group(1))
    m = EPISODE_WORD_RE.search(name)
    if m:
        return int(m.group(1))
    return None


def _plain(name):
    """A name's stem without tags, quality marks and word separators:
    "[G] Show.Name.05.1080p" → "Show Name 05". Dots between digits stay
    ("12.5" is a recap, never 12 or 5)."""
    bare = QUALITY_RE.sub(" ", TAGS_RE.sub(" ", Path(name).stem).replace("_", " "))
    return " ".join(re.sub(r"(?<!\d)\.|\.(?!\d)", " ", bare).split())


def folder_numbers(names):
    """Episode numbers for files whose names carry only a bare number, read
    from the whole folder at once ({name: number}; files left out stay
    unread). Either the files lead with their number ("05.mkv", "05 - Title")
    or their last number is it ("[G] Show 05 [1080p]", "Mob Psycho 100 05"),
    whichever reads more of them. At least two distinct numbers must appear,
    so a fixed title number is never read as the episode (and a lone
    "Movie 2.mkv" stays unread); two files may share a number only when
    their tag/quality-stripped stems match (two versions of one episode)."""
    plain = {n: _plain(n) for n in names}
    best = {}
    for pick in (lambda p: (LEAD_NUM_RE.match(p) or [None, None])[1],
                 lambda p: (BARE_NUM_RE.findall(p) or [None])[-1]):
        got = {n: int(num) for n, num in ((n, pick(p)) for n, p in plain.items()) if num is not None}
        by_num = {}
        for n, num in got.items():
            by_num.setdefault(num, set()).add(plain[n].lower())
        if len(by_num) >= 2 and all(len(stems) == 1 for stems in by_num.values()) and len(got) > len(best):
            best = got
    return best


def episode_overrides():
    """The user's own episode numbers (Needs a look): file path → number."""
    with database.db() as c:
        return dict(c.execute("SELECT path, number FROM episode_numbers"))


def set_episode_numbers(show_id, numbers):
    """Store the user's numbers for a show's episodes ({episode id: number});
    every file of an episode gets it. Two episodes of one season can't share
    a number (they would merge into one). Files on disk are never touched."""
    show = next((s for s in scan_library() if s["id"] == show_id), None)
    if not show:
        return {"error": "unknown show"}
    rows = []
    for sea in show["seasons"]:
        final = {ep["id"]: numbers.get(ep["id"], ep["number"]) for ep in sea["episodes"]}
        dup = next((n for n in set(final.values()) if list(final.values()).count(n) > 1), None)
        if dup is not None:
            return {"error": f"Two files in {sea['label']} can't both be episode {dup}."}
        rows += [(f["path"], final[ep["id"]]) for ep in sea["episodes"] if ep["id"] in numbers for f in ep["files"]]
    if len({r[0] for r in rows}) == 0 and numbers:
        return {"error": "no such episode"}
    with database.db() as c:
        c.executemany("INSERT INTO episode_numbers(path, number) VALUES(?,?)"
                      " ON CONFLICT(path) DO UPDATE SET number=excluded.number", rows)
    _scan_memo["sig"] = None  # numbers live in the scan: rescan
    return {"ok": True, "episodes": len(numbers)}


# The last scan, keyed by the library's folder layout (TODO 61): every
# library, franchise and episode lookup scans, and a folder's mtime moves
# whenever a file in it is added, removed or renamed — the only changes a
# scan reads. Callers mutate what they get, so each hit is a fresh copy.
_scan_memo = {"sig": None, "json": None, "state": None}


# Symlinked folders (a show on another disk linked into the library; on
# Windows a directory junction) are followed. Each real folder is read once:
# a link loop or two links to one folder can't hang the scan or show it
# twice. A link to a folder inside a library folder is that folder's second
# name and is left out, so its episodes keep their own paths. Paths through
# a link stay library paths (the link's name, not its target's).
_isjunction = getattr(os.path, "isjunction", lambda path: False)


def _real(path):
    return os.path.normcase(os.path.realpath(path))


def _real_roots():
    return [_real(r) for _, r in roots()]


def _follow(path, real_roots):
    """Whether the scan goes into this sub-folder: a plain one always, a
    linked one only when it leads outside every library folder."""
    if not (os.path.islink(path) or _isjunction(path)):
        return True
    if not os.path.exists(path):
        return False  # its disk is gone: a junction still lists as a folder, unlike a broken symlink
    real = _real(path)
    return not any(real == r or real.startswith(r.rstrip(os.sep) + os.sep) for r in real_roots)


def _first_visit(path, seen):
    """False when this real folder was read already (by another name);
    marks it read otherwise."""
    try:
        st = os.stat(path)
        key = (st.st_dev, st.st_ino) if st.st_ino else _real(path)
    except OSError:
        return True  # unreadable: os.walk reports it
    if key in seen:
        return False
    seen.add(key)
    return True


def _library_sig(root, seen, real_roots):
    """Every folder the scan reads (no dot-folders; linked ones followed by
    the scan's rules) with its mtime; an unreadable folder signs as -1. Each
    symlink also signs with whether it leads anywhere, so a broken link
    whose disk comes back (or a link whose disk goes) rescans."""
    sig, links, stack = [], [], [str(root)]
    while stack:
        d = stack.pop()
        if not _first_visit(d, seen):
            continue
        try:
            mtime = os.stat(d).st_mtime_ns
            with os.scandir(d) as it:
                for e in it:
                    if e.name.startswith("."):
                        continue
                    try:
                        if e.is_symlink() or _isjunction(e.path):
                            links.append((e.path, os.path.exists(e.path)))
                        if e.is_dir() and _follow(e.path, real_roots):
                            stack.append(e.path)
                    except OSError:
                        pass
            sig.append((d, mtime))
        except OSError:
            sig.append((d, -1))
    return (str(root), tuple(sorted(sig)), tuple(sorted(links)))


def scan_library():
    with _scan_lock:
        if config.LIBRARY is not None and config.LIBRARY.is_dir():
            seen, real_roots = set(), _real_roots()
            sig = tuple(_library_sig(r, seen, real_roots) if r.is_dir() else (str(r), None) for _, r in roots())
            if sig == _scan_memo["sig"]:
                st = dict(_scan_memo["state"])
                st["extra"] = dict(st.get("extra") or {})
                stored_root = settings.get_setting("library_root")
                st["root"] = "changed" if stored_root and stored_root != str(config.LIBRARY) else "ok"
                scan_state.clear()
                scan_state.update(st)
                return json.loads(_scan_memo["json"])
            shows, st = _scan_library_with_state()
            scan_state.clear()
            scan_state.update(st)
            _scan_memo.update(sig=sig, json=json.dumps(shows), state={**st, "extra": dict(st["extra"])})
            lengths.scan_done(ep["rel"] for s in shows for ep in eps_of(s))
            damage.scan_done(shows)
            return shows
        _scan_memo["sig"] = None
        shows, st = _scan_library_with_state()
        scan_state.clear()
        scan_state.update(st)
        return shows


def _season_label(season):
    return "Specials" if season == 0 else f"Season {season}"


def _version(v, ep_rel):
    """One file of an episode: "(1080p)" in its name is its label."""
    vm = re.search(r"\(([^)]+)\)", v)
    return {"path": ep_rel, "label": vm.group(1) if vm else "default"}


def _file_show(shows, key, ep_rel, v, kind, season, label, number, prefix):
    """A one-file show (a video loose in a library folder, a film loose in a
    top-level Movies/ folder), its id namespaced by `key` so it never
    collides with a folder show claiming the same name."""
    show_id = hashlib.sha1(key.encode()).hexdigest()[:12]
    entry = shows.setdefault(
        show_id,
        {"id": show_id, "path": ep_rel, "title": Path(v).stem, "collection": None, "kind": kind,
         "seasons": [{"key": season, "season": season, "label": label, "episodes": []}],
         **({"path_label": path_label(ep_rel)} if prefix else {})},
    )
    entry["seasons"][0]["episodes"].append(
        {"id": hashlib.sha1(ep_rel.encode()).hexdigest()[:16], "rel": ep_rel, "number": number,
         "files": [_version(v, ep_rel)], "season": season, "season_label": label})


def _file_season(v):
    """Season number explicitly stated in a filename: S02E01, or S2 / Season 2 /
    2nd Season before the episode number (never inside the episode title)."""
    m = SE_EP_RE.search(v)
    if m:
        return int(m.group(1))
    bare = TAGS_RE.sub(" ", Path(v).stem)
    ep = _ep_match(bare)
    head = (bare[:ep.start()] if ep else bare).replace("_", " ")
    m = SEASON_HINT_RE.search(head)
    if m:
        return int(m.group(1) or m.group(2) or m.group(3))
    return None


def _title_season(title):
    m = SEASON_HINT_RE.search(TAGS_RE.sub(" ", title or "").replace("_", " "))
    return int(m.group(1) or m.group(2) or m.group(3)) if m else None


def _title_has_season(title):
    """True when the folder title itself already names a season ("Show S2",
    "Show Season 2", "Show 2nd Season"), so a single-season folder stays at
    season 1 and resolve_match doesn't hop an extra sequel past it."""
    return _title_season(title) is not None


def _name_season(s):
    """`shown` (additive): the number to show for the one season of a folder
    that is a later season itself ("Blue Box Season 2" → S2E1). `season` stays
    1, which matching counts from (_title_has_season). Shown only."""
    numbered = [x for x in s["seasons"] if re.fullmatch(r"Season \d+", x["label"])]
    n = _title_season(s["title"])
    if n and n > 1 and len(numbered) == 1 and numbered[0]["season"] == 1:
        numbered[0]["shown"] = n


def _seasons_by_name(videos, title=""):
    """A folder that names no season: split by the season stated in the file
    names (S01E01 / S02E01, or "Show S2 - 01" / "Show 2nd Season - 01").
    When every file explicitly names the same later season N != 1 (and the
    folder title doesn't already name a season), use season N instead of 1."""
    by = {}
    named_all = True
    for v in videos:
        s = _file_season(v)
        if s is None:
            named_all = False
            s = 1
        by.setdefault(s, []).append(v)
    if len(by) >= 2:
        return [(s, s, _season_label(s), vids) for s, vids in sorted(by.items())]
    if named_all and len(by) == 1:
        only = next(iter(by))
        if only != 1 and not _title_has_season(title):
            return [(only, only, _season_label(only), videos)]
    return None


def _add_episodes(sea, videos, rel, prefix, overrides):
    """One folder's files into a season. Files whose name gives no number
    are numbered in file order over the numbers left free (never merged into
    a read one as a "version") and flagged `guessed` for Needs a look, until
    the user confirms."""
    read, unread = [], []
    for v in videos:
        ep_rel = prefix + (rel / v).as_posix()
        n = overrides.get(ep_rel)
        if n is None:
            n = parse_ep_number(v)
        (read if n is not None else unread).append((v, ep_rel, n))
    taken = {e["number"] for e in sea["episodes"]} | {n for _, _, n in read}
    nums = folder_numbers([v for v, _, _ in unread])
    if nums and not taken & set(nums.values()):
        read += [(v, r, nums[v]) for v, r, _ in unread if v in nums]
        unread = [u for u in unread if u[0] not in nums]
    taken = {e["number"] for e in sea["episodes"]} | {n for _, _, n in read}
    free = (n for n in range(1, 100000) if n not in taken)
    for v, ep_rel, n in read + [(v, r, None) for v, r, _ in unread]:
        guessed = n is None
        if guessed:
            n = next(free)
        ver = _version(v, ep_rel)
        existing = next((e for e in sea["episodes"] if e["number"] == n), None)
        if existing is None:
            sea["episodes"].append(
                {"id": hashlib.sha1(ep_rel.encode()).hexdigest()[:16], "rel": ep_rel, "number": n,
                 "files": [ver], "season": sea["season"], "season_label": sea["label"],
                 **({"guessed": True} if guessed else {})}
            )
        else:
            existing["files"].append(ver)


def _scan_library():
    shows, st = _scan_library_with_state()
    with _scan_lock:
        scan_state.clear()
        scan_state.update(st)
    return shows


def _scan_library_with_state():
    shows = {}
    state = {"state": "ok", "walk_errors": 0, "root": "ok", "extra": {}}
    if config.LIBRARY is None:
        # No library configured (PLAN v0.1 config work): a readable state,
        # not a traceback — the UI explains how to configure one.
        state["state"] = "unconfigured"
        return [], state
    if not config.LIBRARY.is_dir():
        state["state"] = "missing"
        return [], state
    stored_root = settings.get_setting("library_root")
    if stored_root and stored_root != str(config.LIBRARY):
        # Root-aware identity (Decision 23.7): the database was indexed under
        # a different root. Flag it — the config flow (step 3) must adopt a
        # root explicitly; a scan never silently tombstones the old one.
        state["root"] = "changed"

    overrides = episode_overrides()

    def walk_error(err):
        state["walk_errors"] += 1

    seen, real_roots = set(), _real_roots()  # see _follow
    for prefix, root in roots():
        if prefix:
            # An extra folder (Decision 42): a missing one is a state, not
            # an empty folder — merge_db writes no tombstones meanwhile.
            ok = root.is_dir()
            state["extra"][prefix[1:-1]] = "ok" if ok else "missing"
            if not ok:
                continue
        for dirpath, dirnames, filenames in os.walk(root, onerror=walk_error, followlinks=True):
            if not _first_visit(dirpath, seen):
                dirnames[:] = []  # a link loop, or a second link to one folder
                continue
            dirnames[:] = sorted(d for d in dirnames
                                 if not d.startswith(".") and _follow(os.path.join(dirpath, d), real_roots))
            # A broken link (its disk unplugged) is skipped quietly; a broken
            # folder link never gets here (os.walk lists it as a file, and
            # _follow drops a junction whose target is gone).
            videos = sorted(f for f in filenames if Path(f).suffix.lower() in VIDEO_EXTS
                            and os.path.exists(os.path.join(dirpath, f)))
            if not videos:
                continue
            rel = Path(dirpath).relative_to(root)
            if not rel.parts:
                # Videos loose in the root: used to raise IndexError (parts was
                # empty). Keep them watchable as one-file shows instead; the
                # show id is namespaced "loose:" so it can never collide with a
                # real folder show later claiming the same name.
                for v in videos:
                    _file_show(shows, f"loose:{prefix}{v}", prefix + str(Path(v)), v, "show",
                               1, "Season 1", parse_ep_number(v) or 1, prefix)
                continue
            parts = list(rel.parts)
            if len(parts) == 1 and MOVIE_RE.match(parts[0]):
                # Films loose in a top-level Movies/ folder: each its own
                # movie, not one "Movies Movie" holding them all.
                for v in videos:
                    ep_rel = prefix + (rel / v).as_posix()
                    _file_show(shows, f"movie:{ep_rel}", ep_rel, v, "movie", 0, "Movies", 1, prefix)
                continue
            show_parts = []
            season = None
            label = None
            kind = "show"
            movie_leaf = None
            for p in parts:
                if MOVIE_RE.match(p):
                    kind = "movie"
                    continue
                if kind == "movie":
                    movie_leaf = p
                    continue
                m = re.match(r"^season\s*(\d+)$", p, re.I)
                if m:
                    season = int(m.group(1))
                    label = None
                    continue
                m = PART_RE.match(p)
                if m:
                    label = f"Part {m.group(1)}"
                    continue
                if SPECIAL_RE.match(p):
                    season = 0
                    label = None
                    continue
                if season is not None:
                    label = p
                else:
                    show_parts.append(p)
            named = season is not None or label is not None  # by a Season / Part / Specials folder
            if kind == "movie":
                title = movie_leaf or f"{parts[0]} Movie"
                collection = parts[0] if len(parts) > 2 and parts[0] != title else None
                show_rel = prefix + "/".join(parts)
                season_key = 0
                season = 0
                season_label = "Movies"
            else:
                if not show_parts:
                    show_parts = parts[:1]
                show_rel = prefix + "/".join(show_parts)
                title = show_parts[-1]
                collection = parts[0] if len(parts) > 1 and parts[0] != title else None
                if season is None:
                    season = 1
                season_key = season
                season_label = label if label else _season_label(season)
            groups = [(season_key, season, season_label, videos)]
            if kind == "show" and not named:
                groups = _seasons_by_name(videos, title) or groups
            show_id = hashlib.sha1(show_rel.encode()).hexdigest()[:12]
            entry = shows.setdefault(
                show_id,
                {"id": show_id, "path": show_rel, "title": title, "collection": collection, "kind": kind, "seasons": [],
                 # additive (Decision 42): "<extra folder>/Show" instead of "@2/Show"
                 **({"path_label": path_label(show_rel)} if prefix else {})},
            )
            for season_key, season, season_label, vids in groups:
                sea = next((s for s in entry["seasons"] if s["key"] == season_key and s["label"] == season_label), None)
                if sea is None:
                    sea = {"key": season_key, "season": season, "label": season_label, "episodes": []}
                    entry["seasons"].append(sea)
                _add_episodes(sea, vids, rel, prefix, overrides)
    show_list = list(shows.values())
    has_multi = any(len(ep["files"]) > 1 for s in show_list for sea in s["seasons"] for ep in sea["episodes"])
    known_ids = set()
    if has_multi:
        # Keep an already-tracked file as the primary id when a second version
        # joins the episode, so watched marks, resume points and subs never vanish.
        try:
            with database.db() as c:
                known_ids = {r[0] for r in c.execute("SELECT id FROM episodes")}
                known_ids.update(r[0][3:] for r in c.execute(
                    "SELECT slot FROM custom_subtitles WHERE slot LIKE 'ep:%'"))
        except Exception:
            known_ids = set()
    for s in show_list:
        # Authoritative season order (TODO 24): the same rank the UI shows,
        # so autoplay's "next" is the section the user sees next.
        s["seasons"].sort(key=player.season_rank)
        _name_season(s)
        for sea in s["seasons"]:
            seen = set()
            for ep in sea["episodes"]:
                ep["files"] = sorted(
                    ep["files"],
                    key=lambda f: (
                        hashlib.sha1(f["path"].encode()).hexdigest()[:16] not in known_ids,
                        bool(re.search(r"\([^)]+\)", Path(f["path"]).name)),
                        f["path"],
                    ),
                )
                ep["rel"] = ep["files"][0]["path"]
                ep["id"] = hashlib.sha1(ep["rel"].encode()).hexdigest()[:16]
                while ep["number"] in seen:
                    ep["number"] += 1
                seen.add(ep["number"])
            sea["episodes"].sort(key=lambda x: x["number"])
            if len(sea["episodes"]) < 2 or s["kind"] != "show":
                # One file (a movie, a lone special) has nothing to mix up.
                for ep in sea["episodes"]:
                    ep.pop("guessed", None)
    show_list.sort(key=lambda x: (x["collection"] or x["title"]).lower())
    if state["walk_errors"]:
        state["state"] = "partial"
    elif stored_root is None and show_list:
        # First clean scan of a root on a database that never recorded one
        # (fresh install configured after migration 3 ran): record it, or
        # the changed-root guard (Decision 23.7) could never arm.
        settings.set_setting("library_root", str(config.LIBRARY))
    return show_list, state


def eps_of(show):
    for sea in show["seasons"]:
        for ep in sea["episodes"]:
            yield ep


_img_mtimes = threading.local()


@contextmanager
def _poster_mtime_cache():
    """Snapshot POSTERS mtimes with a single scandir() for the duration of one
    full_library() call (avoids hundreds of per-file stat() syscalls)."""
    prev = getattr(_img_mtimes, "cache", None)
    posters = config.POSTERS
    table = {}
    try:
        with os.scandir(posters) as it:
            for entry in it:
                try:
                    table[entry.name] = int(entry.stat().st_mtime)
                except OSError:
                    pass
    except OSError:
        table = None
    _img_mtimes.cache = (posters, table) if table is not None else None
    try:
        yield
    finally:
        _img_mtimes.cache = prev


def img_url(name):
    if not name:
        return None
    base = os.path.basename(name)
    cached = getattr(_img_mtimes, "cache", None)
    if cached is not None and cached[0] == config.POSTERS:
        mt = cached[1].get(base)
        return f"{name}?v={mt}" if mt is not None else name
    p = config.POSTERS / base
    try:
        return f"{name}?v={int(p.stat().st_mtime)}"
    except OSError:
        return name


def tombstone_counts():
    """Counts per kind for the library payload (Decision 17.3 surfaced)."""
    with database.db() as c:
        counts = {kind: n for kind, n in
                  c.execute("SELECT kind, COUNT(*) FROM tombstones GROUP BY kind")}
    return {"episode": counts.get("episode", 0), "show": counts.get("show", 0),
            "season": counts.get("season", 0)}


def ep_label(sea, ep):
    """A stable human label for history rows that must survive the file's
    removal (TODO 25): 'S1E3', or 'OVA · E2' for non-season folders."""
    lab = sea.get("label") or ""
    n = ep.get("number")
    if n is None:
        return lab or None
    if lab == "Episodes":  # an online release's own page
        return f"E{n}"
    if lab.startswith("Season"):
        return f"S{sea.get('shown') or sea['season']}E{n}"
    return f"{lab} · E{n}" if lab else f"E{n}"


def merge_db(scan):
    with database.db() as c:
        rows, stamped = {}, {}
        for r in c.execute("SELECT id, watched, position, duration, last_played, show_id, label FROM episodes"):
            rows[r[0]] = r[1:5]
            stamped[r[0]] = (r[5], r[6])
        meta = {r[0]: r for r in c.execute(
            "SELECT show_id, anilist_id, title, year, score, overview, poster, banner, episodes_meta, format, fetched_at, episode_thumbs, popularity FROM shows_meta")}
        season_rows = {r[0] for r in c.execute("SELECT DISTINCT show_id FROM season_thumbs")}
    known = {ep["id"] for s in scan for ep in eps_of(s)}
    stamps = []
    if len(scan) >= MIN_VALID_SCAN:
        # Root-changed guard (TODO 23, Decision 23.7): a scan under a root
        # different from the one the database was indexed under must not
        # tombstone anything — the id space just moved. The old root's facts
        # stay intact until the new root is adopted explicitly (config flow,
        # step 3). A missing root simply produces an empty scan, which the
        # MIN_VALID_SCAN floor already shields.
        # An unplugged extra folder (Decision 42) holds its shows' rows too.
        with _scan_lock:
            root_st = scan_state.get("root")
            extra_st = dict(scan_state.get("extra") or {})
        if root_st != "changed" and "missing" not in extra_st.values():
            now = util.utc_stamp()
            gone_shows = set(meta) - {s["id"] for s in scan}
            with database.db() as c:
                # Tombstones, not deletes (Decision 17.3): rows that fell out of
                # a valid scan stay in place and are marked gone. A re-download
                # restores the watch state untouched, and a moved/renamed file
                # keeps its facts until re-matched.
                # Streamed episodes ("stream:") never come from a scan.
                stale = [eid for eid in set(rows) - known
                         if not eid.startswith(("online:", "stream:"))]
                # DO NOTHING keeps ts = when the row first went missing; this
                # runs on every library poll and must not keep re-stamping it.
                ins = ("INSERT INTO tombstones(kind,key,ts) VALUES(?,?,?) "
                       "ON CONFLICT(kind,key) DO NOTHING")
                scan_ids = {s["id"] for s in scan}
                # Only rows not tombstoned yet: an unchanged library writes
                # nothing (TODO 61 — this runs on every library read).
                have = set(c.execute("SELECT kind, key FROM tombstones").fetchall())
                new_marks = [(kind, key, now) for kind, keys in
                             (("episode", stale), ("show", gone_shows), ("season", set(season_rows) - scan_ids))
                             for key in keys if (kind, key) not in have]
                if new_marks:
                    c.executemany(ins, new_marks)
                # IDs that are back in the scan clear their tombstone again —
                # only the ones actually tombstoned, not one DELETE per episode.
                back = {("episode", eid) for eid in known & set(rows)} | \
                       {("show", sid) for sid in scan_ids & set(meta)} | \
                       {("season", sid) for sid in scan_ids & season_rows}
                if have & back:
                    c.executemany("DELETE FROM tombstones WHERE kind=? AND key=?", have & back)
    csubs_by_ep = subtitles.summary_for_ep_ids(known)
    for s in scan:
        m = meta.get(s["id"])
        if m:
            s["meta"] = {"anilist_id": m[1], "title": m[2], "year": m[3], "score": m[4], "popularity": m[12],
                         "overview": m[5], "episodes_meta": json.loads(m[8]) if m[8] else None, "format": m[9],
                         "episode_thumbs": json.loads(m[11]) if m[11] else None}
            s["poster"] = img_url(m[6])
            s["banner"] = img_url(m[7])
        else:
            s["meta"] = None
            s["poster"] = None
            s["banner"] = None
        for sea in s["seasons"]:
            for ep in sea["episodes"]:
                r = rows.get(ep["id"])
                ep["watched"] = bool(r[0]) if r else False
                ep["position"] = r[1] if r else 0
                ep["duration"] = r[2] if r else 0
                ep["last_played"] = r[3] if r else None
                # Additive: the file's own length, measured in the background
                # (lengths.py) — known before the episode is ever played.
                n = lengths.get(ep.get("rel"))
                if n:
                    ep["length"] = n
                cs = csubs_by_ep.get(ep["id"])
                if cs:
                    ep["custom_subs"] = cs
                if r is not None:
                    # Identity stamp (TODO 25): a played episode learns which
                    # show/label it belongs to, so its history row stays
                    # human-readable even after the file leaves the disk.
                    stamp = (s["id"], ep_label(sea, ep))
                    if stamped.get(ep["id"]) != stamp:
                        stamps.append((ep["id"], *stamp))
    # Which entry each season is, and its stills (phase 3): needs the match
    # (meta) set above.
    mapping.attach_releases(scan)
    if stamps:
        with database.db() as c:
            c.executemany(
                """INSERT INTO episodes(id,show_id,label) VALUES(?,?,?)
                   ON CONFLICT(id) DO UPDATE SET show_id=excluded.show_id, label=excluded.label""",
                stamps)


def spine_build(entries, scan, streamed=frozenset(), online=False, missed=frozenset(), favs=frozenset()):
    """Merge the user's AniList lists with the local library — Decision 4's
    spine, release-first (Decision 19): one card per AniList entry, with a
    source-capability badge (installed / partial / not installed) derived
    from how much of that release exists on disk, and local shows that
    aren't on any list surfaced as `untracked` (matched-but-unlisted shows
    land there too — they are part of the universe without being tracked).
    With ani-cli (`online`) a release with nothing on disk is "online" —
    linked already (`streamed`) or matched on first need — unless ani-cli
    has no match for it (`missed`). Counts are of disk episodes only (scan
    may carry merged online episodes).
    Pure function: entries come from the cache, scan from scan_library()."""
    by_media = {}
    for s in scan:
        # Per entry (release_units): a multi-season folder feeds each entry
        # its seasons map to its own disk count, never the folder total.
        # A folder nothing maps for yet (its franchise isn't built) still
        # counts for its own match, as a whole.
        units = [(u["media_id"], [ep for ep, _ in u["eps"]]) for u in mapping.release_units(s)] or \
            [((s.get("meta") or {}).get("anilist_id"), list(eps_of(s)))]
        for aid, held in units:
            if not aid:
                continue
            eps = sum(1 for ep in held if streaming.disk_ep(ep))
            cur = by_media.get(aid)
            if cur is None or eps > cur[1]:
                by_media[aid] = (s, eps)
    listed = {e["id"] for e in entries}
    out = []
    for e in entries:
        loc = by_media.get(e["id"])
        installed = loc[1] if loc else 0
        if loc and e.get("episodes") and installed >= e["episodes"]:
            cap = "installed"
        elif installed:
            cap = "partial"
        elif e["id"] in streamed or (online and e["id"] not in missed):
            cap = "online"
        else:
            cap = "none"
        out.append({"id": e["id"], "title": e.get("title"), "status": e.get("status"),
                    "progress": e.get("progress") or 0, "score": e.get("score") or 0,
                    "score100": e.get("score100"),  # additive (Decision 136): exact in every score format
                    "average": e.get("average"),  # additive: AniList's community score
                    "popularity": e.get("popularity"),  # additive: AniList's member count
                    "episodes": e.get("episodes"), "format": e.get("format"),
                    "duration": e.get("duration"),  # additive: minutes an episode runs (the Calendar's "on air now")
                    "year": e.get("year"), "airing": e.get("airing"),
                    "genres": e.get("genres") or [],
                    "next_episode": e.get("next_episode"),
                    "poster": e.get("poster"), "banner": e.get("banner"),
                    "color": e.get("color"),  # additive (TODO 60): the accent
                    "updated": e.get("updated"),
                    "favourite": e["id"] in favs,
                    "capability": cap,
                    "installed": installed,
                    "local_show_id": loc[0]["id"] if loc else None,
                    "stream_show_id": f"aid:{e['id']}" if e["id"] in streamed else None})
    # Untracked = not on any of the user's lists. A second folder matched to
    # an already-listed release is a fragment of a tracked release, not an
    # untracked show — the card deep-links to the fuller one.
    untracked = [s["id"] for s in scan
                 if (s.get("meta") or {}).get("anilist_id") not in listed
                 and not any(u["media_id"] in listed for u in mapping.release_units(s))]
    return {"entries": out, "untracked": untracked, "mode": "anilist"}


def spine_favourites(cached):
    """AniList favourite ids for the spine: the cached list's favourites,
    overridden by in-app edits made after that cache was fetched, so a heart
    toggled on a show page shows on its card before the next list refresh."""
    favs = set(cached.get("favourites") or [])
    ts = cached.get("_ts")
    if not ts:
        return favs
    since = datetime.fromtimestamp(ts, timezone.utc).strftime(util.CANONICAL_TS)
    for ref, cur in curation_all().items():
        if not ref.startswith("aid:") or (cur.get("updated_at") or "") <= since:
            continue
        mid = int(ref[4:])
        if cur.get("favourite"):
            favs.add(mid)
        else:
            favs.discard(mid)
    return favs


def curation_all():
    """Every curation row in one read, keyed by ref — the local spine's
    overlay source (one query, not one per show)."""
    with database.db() as c:
        return {r[0]: {"status": r[1], "score": r[2], "favourite": r[3],
                       "rewatches": r[4], "started_at": r[5],
                       "finished_at": r[6], "updated_at": r[7]}
                for r in c.execute(
                    "SELECT ref,status,score,favourite,rewatches,"
                    "started_at,finished_at,updated_at FROM curation")}


def _online_twin_extra(s, aid, twin_eps):
    """What the online show of a folder's entry adds to the folder's card:
    (watched, episodes). For that entry the card takes the higher of disk
    and online, each count on its own; the folder's other seasons stay."""
    held = next((u["eps"] for u in mapping.release_units(s) if u["media_id"] == aid), None)
    held = [ep for ep, _ in held] if held else list(eps_of(s))
    seen = sum(1 for ep in held if ep.get("watched"))
    return (max(0, sum(1 for ep in twin_eps if ep.get("watched")) - seen),
            max(0, len(twin_eps) - len(held)))


def spine_build_local(scan, curations, streams=()):
    """Decision 6's no-AniList mode: the SAME spine shape AniList mode
    renders, driven purely by local watch state. Entries are disk shows
    only — sections derive from hub.db progress, with a curation status
    the user set explicitly winning over the derivation (Decision 18.5:
    no-AniList mode keeps manually-edited curation). Everything here is
    installed by definition, so the UI's source filter locks on — except
    for online episodes (ani-cli): disk shows may carry their release's
    online episodes ("partial" then), and online-only shows (`streams`)
    join once watched — browsing a page must not add it to the library.
    A folder and an online show of the same entry are one card (TODO 152),
    see _online_twin_extra.
    Pure function: scan from scan_library(), curations from curation_all()."""
    out = []
    online = [x for x in streams if any(ep.get("last_played") or ep.get("watched") for ep in eps_of(x))]
    on_disk_ids = {(s.get("meta") or {}).get("anilist_id") for s in scan}
    twins = {x["meta"]["anilist_id"]: x for x in online if (x.get("meta") or {}).get("anilist_id") in on_disk_ids - {None}}
    for s in list(scan) + [x for x in online if x not in twins.values()]:
        eps = [ep for sea in s["seasons"] for ep in sea["episodes"]]
        aid = (s.get("meta") or {}).get("anilist_id")
        twin = twins.pop(aid, None)  # the first folder of an entry takes it
        cur = curations.get("aid:%d" % aid if aid else "sid:%s" % s["id"]) or {}
        watched = [ep for ep in eps if ep.get("watched")]
        twin_eps = list(eps_of(twin)) if twin else []
        started = bool(watched) or any(ep.get("last_played") or ep.get("watched") for ep in twin_eps) \
            or any(ep.get("last_played") for ep in eps)
        extra_watched, extra_total = _online_twin_extra(s, aid, twin_eps) if twin else (0, 0)
        progress = len(watched) + extra_watched
        total = len(eps) + extra_total
        status = cur.get("status")
        if status not in anilist.ENTRY_STATUS:
            status = ("COMPLETED" if total and progress == total
                      else "CURRENT" if started else "PLANNING")
        # Recently-updated sort feeds off the newest activity: the last
        # playback stamp or the last curation edit, whichever is newer.
        last = max([ep["last_played"] for ep in eps + twin_eps if ep.get("last_played")]
                   + [cur.get("updated_at") or ""])
        try:
            updated = datetime.strptime(
                last, util.CANONICAL_TS).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            updated = 0
        meta = s.get("meta") or {}
        on_disk = sum(1 for ep in eps if streaming.disk_ep(ep))
        out.append({"id": s["id"], "title": s["title"],
                    "status": status, "progress": progress,
                    "score": cur.get("score") or 0, "episodes": total,
                    "average": meta.get("score"),  # AniList's averageScore, as in spine_build
                    "popularity": meta.get("popularity"),
                    "format": meta.get("format") or
                              ("MOVIE" if s.get("kind") == "movie" else None),
                    "year": meta.get("year"), "airing": None,
                    "genres": [], "next_episode": None,
                    "poster": s.get("poster"), "banner": s.get("banner"),
                    "updated": updated,
                    "favourite": bool(cur.get("favourite")),
                    "capability": ("installed" if on_disk == total else
                                   "partial" if on_disk else "online"),
                    "installed": on_disk,
                    "media_id": aid,
                    "local_show_id": s["id"]})
    return {"entries": out, "untracked": [], "mode": "local"}


def _auto_dl():
    try:
        from . import autodl
        return autodl.payload()
    except Exception as e:
        util.log_once("automatic downloads can't be read: %r" % e)
        return {}


def _notify_prefs():
    try:
        from . import notify
        return notify.all_prefs()
    except Exception as e:
        util.log_once("notification choices can't be read: %r" % e)
        return {}


def full_library():
    with database.session(), settings.settings_snapshot(), _poster_mtime_cache():
        return _full_library()


def _full_library():
    scan = scan_library()
    merge_db(scan)
    kept = metadata.kept_local()
    for s in scan:
        if not s.get("meta"):
            s["kept_local"] = s["id"] in kept  # additive (TODO 12c)
    # ani-cli bridge: a linked release's online episodes join its disk
    # folder's show; releases without a folder are shows of their own
    # ("aid:<id>"), carried beside the scan. merge_db ran first, so scan
    # health, matching and tombstones stay about the disk.
    links = streaming.stream_links_all()
    streams = streaming.stream_shows(scan, links)
    # Played on the paired PC or app, not linked here yet (Decision 91).
    streams += streaming.played_unlinked_shows(links, {u["media_id"] for s in scan for u in mapping.release_units(s)})
    # Spine (TODO 8, Decision 4): AniList lists merged with the library —
    # from the cache only, so the frequent library poll never waits on the
    # network. Absent until the first /api/anilist fetch or boot warm-up.
    # No-AniList mode (TODO 17, Decision 6): with no usable token the same
    # spine shape is built from local watch state instead — the mode switch
    # is in place, both directions, and costs no network at all.
    connected = anilist.anilist_connected()
    cached = anilist.anilist_cache_read() if connected else None
    if cached is None and connected:
        # Fresh cache expired (warm-up failed, long session without an
        # AniList tab visit, network down): last-known lists beat a silent
        # local mode (Decision 6). The background refresh loop and the next
        # /api/anilist visit re-freshen it.
        cached = anilist.anilist_cache_stale()
    if cached:
        spine = spine_build(cached["entries"], scan, {link["media_id"] for link in links},
                            bool(anicli.anicli_path()), streaming.stream_missed_ids(), spine_favourites(cached))
        spine["score_format"] = cached.get("score_format") or "POINT_10"  # additive
    elif not connected:
        spine = spine_build_local(scan, curation_all(), streams)
    else:
        # AniList mode with no cache at all (first ever connect): no spine
        # yet (the boot warm-up fills it); the UI renders the plain local
        # grid meanwhile.
        spine = None
    if spine:
        franchise.tag_franchises(spine["entries"])
    continue_row = []
    history = []
    for s in scan + streams:
        for ep in eps_of(s):
            if ep["last_played"]:
                history.append(ep | {"show": s["title"], "show_id": s["id"], "poster": s["poster"]})
            if not ep["watched"] and ep["position"] > 30 and ep["duration"] and ep["position"] / ep["duration"] < 0.92:
                continue_row.append(ep | {"show": s["title"], "show_id": s["id"], "poster": s["poster"]})
    continue_row.sort(key=lambda e: e["last_played"] or "", reverse=True)
    history.sort(key=lambda e: e["last_played"] or "", reverse=True)
    unwatched = {s["id"]: sum(1 for ep in eps_of(s) if not ep["watched"]) for s in scan}
    with database.db() as c:
        mins_row = c.execute(
            """SELECT COALESCE(SUM(CASE WHEN watched=1 THEN duration ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN watched=0 AND last_played IS NOT NULL THEN position ELSE 0 END),0)
               FROM episodes"""
        ).fetchone()
        minutes = int((mins_row[0] + mins_row[1]) // 60)
        # A deleted file's mark whose play moved to its online episode counts there.
        eps_watched = c.execute(
            "SELECT COUNT(*) FROM episodes WHERE watched=1 AND NOT (last_played IS NULL AND"
            " id IN (SELECT key FROM tombstones WHERE kind='moved'))").fetchone()[0]
        this_week = c.execute(
            "SELECT COUNT(*) FROM episodes WHERE watched=1 AND last_played >= datetime('now','-7 days')"
        ).fetchone()[0]
        hidden = dict(c.execute("SELECT show_id, at FROM continue_hidden").fetchall())
    stats = {"episodes_watched": eps_watched, "minutes": minutes, "this_week": this_week}
    with player._active_lock:
        now = None
        if player._active:
            a = next(iter(player._active.values()))
            now = {"episode_id": a["ep_id"], "show": a["show_title"], "label": a["label"],
                   "percent": a.get("percent") or 0, "loading": player.is_loading(a)}
    return {"shows": scan, "continue": continue_row[:20], "history": history,
            # Additive (Decision 81): show id -> when it was taken off Continue
            # watching; the UI hides it until something of it plays after that.
            "continue_hidden": hidden,
            # Additive (TODO 275): entry id -> the next one on its main story,
            # so a finished season hands Home to the next season you have.
            "story_next": franchise.story_next(),
            # Additive: active rewatch runs (ref -> {started_at, done, updated_at}).
            "rewatches": progress.rewatches_all(),
            "hide_spoilers": settings.automation_enabled("hide_spoilers"),  # additive (Decision 57): the first paint needs it
            "vpn": settings.vpn_status(),
            # Legacy fields kept as empty lists since the streaming strip
            # (TODO 18, Decision 18.5). Streamed episodes ride in
            # continue/history above; their shows are `streams`.
            "continue_online": [], "history_online": [],
            "streams": streams, "stream_ready": bool(anicli.anicli_path()),
            # Additive (TODO 324): per-entry playback source choice (local/online).
            "source_prefs": {str(k): v for k, v in streaming.source_prefs_all().items()},
            # Additive: per-entry notification override ('on' / 'mute').
            "notify_prefs": _notify_prefs(),
            # Additive: shows whose new episodes download by themselves.
            "auto_dl": _auto_dl(),
            # Scan health (TODO 23): state = ok/partial/missing/unconfigured;
            # root = ok/changed (configured root differs from the indexed one).
            "scan": dict(scan_state),
            # Tombstones (Decision 17.3): counts so the UI can hint at
            # "returned" rows instead of silently losing history context.
            "tombstones": tombstone_counts(),
            # Unmatched shows (TODO 28 minimal repair): local shows with no
            # shows_meta row — the validated matcher could not confidently
            # match them (or the user cleared a wrong match). Surfaced in
            # the library, fixable via the detail page's manual match.
            "unmatched": [s["title"] for s in scan if not s.get("meta")],
            "spine": spine,
            "playlists": playlists.all_playlists(),  # additive (Decision 64)
            "damage": damage.found(scan),  # additive (Decision 137): damaged files, worst first
            "alpic": alpics.can(),  # additive (Decision 90): a phone may ask the hub for AniList's PNG covers as JPEGs
            "unwatched": unwatched, "stats": stats, "now": now,
            # Metadata-fetch visibility (Elias): additive — the UI shows
            # what the background pass is working on, or that it's idle.
            "meta_pending": metadata._meta_status["pending"],
            "meta_total": metadata._meta_status["total"],  # additive: the bar's whole (TODO 199)
            "meta_running": metadata._meta_status["running"],
            "meta_current": metadata._meta_status["current"],
            "meta_phase": metadata._meta_status["phase"],
            "meta_matching": list(metadata._meta_status["matching"])}  # additive (TODO 222)


def episode_by_id(eid):
    """(show, episode) through the same merged view the UI gets: a disk
    show carries its online episodes, so autoplay walks from the last file
    into the first online episode. A "stream:" id may also name an episode
    on disk by now (that episode is returned) or one of a release nobody
    linked yet (its page's episode)."""
    scan, streams = streaming.library_shows()  # merge_db attaches the watch facts
    for s in scan + streams:
        for ep in eps_of(s):
            if ep["id"] == eid:
                return s, ep
    if eid.startswith("stream:"):
        s = streaming.release_show(streaming.stream_media_id(eid))
        for ep in eps_of(s) if s else ():
            if ep["id"] == eid:
                return s, ep
    return None, None


def media_by_id(show_id):
    """The local show container with this id (sibling of episode_by_id at
    the show level) — used by bulk marks (TODO 6); the watch facts ride
    along (merge_db) so AniList sync sees the real watched state.
    "aid:<id>" is a release's online episodes (the ani-cli bridge)."""
    scan, streams = streaming.library_shows()
    return next((s for s in scan + streams if s["id"] == show_id), None)


def curation_get(ref):
    """Local curation overlay for a spine ref ('aid:<anilist_id>' once
    matched, 'sid:<show_id>' before). Returns None when nothing is stored.
    This is the user's own state — `shows_meta.score` (averageScore) is
    fetched metadata and never read or written here."""
    with database.db() as c:
        row = c.execute(
            "SELECT status, score, favourite, rewatches, started_at, finished_at, prefs, updated_at"
            " FROM curation WHERE ref=?", (ref,)).fetchone()
    if not row:
        return None
    return {"ref": ref, "status": row[0], "score": row[1], "favourite": bool(row[2]),
            "rewatches": row[3] or 0, "started_at": row[4], "finished_at": row[5],
            "prefs": json.loads(row[6]) if row[6] else {}, "updated_at": row[7]}


def curation_set(ref, patch):
    """Create-or-merge a curation row. Known fields change only when present
    in the patch; unknown keys are ignored. Facts stay in `episodes`."""
    updates = {}
    for field in ("status", "score", "favourite", "rewatches", "started_at", "finished_at"):
        if field in patch:
            updates[field] = patch[field]
    if isinstance(patch.get("prefs"), dict):
        updates["prefs"] = json.dumps(patch["prefs"])
    if not updates:
        return curation_get(ref)
    now = util.utc_stamp()
    cols = ["ref", "updated_at"] + list(updates)
    vals = [ref, now] + list(updates.values())
    sets = ", ".join(f"{col}=excluded.{col}" for col in cols[1:])
    with database.db() as c:
        c.execute(f"INSERT INTO curation({','.join(cols)}) VALUES({','.join('?' for _ in cols)})"
                  f" ON CONFLICT(ref) DO UPDATE SET {sets}", vals)
    return curation_get(ref)


def _inside_root(path, real_roots):
    try:
        resolved = path.resolve()
    except OSError:
        return None
    for root in real_roots:
        try:
            resolved.relative_to(root)
            if resolved != root:
                return root
        except ValueError:
            pass
    return None


def _prune_empty_dirs(folder, root):
    """Remove empty show/season folders up to (never including) the library root."""
    cur = folder
    while True:
        try:
            if cur.resolve() == root:
                return
            cur.rmdir()
        except OSError:
            return
        cur = cur.parent


def storage():
    """What the Library's Storage page shows (Decision 136): bytes on disk per
    local episode (every version, plus its .vtt, exactly what deleting it
    frees) and the space on the drives that hold the library folders. Each
    drive counts once, however many folders sit on it."""
    eps = {}
    for s in scan_library():
        for ep in eps_of(s):
            paths = [p for p in map(abs_path, damage.rels_of(ep)) if p is not None]
            size = 0
            # A set: two versions named alike (E01.mkv, E01.mp4) share one .vtt.
            for x in {x for p in paths for x in (p, p.with_suffix(".vtt"))}:
                try:
                    size += x.stat().st_size
                except OSError:
                    pass
            if size:
                eps[ep["id"]] = size
    drives = {}
    for _, r in roots():
        try:
            u = shutil.disk_usage(r)
            drives[r.stat().st_dev] = (u.total, u.free)
        except OSError:
            pass  # an unplugged drive
    return {"ok": True, "episodes": eps, "total": sum(t for t, _ in drives.values()),
            "free": sum(f for _, f in drives.values())}


def _online_twins(scan, ids):
    """{local episode id: (AniList id, number, "stream:" id)}: the online
    episode that takes a file's place on the show page once the file is gone.
    Left out where the page would show none (pages.entry_slots)."""
    merge_db(scan)
    links = {link["media_id"]: link for link in streaming.stream_links_all()}
    missed = streaming.stream_missed_ids() if anicli.anicli_path() else None
    out = {}
    for s in scan:
        for u in mapping.release_units(s):
            mid = u["media_id"]
            for ep, n in u["eps"]:
                if ep["id"] not in ids:
                    continue
                if mid in links:
                    token = next((t for t in links[mid]["episodes"] if streaming._stream_num(t) == n), None)
                else:
                    token = str(n) if missed is not None and mid not in missed else None
                if token is not None:
                    out[ep["id"]] = (mid, n, f"stream:{mid}:{token}")
    return out


def _hand_over(twins):
    """Deleted files' progress goes to their online episodes, so the show
    page reads the same after the delete: an older stop point of the online
    copy must not turn a finished episode back into a half-watched one.
    Watched when either was, the rest from the one played last (as
    pages.entry_slots). The file's own row keeps only its mark (a new
    download is still watched); its play moved, or History and the stats
    would have it twice."""
    cols = "SELECT watched, position, duration, last_played FROM episodes WHERE id=?"
    with database.db() as c:
        for eid, (mid, n, sid) in twins.items():
            mine = c.execute(cols, (eid,)).fetchone()
            if not mine or not (mine[0] or mine[1] or mine[3]):
                continue  # never touched
            twin = c.execute(cols, (sid,)).fetchone()
            last = max([r for r in (mine, twin) if r], key=lambda r: r[3] or "")
            c.execute("""INSERT INTO episodes(id, watched, position, duration, last_played, show_id, label)
                         VALUES(?,?,?,?,?,?,?)
                         ON CONFLICT(id) DO UPDATE SET watched=excluded.watched, position=excluded.position,
                         duration=excluded.duration, last_played=excluded.last_played""",
                      (sid, int(bool(mine[0] or (twin and twin[0]))), *last[1:], f"aid:{mid}", f"E{n}"))
            c.execute("UPDATE episodes SET position=0, duration=0, last_played=NULL WHERE id=?", (eid,))
            c.execute("INSERT OR IGNORE INTO tombstones(kind, key, ts) VALUES('moved', ?, ?)", (eid, util.utc_stamp()))


def delete_episode_files(episode_ids, dry_run=False):
    """Delete every version of the given local episodes (plus ani-cli's
    matching .vtt sidecars). Keeps watched marks, stop points and AniList progress;
    refuses anything outside the configured library folders. With dry_run=True,
    returns the exact file count and byte size on disk without deleting, and
    the names of the files where an episode has more than one ("versions")."""
    want = {str(x) for x in (episode_ids or []) if isinstance(x, str) and x}
    if not want:
        return {"error": "No episodes selected."}
    real_roots = []
    for _, r in roots():
        try:
            if r.is_dir():
                real_roots.append(r.resolve())
        except OSError:
            pass
    if not real_roots:
        return {"error": "No library folder is accessible right now."}
    scan = scan_library()
    matched = []
    for s in scan:
        for sea in s.get("seasons", ()):
            for ep in sea.get("episodes", ()):
                if ep.get("id") in want:
                    matched.append(ep)
    if not matched:
        return {"error": "No local files found for those episodes."}
    twins = {} if dry_run else _online_twins(scan, {ep["id"] for ep in matched})  # read while the files are there
    gone = set()
    deleted_eps = 0
    deleted_files = 0
    sub_files = 0
    freed_bytes = 0
    errors = []
    prune = []
    versions = []
    vtts = set()  # two versions named alike (E01.mkv, E01.mp4) share one
    for ep in matched:
        rels = damage.rels_of(ep)
        names, failed = [], len(errors)
        for rel in rels:
            p = abs_path(rel)
            if p is None:
                continue
            root = _inside_root(p, real_roots)
            if root is None or p.is_symlink() or not p.is_file():
                errors.append(f"Skipped {p.name}: not a regular file inside your library.")
                continue
            try:
                size = p.stat().st_size
                if not dry_run:
                    p.unlink()
                    prune.append((p.parent, root))
                freed_bytes += size
                deleted_files += 1
                names.append(p.name)
                # Clean up the matching .vtt subtitle ani-cli -d saves beside the video.
                vtt = p.with_suffix(".vtt")
                if vtt not in vtts and not vtt.is_symlink() and vtt.is_file() \
                        and _inside_root(vtt, real_roots) is not None:
                    vtts.add(vtt)
                    try:
                        freed_bytes += vtt.stat().st_size
                        if not dry_run:
                            vtt.unlink()
                        sub_files += 1
                    except OSError:
                        pass
            except PermissionError:
                errors.append(f"Could not delete {p.name} — close it in the player first.")
            except OSError as e:
                errors.append(f"Could not delete {p.name}: {e}")
        if names and len(errors) == failed:  # an episode with a version left isn't gone
            deleted_eps += 1
            gone.add(ep["id"])
        if len(names) > 1:
            versions += names
    if dry_run:
        if not deleted_files:
            return {"error": errors[0] if errors else "No local files found for those episodes."}
        return {"ok": True, "dry_run": True, "episodes": deleted_eps, "files": deleted_files,
                "subs": sub_files, "bytes": freed_bytes, **({"versions": versions} if versions else {})}
    _hand_over({eid: t for eid, t in twins.items() if eid in gone})
    for folder, root in prune:
        _prune_empty_dirs(folder, root)
    if deleted_files:
        with _scan_lock:
            _scan_memo["sig"] = None
    if not deleted_files:
        return {"error": errors[0] if errors else "Could not delete any files."}
    return {"ok": True, "deleted": deleted_eps, "files": deleted_files,
            "freed_bytes": freed_bytes, **({"errors": errors} if errors else {})}
