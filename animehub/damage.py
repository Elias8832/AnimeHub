"""Damaged episodes on disk: found by themselves, downloaded again only as the
same version (Decision 137).

Finding: an .mp4's own index says how long picture and sound run and where
pieces are missing, so a file is checked without reading it through (about
3 ms each). Which files stop early is worked out from the rest of their season
and AniList's episode length.

Downloading again: a file rarely says what language it is in, so the new copy
has to prove that it is the same version before it takes the old one's place:
the sound must match, and so must the lower part of the picture, where burnt-in
subtitles are. A dub, German subtitles or another cut never replace a file.
Where that can't be proven (the old file doesn't open, no ffmpeg) the user says
which version it is. The old file stays until then, whatever happens."""

import hashlib
import json
import math
import os
import re
import struct
import subprocess
import threading
import time
from array import array
from pathlib import Path
from statistics import median

from . import database, library, mapping, streaming, subread, subtitles, system, util
from .config import config

SHORT, SHORT_BY = 0.8, 180    # under 80 % of its season's length and 3 minutes less: it stops early
GAP = 3                       # seconds of picture and sound missing at one spot
GAP_ONE = 10                  # of only one of them: shorter ones are how some sites cut their files
ENDS = 20                     # picture and sound end this far apart
FRESH = 600                   # a file written this recently may still be on its way
MAX_INDEX = 64 * 1024 * 1024
MP4 = (".mp4", ".m4v", ".mov")
MKV = (".mkv", ".webm")
MODES = ("sub", "dub")
FOLDER = ".animehub-again"    # beside the episode; the scan skips names with a dot

_lock = threading.Lock()
_known = {}                   # path -> (size, mtime_ns, info)
_marks = {}                   # (size, mtime_ns) -> {"mode", "how", "note", "hidden"}
_loaded = {"db": None}
_files = {"rels": [], "gen": 0}
_worker = {"thread": None, "started": False, "timer": None}
_gen = [0]                    # goes up with every result, so found() knows to look again
_told = [0]                   # goes up when the page has something new to show
_memo = {"key": None, "rows": []}


# --- one file -----------------------------------------------------------------

def _boxes(b, at, end):
    while at + 8 <= end:
        size, kind = struct.unpack_from(">I4s", b, at)
        head = 8
        if size == 1 and at + 16 <= end:
            size, head = struct.unpack_from(">Q", b, at + 8)[0], 16
        elif size == 0:
            size = end - at
        if size < head:
            return
        yield kind, at + head, min(at + size, end)
        at += size


def _index(path):
    """(the moov box or None, whether the file ends before its own data does)."""
    total, at, moov, cut = os.path.getsize(path), 0, None, False
    with open(path, "rb") as f:
        while at + 8 <= total:
            f.seek(at)
            head = f.read(16)
            size, kind = struct.unpack(">I4s", head[:8])
            if size == 1 and len(head) == 16:
                size = struct.unpack(">Q", head[8:])[0]
            elif size == 0:
                size = total - at
            if size < 8:
                break
            cut = cut or at + size > total
            if kind == b"moov" and size <= MAX_INDEX and at + size <= total:
                f.seek(at)
                moov = f.read(size)
            at += size
    return moov, cut


def _track(b, at, end):
    t = {"kind": None, "scale": 1, "secs": 0.0, "gaps": [], "lang": None, "height": 0}
    times = ()

    def walk(at, end):
        nonlocal times
        for kind, a, z in _boxes(b, at, end):
            if kind in (b"mdia", b"minf", b"stbl"):
                walk(a, z)
            elif kind == b"tkhd":
                t["height"] = struct.unpack_from(">I", b, z - 4)[0] >> 16
            elif kind == b"hdlr":
                t["kind"] = b[a + 8:a + 12].decode("latin-1")
            elif kind == b"mdhd":
                long = b[a] == 1
                t["scale"] = struct.unpack_from(">I", b, a + (20 if long else 12))[0] or 1
                code = struct.unpack_from(">H", b, a + (32 if long else 20))[0]
                t["lang"] = "".join(chr(0x60 + (code >> s & 31)) for s in (10, 5, 0))
            elif kind == b"stts":
                n = struct.unpack_from(">I", b, a + 4)[0]
                times = struct.unpack_from(">%dI" % (2 * n), b, a + 8)
    walk(at, end)
    pos = 0
    for n, step in zip(times[::2], times[1::2]):
        if step >= GAP * t["scale"]:
            # The frame before a hole "lasts" until the next one that is there.
            t["gaps"] += [[round((pos + i * step) / t["scale"], 1), round(step / t["scale"], 1)] for i in range(min(n, 50))]
        pos += n * step
    t["secs"] = pos / t["scale"]
    return t


