"""Subtitles you can read in time (Decision 159): what an online episode's
subtitle file is (speech, only signs, or the English dub's script), which of
ani-cli's servers has the better one, and longer times for lines that flash by.
Works on WebVTT, what ani-cli hands over; knows nothing about any site."""

import collections
import html
import re
import threading

from . import util

Cue = collections.namedtuple("Cue", "start end an text")  # an: 7, 8, 9 = at the top, None = where subtitles go

# A line is readable at 20 characters a second and after a second; where there
# is room it gets a calmer 17.
FAST, CALM, LEAST = 20, 17, 1.0
GAP = .04        # kept free before the next line
EARLY = 1.5      # a joined second row is never shown earlier than this
LEAD = .3        # how much sooner than in the file a line that is too short may start
ROW = 46         # characters in one row of a joined pair

_CUE = re.compile(r"^((?:\d+:)?\d{1,2}:\d{2}[.,]\d{3})[ \t]+-->[ \t]+((?:\d+:)?\d{1,2}:\d{2}[.,]\d{3})[ \t]*(.*)$", re.M)
_TAG = re.compile(r"<(/?)([a-zA-Z]*)[^>]*>")
_KEPT_TAG = re.compile(r"(</?[ibu]>)")


def _seconds(ts):
    out = 0.0
    for part in ts.replace(",", ".").split(":"):
        out = out * 60 + float(part)
    return out


def _stamp(t, dot="."):
    ms = max(0, round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}{dot}{ms % 1000:03d}"


def top(cue_settings):
    """The alignment (7, 8 or 9) of a WebVTT cue that asks for the upper half
    of the picture (`line:0%`), else None."""
    got = dict(x.split(":", 1) for x in cue_settings.split() if ":" in x)
    m = re.match(r"(\d+(?:\.\d+)?)(%?)(?:,|$)", got.get("line", ""))
    # A bare number counts rows from the top, about 15 to a picture.
    if not m or float(m.group(1)) >= (50 if m.group(2) else 8):
        return None
    pos = re.match(r"(\d+(?:\.\d+)?)%", got.get("position", ""))
    if pos:
        return 7 if float(pos.group(1)) < 33 else 9 if float(pos.group(1)) > 66 else 8
    return {"start": 7, "left": 7, "end": 9, "right": 9}.get(got.get("align"), 8)


def _keep_tag(m):
    # Only what every reader knows; SubRip would print <ruby> or <c.white> as text.
    return f"<{m.group(1)}{m.group(2).lower()}>" if m.group(2).lower() in ("i", "b", "u") else ""