def _mkv_cut(path):
    """A Matroska file says how big it is: None when it isn't one or doesn't say."""
    with open(path, "rb") as f:
        b = f.read(4096)
    if b[:4] != b"\x1aE\xdf\xa3":
        return None

    def size(at):
        n = 9 - b[at].bit_length() if b[at] else 9
        if n > 8:
            return 0, None
        v = int.from_bytes(b[at:at + n], "big") & ((1 << 7 * n) - 1)
        return n, None if v == (1 << 7 * n) - 1 else v
    n, head = size(4)
    if head is None:
        return None
    at = 4 + n + head
    if b[at:at + 4] != b"\x18S\x80g":
        return None
    n, body = size(at + 4)
    return None if body is None else at + 4 + n + body > os.path.getsize(path)


def _loud(path, at):
    """Seconds after `at` that aren't silence, or None when nothing here can say."""
    exe = system.find_program("ffmpeg")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-nostdin", "-v", "info", "-ss", "%.1f" % at, "-i", "file:" + str(path), "-vn",
                            "-af", "silencedetect=n=-50dB:d=1", "-f", "null", "-"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, errors="replace", timeout=60, **system.quiet())
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode:
        return None
    return sum(float(x) for x in re.findall(r"silence_duration: ([\d.]+)", r.stderr))


def inspect(path):
    """What is in a video file: {"state": "ok" / "broken" / "cut" / "unknown",
    "secs", "gaps": [[at, seconds, "av"/"v"/"a"]], "height", "langs", "tracks",
    "texts"}. "unknown": a format this can't look into, never called damaged."""
    ext = os.path.splitext(str(path))[1].lower()
    try:
        if ext in MKV:
            return {"state": "cut" if _mkv_cut(path) else "unknown"}
        if ext not in MP4:
            return {"state": "unknown"}
        with open(path, "rb") as f:
            start = f.read(12)
        if start[4:8] not in (b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"styp") and any(start):
            return {"state": "unknown"}  # another format under this name: players open it all the same
        b, cut = _index(path)
        if b is None:
            return {"state": "broken"}
        if cut:
            return {"state": "cut"}
        tops = list(_boxes(b, 8, len(b)))
        if any(k == b"mvex" for k, _, _ in tops):
            return {"state": "unknown"}  # its times are spread over the file
        tracks = [_track(b, a, z) for k, a, z in tops if k == b"trak"]
    except (OSError, struct.error, IndexError, ValueError):
        return {"state": "unknown"}
    pic = next((t for t in tracks if t["kind"] == "vide" and t["secs"]), None)
    snd = next((t for t in tracks if t["kind"] == "soun" and t["secs"]), None)
    if not pic:
        return {"state": "unknown"}
    out = {"state": "ok", "secs": round(max(pic["secs"], snd["secs"] if snd else 0), 1), "gaps": [],
           "height": pic["height"], "langs": [t["lang"] for t in tracks if t["kind"] == "soun"],
           "texts": sum(t["kind"] in ("sbtl", "text", "subt") for t in tracks)}
    if not snd:
        return out
    left = list(snd["gaps"])
    for at, n in pic["gaps"]:
        both = next((g for g in left if abs(g[0] - at) <= 5), None)
        if both:
            left.remove(both)
            out["gaps"].append([at, min(n, both[1]), "av"])
        elif n >= GAP_ONE:
            out["gaps"].append([at, n, "v"])
    out["gaps"] += [[at, n, "a"] for at, n in left if n >= GAP_ONE]
    if pic["secs"] - snd["secs"] >= ENDS:
        out["gaps"].append([round(snd["secs"], 1), round(pic["secs"] - snd["secs"], 1), "a"])
    elif snd["secs"] - pic["secs"] >= ENDS:
        # Usually just silence after the credits (Mugen Train: 220 s of it).
        quiet = _loud(path, pic["secs"])
        if quiet is not None and snd["secs"] - pic["secs"] - quiet >= GAP_ONE:
            out["gaps"].append([round(pic["secs"], 1), round(snd["secs"] - pic["secs"], 1), "v"])
    return out


def problem(info, length=None):
    """What is wrong with a file, or None: {"kind": "broken" / "cut" / "short"
    (secs of `of`) / "gap", "video", "audio" (secs missing at `at`, `n` spots)}."""
    if info["state"] in ("broken", "cut"):
        return {"kind": info["state"]}
    if info["state"] != "ok":
        return None
    if length and info["secs"] < SHORT * length and length - info["secs"] >= SHORT_BY:
        return {"kind": "short", "secs": info["secs"], "of": round(length)}
    if info["gaps"]:
        at, secs, what = max(info["gaps"], key=lambda g: g[1])
        return {"kind": {"av": "gap", "v": "video", "a": "audio"}[what], "at": at, "secs": secs, "n": len(info["gaps"])}
    return None


def _same_problem(a, b):
    """The new copy has the old one's damage: that is the site's own file."""
    return bool(a and b) and a["kind"] == b["kind"] and abs(a.get("secs", 0) - b.get("secs", 0)) <= 5 \
        and abs(a.get("at", 0) - b.get("at", 0)) <= 5


# --- what is remembered -------------------------------------------------------

def _load():
    if _loaded["db"] == config.DB:
        return
    with _lock:
        if _loaded["db"] == config.DB:
            return
        _known.clear()
        _marks.clear()
        try:
            with database.db() as c:
                for path, size, mtime, info in c.execute("SELECT path, size, mtime, info FROM file_checks"):
                    _known[path] = (size, mtime, json.loads(info))
                for size, mtime, mode, how, note, hidden in c.execute(
                        "SELECT size, mtime, mode, how, note, hidden FROM file_marks"):
                    _marks[(size, mtime)] = {"mode": mode, "how": how, "note": note, "hidden": bool(hidden)}
        except Exception as e:
            util.log("reading file checks failed: %s" % e)
        _loaded["db"] = config.DB
        _gen[0] += 1


def _keep(path, size, mtime, info):
    _known[str(path)] = (size, mtime, info)
    _gen[0] += 1
    with database.db() as c:
        c.execute("INSERT OR REPLACE INTO file_checks(path, size, mtime, info) VALUES(?,?,?,?)",
                  (str(path), size, mtime, json.dumps(info)))


def mark(path, **what):
    """Keep something about this very file: which version it is, or that it is
    fine as it is. By size and time, so a rename doesn't lose it and a new
    file in its place starts clean."""
    _load()
    st = os.stat(path)
    key = (st.st_size, st.st_mtime_ns)
    row = {"mode": None, "how": None, "note": None, "hidden": False, **_marks.get(key, {}), **what}
    _marks[key] = row
    _gen[0] += 1
    _told[0] += 1
    with database.db() as c:
        c.execute("INSERT OR REPLACE INTO file_marks(size, mtime, mode, how, note, hidden) VALUES(?,?,?,?,?,?)",
                  (*key, row["mode"], row["how"], row["note"], int(row["hidden"])))


def downloaded(path, mode):
    """The app fetched this file itself, so its version is known for good."""
    try:
        if mode in MODES:
            mark(path, mode=mode, how="download")
    except Exception as e:
        util.log("remembering a download failed: %s" % e)


# --- checking the library -----------------------------------------------------

def rels_of(ep):
    return [f["path"] for f in ep.get("files") or () if f.get("path")] or ([ep["rel"]] if ep.get("rel") else [])


def scan_done(shows):
    """A fresh library scan: new and changed files get checked in the background."""
    with _lock:
        _files["rels"] = [r for s in shows for ep in library.eps_of(s) for r in rels_of(ep)]
        _files["gen"] += 1
    _kick()


def start():
    _worker["started"] = True
    _kick()


def _kick():
    if not _worker["started"] or config.LIBRARY is None:
        return
    with _lock:
        if _worker["thread"] and _worker["thread"].is_alive():
            return
        _worker["thread"] = threading.Thread(target=_work, daemon=True)
        _worker["thread"].start()


def _work():
    seen = -1
    while True:
        with _lock:
            if _files["gen"] == seen:
                _worker["thread"] = None
                return
            seen, rels = _files["gen"], _files["rels"]
        try:
            if check(rels):
                # Files still being written are looked at again once they had time to finish.
                with _lock:
                    if _worker["timer"]:
                        _worker["timer"].cancel()
                    _worker["timer"] = threading.Timer(FRESH, lambda: (_files.update(gen=_files["gen"] + 1), _kick()))
                    _worker["timer"].daemon = True
                    _worker["timer"].start()
        except Exception as e:
            util.log("checking episode files failed: %s" % e)