def parse(text):
    """WebVTT (or plain SubRip) as [Cue], in order."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for block in re.split(r"\n[ \t]*\n+", text):
        m = _CUE.search(block)
        if not m:
            continue
        body = html.unescape(_TAG.sub(_keep_tag, block[m.end():])).strip("\n")
        if body.strip():
            out.append(Cue(_seconds(m.group(1)), _seconds(m.group(2)), top(m.group(3)), body))
    return sorted(out, key=lambda c: c.start)


def to_srt(cues):
    return "\n".join(f"{n}\n{_stamp(c.start, ',')} --> {_stamp(c.end, ',')}\n"
                     + ("{\\an%d}" % c.an if c.an else "") + f"{c.text}\n" for n, c in enumerate(cues, 1))


def to_vtt(cues):
    def safe(text):
        return "".join(p if i % 2 else html.escape(p, quote=False) for i, p in enumerate(_KEPT_TAG.split(text)))
    place = {7: " line:0% align:start", 8: " line:0%", 9: " line:0% align:end", None: ""}
    return "WEBVTT\n\n" + "\n".join(f"{_stamp(c.start)} --> {_stamp(c.end)}{place[c.an]}\n{safe(c.text)}\n" for c in cues)


def _plain(text):
    return _KEPT_TAG.sub("", text).replace("\n", " ").strip()


def is_sign(text):
    """Writing in the picture, translated: all capitals, as streaming services set it."""
    letters = [c for c in _plain(text) if c.isalpha()]
    return len(letters) > 2 and all(c.isupper() for c in letters)


def need(text, rate=FAST):
    return max(LEAST, len(_plain(text)) / rate)


def too_short(c):
    return c.end - c.start < need(c.text) - .02


# --- longer times -----------------------------------------------------------------

def easier(cues):
    """The same lines, longer on screen where they are too short to read.
    Writing in the picture always goes to the top and speech stays at the
    bottom, so the two no longer cut each other off; a line stays through the
    empty time after it; two short rows of speech in a row come together; what
    is still too short starts a moment sooner. Nothing starts later, and
    nothing ends sooner."""
    signs = [is_sign(c.text) for c in cues]
    if sum(signs) * 10 > 4 * len(cues):  # all in capitals: no telling them apart
        signs = [False] * len(cues)
    cues = [c._replace(an=c.an or 8) if sign else c for c, sign in zip(cues, signs)]
    corner = [c.an in (7, 9) for c in cues]  # a site's own mark, not ours to time
    out = list(cues)
    for i, c in enumerate(cues):
        if corner[i]:
            continue
        limit = next((n.start - GAP for n, mark in zip(cues[i + 1:], corner[i + 1:]) if not mark and n.an == c.an), c.end + 9)
        end = min(c.start + max(need(c.text, CALM), 1.2), limit)
        if end - c.end >= .1:
            out[i] = c._replace(end=end)
    speech = [i for i in range(len(out)) if not signs[i] and not corner[i]]
    gone = set()
    for a, b in zip(speech, speech[1:]):
        x, y = out[a], out[b]
        if a in gone or x.an != y.an or not (too_short(x) or too_short(y)):
            continue
        if "\n" in x.text or "\n" in y.text or max(len(_plain(x.text)), len(_plain(y.text))) > ROW:
            continue
        if not 0 <= y.start - cues[a].end < .5 or y.start - x.start > EARLY:
            continue
        out[a] = x._replace(end=max(x.end, y.end), text=x.text + "\n" + y.text)
        gone.add(b)
    out = [c for i, c in enumerate(out) if i not in gone]
    for i, c in enumerate(out):
        if c.an in (7, 9) or not too_short(c):
            continue
        before = max((o.end for o in out[max(0, i - 6):i] if o.an == c.an), default=0)
        start = max(before + GAP, c.start - LEAD, c.end - need(c.text, CALM))
        if start < c.start - .05:
            out[i] = c._replace(start=start)
    return out


# --- which file it is, and a better one ---------------------------------------------

def kind(cues):
    """"signs": only the writing in the picture, no speech. "dub": a transcript
    cut to the English voices, a fifth of it gone within a second (subtitles
    made for reading keep every line longer). Else "full"."""
    if not cues:
        return "signs"
    minutes = max(cues[-1].end / 60, 10)
    if sum(is_sign(c.text) for c in cues) >= .8 * len(cues) and len(cues) / minutes < 6:
        return "signs"
    if len(cues) >= 100 and sum(c.end - c.start < 1 for c in cues) >= .12 * len(cues):
        return "dub"
    return "full"


def _offset(old, new):
    """Seconds to add to `new` so it fits the video `old` belongs to, or None
    when the two don't fit (another cut, another episode)."""
    hits = collections.Counter()
    for a in old:
        for b in new:
            if abs(b.start - a.start) <= 90:
                hits[round((b.start - a.start) * 5)] += 1
    if not hits:
        return None
    sums = {k: hits[k - 1] + hits[k] + hits[k + 1] for k in list(hits)}
    near = max((sums.get(k, 0) for k in (-1, 0, 1)), default=0)
    best = max(sums, key=sums.get)
    if len(old) < 12:  # a handful of signs says little: only whether they are where they should be
        return 0.0 if near >= .6 * len(old) else None
    if sums[best] < .4 * len(old) or sums[best] < 1.3 * max((n for k, n in sums.items() if abs(k - best) > 5), default=0):
        return None
    return 0.0 if abs(best) <= 2 else -best / 5


def better(cues, others, fetch):
    """The full English subtitles among `others` when `cues` isn't (None when
    there are none that fit). fetch(other) gives a file's text."""
    was = kind(cues)
    if was == "full":
        return None
    spare = None
    for other in others:
        try:
            new = parse(fetch(other))
        except Exception as exc:
            util.log("another server's subtitles: %s" % exc)
            continue
        got = kind(new or [])
        if got == "signs" or len(new) < (3 * len(cues) if was == "signs" else .5 * len(cues)):
            continue
        move = _offset(cues, new)
        if move is None:
            continue
        new = [c._replace(start=c.start + move, end=c.end + move) for c in new if c.start + move >= 0]
        if got == "full":
            return new
        spare = spare or new
    return spare if was == "signs" else None


_found = {}  # (episode, language) -> better lines, or None; so a second start asks nobody
_lock = threading.Lock()


def for_episode(ep_id, mode, cues, look):
    """better() once per episode while the hub runs. look() gives (others, fetch)."""
    if mode != "sub" or kind(cues) == "full":
        return None
    with _lock:
        if (ep_id, mode) in _found:
            return _found[ep_id, mode]
    others, fetch = look()
    got = better(cues, others, fetch)
    util.log("subtitles of %s: %s, %s" % (ep_id, {"signs": "only signs", "dub": "the dub's script"}[kind(cues)],
                                          "took another server's" if got else "no better ones offered"))
    with _lock:
        while len(_found) > 50:
            _found.pop(next(iter(_found)))
        _found[ep_id, mode] = got
    return got