def check(rels):
    """Look at every file not checked yet. True when some are too new to say."""
    _load()
    waiting, before = False, _gen[0]
    for rel in rels:
        path = library.abs_path(rel)
        try:
            st = os.stat(path)
        except (OSError, TypeError):
            continue
        texts_changed(path)
        hit = _known.get(str(path))
        if hit and hit[:2] == (st.st_size, st.st_mtime_ns):
            continue
        info = inspect(path)
        if info["state"] in ("broken", "cut") and time.time() - st.st_mtime < FRESH:
            waiting = True
            continue
        try:
            now = os.stat(path)
        except OSError:
            continue
        if (now.st_size, now.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            waiting = True
            continue
        _keep(path, st.st_size, st.st_mtime_ns, info)
    _told[0] += _gen[0] != before
    return waiting


def texts_changed(path):
    """Look at the subtitle file a download has beside it, if it is new: whether
    it holds speech or only the signs (Decision 161). Kept like a video's check."""
    sub = path.with_suffix(".vtt")
    try:
        st = sub.stat()
        hit = _known.get(str(sub))
        if path.suffix.lower() in MP4 and not (hit and hit[:2] == (st.st_size, st.st_mtime_ns)):
            _keep(sub, st.st_size, st.st_mtime_ns, {"state": subread.kind(subread.parse(subtitles.decode_subtitle_bytes(sub.read_bytes())))})
    except OSError:
        pass  # most files have none


def _only_signs(rel, info, mode):
    """Its subtitle file translates only the writing in the picture, and it
    isn't a dub, where that is all there should be."""
    sub = _known.get(str(library.abs_path(rel).with_suffix(".vtt")))
    return bool(sub and sub[2]["state"] == "signs" and info["state"] == "ok" and not info.get("texts")
                and (mode or guess(rel, info)) not in ("dub", "other") and library.abs_path(rel).with_suffix(".vtt").is_file())


def stamp():
    """Changes when the page should ask for the list again."""
    return _told[0]


def _minutes():
    """AniList's episode length per entry, in minutes."""
    with database.db() as c:
        return {r[0]: r[1] for r in c.execute("SELECT id, json_extract(data, '$.duration') FROM media") if r[1]}


# Words in a file or folder name that say it isn't what the site has.
_OTHER = re.compile(r"(?<![a-z])(ger(man)?|deutsch|french|fran[cç]ais|vostfr|vf|ital?(iano?)?|spanish|espa[nñ]ol|latino|"
                    r"castellano|portugu[eê]s|dublado|legendado|polish|polski|russian|turkish|t[uü]rk[cç]e|arabic|hindi|"
                    r"multi|dual[ ._-]?audio)(?![a-z])|(ger|de|fr|ita|esp?|pt|br|pl|ru)[ ._-]?(dub|sub)(?![a-z])", re.I)


def guess(rel, info):
    """What a file's name and tracks hint at: "sub", "dub", "other" or None.
    Never enough to replace it, only what is tried or offered first."""
    langs = {x for x in info.get("langs") or () if x not in ("und", "```", None)}
    # Several sound tracks or subtitles inside: more than a download has.
    if _OTHER.search(rel) or len(info.get("langs") or ()) > 1 or info.get("texts") or langs - {"jpn", "eng", "chi", "zho"}:
        return "other"
    if re.search(r"(?<![a-z])dub", rel, re.I) or "eng" in langs:
        return "dub"
    return "sub" if "jpn" in langs else None


# The commonest words tell a subtitle file's language.
_WORDS = {k: set(v.split()) for k, v in {
    "English": "the you and is what it's i'm that don't of",
    "German": "ich und nicht das ist du der die es ein",
    "French": "je vous est pas les et une que des dans",
    "Spanish": "que no el es los una por la qué está",
    "Italian": "che non il è di sono una per ho ma",
    "Portuguese": "que não você é uma isso eu os com está"}.items()}
_CUE = re.compile(r"(?:(\d+):)?(\d+):(\d+)[.,]\d+\s*-->")
_texts = {}  # subtitle file -> ((size, mtime), language, seconds of its lines)


def _text(path):
    """(language, when its lines start) of the subtitle file beside a video;
    (None, []) without one, language None when it can't be told."""
    for ext in (".vtt", ".srt", ".ass"):
        sub = path.with_suffix(ext)
        try:
            st = sub.stat()
            hit = _texts.get(str(sub))
            if not hit or hit[0] != (st.st_size, st.st_mtime_ns):
                with open(sub, "rb") as f:
                    raw = f.read(200000).decode("utf-8", "replace")
                words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", re.sub(r"<[^>]*>|\{[^}]*\}", "", raw).lower().replace("\u2019", "'"))
                share = {k: sum(w in v for w in words) / max(1, len(words)) for k, v in _WORDS.items()}
                best = max(share, key=share.get)
                lang = best if len(words) >= 40 and share[best] >= .08 else None
                hit = _texts[str(sub)] = ((st.st_size, st.st_mtime_ns), lang,
                                          [int(h or 0) * 3600 + int(m) * 60 + int(x) for h, m, x in _CUE.findall(raw)])
            return hit[1], hit[2]
        except OSError:
            continue
    return None, []


def _says(rel, info, mark):
    """What is known about a file: ("sub" / "dub" / "other" / None, its
    subtitles' language). English subtitles mean "sub" unless it says dub."""
    lang = _text(library.abs_path(rel))[0]
    hint = mark.get("mode") or guess(rel, info)
    if hint != "dub" and lang and lang != "English":
        hint = "other"
    return hint or ("sub" if lang else None), lang


def _near(ep, files):
    """What the season's other episodes are, and the nearest one to listen
    to: {"n", "sub", "dub", "other", "lang", "ep", "ver", "number", "at"}."""
    out, langs, play = {"n": 0, "sub": 0, "dub": 0, "other": 0, "lang": None}, [], []
    for sea, other, i, rel, k in files:
        if other["id"] == ep["id"] or not k or k[2]["state"] != "ok":
            continue
        out["n"] += 1
        hint, lang = _says(rel, k[2], _marks.get(k[:2]) or {})
        if hint:
            out[hint] += 1
        if hint == "other" and lang:
            langs.append(lang)
        play.append((abs((other["number"] or 0) - (ep["number"] or 0)), i, other, rel, k[2]["secs"]))
    if langs:
        out["lang"] = max(set(langs), key=langs.count)
    if play:
        _, i, other, rel, secs = min(play, key=lambda x: x[:2])
        lines = [t for t in _text(library.abs_path(rel))[1] if .2 * secs < t < .8 * secs]
        # Where most is said, so it can be heard at once.
        at = max(lines, key=lambda t: sum(t <= x < t + 20 for x in lines)) if lines else .4 * secs
        out.update(ep=other["id"], ver=i, number=other["number"], at=round(at))
    return out


def _provable(info):
    return info["state"] == "ok" and info["secs"] >= 60 and bool(system.find_program("ffmpeg"))


def found(scan=None):
    """Every damaged file, worst first. `ask`: only the user can say which
    version it is; `can`: the app knows which online episode it would be.
    `scan`: the library after merge_db, when the caller has it already."""
    _load()
    fresh = scan is None
    if fresh:
        scan = library.scan_library()
    key = (library._scan_memo["sig"], _gen[0], int(time.time() // 60))
    if _memo["key"] == key:
        return _memo["rows"]
    if not _known:
        return []
    if fresh:
        library.merge_db(scan)
    minutes, rows = _minutes(), []
    for s in scan:
        entry = {ep["id"]: (u["media_id"], n) for u in mapping.release_units(s) for ep, n in u["eps"]}
        groups = {}
        for sea in s["seasons"]:
            for ep in sea["episodes"]:
                mid = entry.get(ep["id"], (None, None))[0]
                groups.setdefault(mid or "%s|%s" % (sea["season"], sea["label"]), []).append((sea, ep))
        for mid, eps in groups.items():
            files = [(sea, ep, i, rel, _known.get(str(library.abs_path(rel))))
                     for sea, ep in eps for i, rel in enumerate(rels_of(ep))]
            lens = [k[2]["secs"] for *_, k in files if k and k[2]["state"] == "ok"]
            says = ([median(lens)] if len(lens) >= 3 else []) + ([minutes[mid] * 60] if mid in minutes else [])
            for sea, ep, i, rel, k in files:
                if not k:
                    continue
                m = _marks.get(k[:2]) or {}
                p = problem(k[2], min(says) if says else None) or (
                    {"kind": "signs"} if _only_signs(rel, k[2], m.get("mode")) else None)
                if not p:
                    continue
                to, n = entry.get(ep["id"], (None, None))
                near = _near(ep, files)
                if p["kind"] == "signs" and not m.get("mode") and max(near["dub"], near["other"]) > near["sub"]:
                    continue
                hint, text = _says(rel, k[2], {})
                if not hint:  # the season's other episodes are the next best guess
                    hint = max(("sub", "dub", "other"), key=near.get)
                    hint = hint if near[hint] else None
                known = m.get("how") in ("user", "download")
                rows.append({"ep": ep["id"], "path": rel, "ver": i, "show_id": s["id"], "season": sea["label"],
                             "number": ep["number"], "media_id": to, "n": n, **p, "dur": k[2].get("secs"),
                             "can": bool(to and n and streaming.disk_ep(ep)), "mode": m.get("mode"), "guess": hint,
                             "text": text, "near": near,
                             "ask": p["kind"] != "signs" and (m.get("note") in ("version", "unsure") or (not known and (hint == "other" or not _provable(k[2])))),
                             "note": m.get("note"), "hidden": bool(m.get("hidden"))})
    order = {"broken": 0, "cut": 1, "short": 2, "signs": 3}
    rows.sort(key=lambda r: (order.get(r["kind"], 4), r["secs"] / r["of"] if r["kind"] == "short" else -r.get("secs", 0)))
    _memo.update(key=key, rows=rows)
    return rows


def _row(path):
    return next((r for r in found() if r["path"] == path), None)


# --- is it the same version? --------------------------------------------------

RATE, STEP = 8000, 160        # sound as one loudness value per 20 ms
SPOTS, SPOT, SLACK = 12, 12, 3
W, H = 192, 108


def _ffmpeg(args):
    try:
        return subprocess.run([system.find_program("ffmpeg"), "-nostdin", "-v", "error", *args, "-"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=60, **system.quiet()).stdout
    except (OSError, TypeError, subprocess.SubprocessError):
        return b""


def _sound(path, at, secs):
    raw = _ffmpeg(["-ss", "%.2f" % at, "-i", "file:" + str(path), "-t", str(secs), "-vn", "-ac", "1",
                   "-ar", str(RATE), "-f", "s16le"])
    a = array("h")
    a.frombytes(raw[:len(raw) // 2 * 2])
    return [math.log10(1 + sum(map(abs, a[i:i + STEP])) / STEP) for i in range(0, len(a) - STEP + 1, STEP)]


def _alike(x, y):
    """How alike two stretches of loudness are, -1 to 1; None for silence."""
    n = len(x)
    mx, my = sum(x) / n, sum(y) / n
    sx, sy = sum((a - mx) ** 2 for a in x), sum((b - my) ** 2 for b in y)
    if sx < n * 1e-3 or sy < n * 1e-3:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / math.sqrt(sx * sy)


def _best(x, y, lags):
    """The best of two passes over where x could sit in y: (how alike, where)."""
    def best(lags):
        return max(((v, k) for k in lags for v in [_alike(x, y[k:k + len(x)])] if v is not None), default=None)
    hit = best(lags)
    return hit and best(range(max(0, hit[1] - 5), min(len(y) - len(x), hit[1] + 6)))


def _spot(old, new, at, lag=0):
    """(how alike the sound is there, how many seconds later the new one has it)."""
    x, y = _sound(old, at, SPOT), _sound(new, at + lag - SLACK, SPOT + 2 * SLACK)
    room = len(y) - len(x)
    if len(x) < SPOT * 45 or room < 50:
        return None
    hit = _best(x, y, range(0, room, 5))
    return hit and (hit[0], lag + hit[1] * STEP / RATE - SLACK)


def _further(old, whole, at, lag):
    """The same, anywhere later in the new copy: minutes can be cut out of the
    middle of a damaged file, with everything after them moved up."""
    x = _sound(old, at, SPOT)
    if len(x) < SPOT * 45:
        return None
    hit = _best(x, whole, range(int((at + lag) * RATE / STEP), len(whole) - len(x), 5))
    return hit and (hit[0], hit[1] * STEP / RATE - at)


def _pictures(path, at):
    raw = _ffmpeg(["-ss", "%.2f" % at, "-i", "file:" + str(path), "-t", "3", "-an",
                   "-vf", "fps=1,scale=%d:%d,format=gray" % (W, H), "-f", "rawvideo"])
    return [raw[i:i + W * H] for i in range(0, len(raw) // (W * H) * (W * H), W * H)]


def _apart(a, b, top, bottom, left=0, right=W):
    total = sum(abs(p - q) for y in range(top, bottom) for p, q in zip(a[y * W + left:y * W + right], b[y * W + left:y * W + right]))
    return total / ((bottom - top) * (right - left))


def compare(old, new, info, new_info):
    """"same", "sound" (another language or episode), "picture" (other
    subtitles or another version) or "unsure". One spot may be off, no more:
    a dub shares the music, so most of an opening matches it too. Measured:
    the same version scores 1.00 everywhere, a dub 0.10 to 0.48; the same
    subtitles differ by 0 to 1, German ones by 5 to 30."""
    end = min(info["secs"], new_info["secs"]) - SPOT - SLACK - 2
    spots = [SLACK + 2 + (end - SLACK - 2) * i / (SPOTS - 1) for i in range(SPOTS)] if end > SLACK + 2 else []
    holes = [(g[0], g[0] + g[1]) for g in info["gaps"]]
    spots = [at for at in spots if not any(a - SPOT - SLACK < at < b + SLACK for a, b in holes)]
    hits, lag, whole = [], 0, None
    for at in spots:
        hit = _spot(old, new, at, lag)
        if hit and hit[0] < .85 and new_info["secs"] - info["secs"] > lag + SLACK:
            whole = whole or _sound(new, 0, math.ceil(new_info["secs"]))
            far = _further(old, whole, at, lag)
            if far and far[0] >= .95:  # stricter: with this many places to look, a dub came to .94 once
                while hits and hits[-1][1] < .85 and hits[-1][0] > at - SPOT:
                    hits.pop()  # it lay across the cut
                hit, lag = far, far[1]
        if hit:
            hits.append((at, *hit))
    return _verdict(hits, [d for at, v, lag in hits if v >= .85 for d in _differ(old, new, at, lag)])


def _differ(old, new, at, lag):
    """How far the pictures at a spot are apart: (above the subtitles, how
    much more where they are)."""
    out = []
    for a, b in zip(_pictures(old, at + 1), _pictures(new, at + 1 + lag)):
        top = _apart(a, b, 8, 64)
        out.append((top, _apart(a, b, 78, 104, 30, 162) - top))
    return out


def _verdict(hits, shots):
    if len(hits) < 4:
        return "unsure"
    if sum(v < .85 for _, v, _ in hits) > 1:
        return "sound"
    if len(shots) < 8:
        return "unsure"
    if median(t for t, _ in shots) > 10 or sum(x > 4 for _, x in shots) > .12 * len(shots):
        return "picture"
    return "same"


# --- download again -----------------------------------------------------------

STAYS = {
    "version": "Not the same version as your file, so yours stays.",
    "site": "The site's copy has the same damage, so your file stays.",
    "unsure": "Couldn't tell if it's the same version, so your file stays.",
    "damaged": "The new copy is damaged too, so your file stays.",
    "small": "Only a smaller picture was found, so your file stays.",
    "nosubs": "No server has full subtitles for it yet.",
    "silent": "No server answered. Try again later.",
    "locked": "Your file is in use. Close the player, then try again.",
}


def fix(paths, mode=None):
    """Queue damaged files for a new copy. Those only the user can name the
    version of come back in "ask" until `mode` says it."""
    from . import downloader
    err = downloader.not_ready()
    if err:
        return err
    if mode:
        for r in [r for p in paths for r in [_row(p)] if r and r["note"] != "other"]:
            mark(library.abs_path(r["path"]), mode=mode, how="user", note=None)
    jobs, ask = [], []
    for p in paths:
        r = _row(p)
        if not r or not r["can"] or r["note"] == "other":
            continue  # the user said the site doesn't have this version
        if r["ask"]:
            ask.append(p)
            continue
        show = next((s for s in library.scan_library() if s["id"] == r["show_id"]), None)
        jobs.append((r, show))
    queued = downloader.enqueue_fixes([{
        "media_id": r["media_id"], "token": str(r["n"]), "mode": r["mode"], "show": _title(r, show), "show_id": r["show_id"],
        "dest": str(library.abs_path(r["path"]).parent / FOLDER), "fix": {"path": r["path"], "ep": r["ep"], "n": r["n"]},
        **({"mode": "sub", "fix": {"path": r["path"], "ep": r["ep"], "n": r["n"], "subs": True}} if r["kind"] == "signs" else {}),
    } for r, show in jobs])
    if not queued and not ask:
        return {"error": "Nothing to download again here."}
    return {"ok": True, "queued": queued, "ask": ask}


def answer(paths, op):
    """The user's word on damaged files: "hide" them from the list, "show" them
    again, or "other": a version the site doesn't have, never to be replaced."""
    rows = [r for p in paths for r in [_row(p)] if r]
    if not rows:
        return {"error": "This file has changed. Look again."}
    try:
        for r in rows:
            what = {"hidden": op != "show"}
            if op == "other":
                what.update(note="other", mode=None, how=None)
            elif op == "show" and r["note"] == "other":
                what["note"] = None
            mark(library.abs_path(r["path"]), **what)
    except OSError:
        return {"error": "The file isn't there any more."}
    return {"ok": True}


def _title(r, show):
    with database.db() as c:
        row = c.execute("SELECT title FROM shows_meta WHERE show_id=?", (r["show_id"],)).fetchone()
    return (row and row[0]) or (show or {}).get("title") or r["path"].split("/")[0]


def begin(job):
    """The episode online for a job: (link, its name there). Sets which
    version is tried first."""
    from . import anicli
    old = library.abs_path(job["fix"]["path"])
    if old is None or not old.is_file():
        raise anicli.AniCliError("The old file is gone. Download the episode from the show's page.")
    link = streaming.stream_autolink(job["media_id"])
    token = next((t for t in link["episodes"] if streaming._stream_num(t) == job["fix"]["n"]), None)
    if token is None:
        raise anicli.AniCliError("This episode isn't online, so your file stays.")
    if not job.get("mode"):
        r = _row(job["fix"]["path"]) or {}
        job["mode"] = r["guess"] if r.get("guess") in ("sub", "dub") else link["mode"]
        job["fix"]["other"] = "sub" if job["mode"] == "dub" else "dub"
    return link, token


def arrived(job, new):
    """The new copy is here: put it in the old one's place if it is whole and
    the same version. Returns None when it did, "other" to try the other
    language, else why the old file stays (a key of STAYS)."""
    old = library.abs_path(job["fix"]["path"])
    r = _row(job["fix"]["path"]) or {}
    info, got = inspect(old), inspect(new)
    if got["state"] != "ok":
        return "damaged"
    if _provable(info):
        said = compare(old, new, info, got)
        if said == "sound" and job["fix"].pop("other", None):
            return "other"
        if said == "unsure" and (_marks.get(_stamp(old)) or {}).get("how") in ("user", "download"):
            said = "same"  # its version is known without it
        if said != "same":
            said = "unsure" if said == "unsure" else "version"
            mark(old, note=said)
            return said
    was = {k: r[k] for k in ("kind", "secs", "at", "of") if k in r}
    now = problem(got, r.get("of") or (_length(r) if r else None))
    if now:
        if _same_problem(was, now):
            mark(old, note="site")
            return "site"
        return "damaged"
    if info["state"] == "ok" and was.get("kind") not in ("short", None) and got["height"] < .9 * info["height"]:
        return "small"
    if job.get("cancel"):
        return "cancelled"
    return _swap(old, new, job["mode"], got)


def _length(r):
    n = _minutes().get(r["media_id"])
    return n * 60 if n else None


def _stamp(path):
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns


def _follow(old, to, secs):
    """What the app knows about the episode stays with it. Its stop point was
    measured against the damaged file's length; and an .mp4 in an .mkv's
    place is another path, which is what an episode's id is made from."""
    was, now = (hashlib.sha1(library.rel_of(p).encode()).hexdigest()[:16] for p in (old, to))
    with database.db() as c:
        c.execute("UPDATE episodes SET duration=? WHERE id=? AND duration>0", (secs, was))
        if now != was:
            c.execute("UPDATE OR REPLACE episodes SET id=? WHERE id=?", (now, was))
            c.execute("UPDATE OR REPLACE custom_subtitles SET slot=? WHERE slot=?", ("ep:" + now, "ep:" + was))
            c.execute("UPDATE OR REPLACE episode_numbers SET path=? WHERE path=?", (library.rel_of(to), library.rel_of(old)))


def _swap(old, new, mode, info):
    to = old.with_suffix(new.suffix)
    if to != old and to.exists():
        return "locked"
    try:
        os.replace(new, to)  # in one step: there is never no file
        if to != old:
            old.unlink()
    except OSError as e:
        util.log("replacing a damaged episode failed: %s" % e)
        return "locked"
    sub = new.with_suffix(".vtt")
    try:
        if sub.is_file():
            os.replace(sub, to.with_suffix(".vtt"))
    except OSError:
        pass
    _follow(old, to, info["secs"])
    downloaded(to, mode)
    _keep(to, *_stamp(to), info)
    with library._scan_lock:
        library._scan_memo["sig"] = None
    return None
