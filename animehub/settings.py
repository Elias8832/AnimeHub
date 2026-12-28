"""User settings: stored preferences, AniList automations, VPN status, library folder."""

from contextlib import contextmanager
import json
import os
import re
import subprocess
import threading
import uuid
from pathlib import Path

from . import android, anicli, background, database, fonts, lengths, library, system, upscale
from .config import config, CONFIG, CONFIG_PATH, PLAYER_FONTS, PLAYER_LOOKS


_snap = threading.local()


@contextmanager
def settings_snapshot():
    """Read the whole settings table once for this thread (settings_payload calls
    get_setting ~115 times; one SQLite open instead of 115 matters on Windows NTFS)."""
    prev = getattr(_snap, "cur", None)
    with database.db() as c:
        rows = dict(c.execute("SELECT key, value FROM settings").fetchall())
    _snap.cur = (config.DB, rows)
    try:
        yield rows
    finally:
        _snap.cur = prev


def get_setting(key):
    cur = getattr(_snap, "cur", None)
    if cur is not None and cur[0] == config.DB:
        return cur[1].get(key)
    with database.db() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(key, value):
    with database.db() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    cur = getattr(_snap, "cur", None)
    if cur is not None and cur[0] == config.DB:
        cur[1][key] = str(value)


# AniList automations (TODO 15, Decision 5): one key per automatic write,
# all settable in the settings tab and the setup tour's AniList step.
# Defaults follow Decision 5's consent shape: syncing progress of releases
# the user already tracks is the core promise of connecting (on), while
# creating NEW public list entries on the user's behalf (auto-add on first
# watch, Decision 5) needs an explicit opt-in (off).
AUTOMATION_DEFAULTS = {"auto_progress_sync": True, "auto_add_watch": False,
                       # Automatically mark episodes watched here when AniList/MAL
                       # progress moves ahead (Decision 121).
                       "auto_catch_up": True,
                       # Android background Wi-Fi sync with paired PC (Decision 121).
                       "peer_bg_sync": True,
                       # Not writes, just switches kept beside them:
                       # the VPN status icon / no-VPN warning for online
                       # episodes. anilist_watched is retired (TODO 166:
                       # ticks are this device's own); kept so the
                       # settings payload only grows.
                       "anilist_watched": False, "vpn_icon": True, "vpn_warn": True,
                       # Opening/ending times from AniSkip (Decision 39): it
                       # would learn what you watch and when, so opt-in; and
                       # without a VPN, ask before an episode uses it.
                       "aniskip": False, "aniskip_vpn_warn": True,
                       # Unwatched episodes show no title or picture (Decision 57).
                       "hide_spoilers": False,
                       # Asks GitHub for new versions: never unasked (Decision 58).
                       "update_check": False, "update_vpn_only": False,
                       # Get the next online episode ready before the click (prepare.py).
                       "prepare_online": True,
                       # Read each episode's length from its file (lengths.py).
                       "measure_lengths": True,
                       # Pick the show's last audio/subtitle track again (tracks.py).
                       "remember_tracks": True,
                       # Openings/endings as marks on mpv's timeline (Decision 45).
                       "mpv_marks": True,
                       # Strip [music] / (sighs) hearing-impaired tags in mpv (TODO 290).
                       "mpv_sub_sdh": False,
                       # Playing on the phone leaves mpv on the PC playing (Decision 71).
                       "phone_play_both": False,
                       # Play on a new season asks first when the season
                       # before was a while ago (TODO 133, Decision 85).
                       "recap_ask": True,
                       # The Discord app shows friends what plays: opt-in (Decision 126).
                       "discord_status": False,
                       # Device-local notifications: opt-in master switch,
                       # plus per-category toggles once turned on.
                       "notify_enabled": False,
                       "notify_airing": True,
                       "notify_downloads": True,
                       "notify_updates": True}


# Opening/ending skipping in mpv (Decision 39): off, a prompt (Enter skips)
# or automatic, one choice for openings and one for endings.
SKIP_MODES = ("off", "prompt", "auto")

# Airing notification list scope and delay (in minutes after AniList air time).
NOTIFY_AIRING_LISTS = ("watching", "watching_planning", "all")
NOTIFY_AIRING_DELAYS = ("0", "15", "30", "60", "120")


def notify_airing_lists():
    v = get_setting("notify_airing_lists")
    return v if v in NOTIFY_AIRING_LISTS else "watching"


def notify_airing_delay():
    v = get_setting("notify_airing_delay")
    return v if v in NOTIFY_AIRING_DELAYS else "0"

# What switching Sub/Dub on a downloaded show does (TODO 324): switch that
# show to online playback (and back to disk when picking the disk language),
# or stay on disk files until the user flips the Disk | Online switch.
STREAM_MODE_SWITCH = ("online", "local")


def stream_mode_switch():
    v = get_setting("stream_mode_switch")
    return v if v in STREAM_MODE_SWITCH else "online"


# mpv options the hub can set (Decision 45): each is on, off, or "own" =
# left to the user's mpv.conf. Setting → (default, flag when on, flag when off).
MPV_MODES = ("on", "off", "own")
MPV_OPTIONS = {"mpv_fullscreen": ("on", "--fs", "--no-fs"),
               # The hub's own controls (Decision 52). Off = mpv's plain ones.
               "mpv_design": ("on", ("--osc=no", "--no-osd-bar"), ("--osc=yes", "--osd-bar")),
               # While playing, mpv only redraws its overlay with a new video
               # frame: 24 times a second, however fast the screen is. Synced to
               # the display it redraws every refresh (Decision 55).
               "mpv_smooth": ("on", "--video-sync=display-vdrop", "--video-sync=audio"),
               # mpv decodes on the processor unless told otherwise, too much
               # for a weak PC (Decision 124). auto-safe: only the methods mpv
               # trusts, and back to the processor for what the chip can't do.
               "mpv_hwdec": ("on", "--hwdec=auto-safe", "--hwdec=no")}


def mpv_mode(key):
    v = get_setting(key)
    if v in MPV_MODES:
        return v
    # Someone who set hwdec in mpv.conf had a reason (a driver that breaks the
    # picture): theirs stays until a choice is made in Settings.
    if key == "mpv_hwdec" and system.mpv_conf_sets("hwdec"):
        return "own"
    return MPV_OPTIONS[key][0]


# Settings → mpv beyond on/off/own (Decision 53). Setting → (default, choices).
# "own" sends nothing: mpv.conf and input.conf decide, as in Decision 45.
CLICK_CHOICES = ("own", "menu", "pause", "fullscreen", "off")
SUB_FONTS = ("own", "app", "lexend", "atkinson", "sans", "serif", "mono")
_BUNDLED_SUB_FONTS = {"app": "Hanken Grotesk", "lexend": "Lexend", "atkinson": "Atkinson Hyperlegible"}
SUB_SIZE_MIN, SUB_SIZE_MAX = 16, 96
_HEX_COLOR = re.compile(r"^#[0-9a-f]{6}\Z", re.I)
MPV_CHOICES = {"mpv_start_volume": ("last", ("own", "last", "25", "50", "75", "100")),
               "mpv_alang": ("own", ("own", "jpn", "eng", "ger", "jpn_eng", "eng_jpn", "ger_jpn")),
               "mpv_slang": ("own", ("own", "eng", "ger", "ger_eng", "eng_ger", "jpn", "spa", "fre", "por", "off")),
               "mpv_sub_size": ("own", ("own", "xsmall", "small", "normal", "large", "xlarge")),
               "mpv_sub_bold": ("own", ("own", "on", "off")),
               "mpv_sub_color": ("own", ("own", "white", "warm", "yellow", "cyan", "green", "gray")),
               "mpv_sub_outline": ("own", ("own", "none", "thin", "normal", "thick")),
               "mpv_sub_outline_color": ("own", ("own", "black", "dark", "navy", "white")),
               "mpv_sub_blur": ("own", ("own", "none", "soft", "medium", "strong")),
               "mpv_sub_spacing": ("own", ("own", "tight", "normal", "relaxed", "wide")),
               "mpv_sub_back": ("own", ("own", "none", "shadow", "deep", "box", "solid")),
               "mpv_sub_pos": ("own", ("own", "bottom", "low", "raised", "high", "top")),
               "mpv_sub_styled": ("own", ("own", "keep", "scale", "style", "override", "strip")),
               "mpv_sub_easy_read": ("off", ("off", "on")),
               "mpv_sub_er_anchors": ("bigger", ("off", "bigger", "bold", "both")),
               "mpv_sub_er_dim": ("on", ("off", "on")),
               "mpv_sub_er_font": ("lexend", ("keep", "lexend", "atkinson")),
               "mpv_sub_er_tracking": ("subtle", ("off", "subtle", "wide")),
               "mpv_sub_er_contrast": ("on", ("off", "on")),
               "mpv_sharp": ("off", ("off", "none", "light", "medium", "strong", "max")),  # player-sharp.lua (Decision 147); off = the own mpv.conf decides
               # Read by the player look, not flags.
               "mpv_skip_seconds": ("10", ("5", "10", "15", "30")),
               # The click rows share one list (Decision 74); left click splits fullscreen vs
               # windowed (TODO 295). Defaults are the Anime Hub player profile (TODO 296).
               "mpv_click": ("pause", CLICK_CHOICES),
               "mpv_click_windowed": ("pause", CLICK_CHOICES),
               "mpv_double": ("fullscreen", CLICK_CHOICES),
               "mpv_wheel": ("volume", ("volume", "seek", "own")),
               "mpv_right": ("menu", CLICK_CHOICES),
               "mpv_right_double": ("off", CLICK_CHOICES),
               # Decision 74: who wins when input.conf binds the same button or key.
               "mpv_priority": ("settings", ("config", "settings")),
               "mpv_loaded": ("on", ("on", "off")),
               "mpv_thumb": ("all", ("all", "local", "off")),
               "mpv_cache": ("own", ("own", "low", "medium", "high", "max", "unlimited"))}
_SUB_SCALE_FLAGS = {"xsmall": "--sub-scale=0.65", "small": "--sub-scale=0.8", "normal": "--sub-scale=1.0",
                    "large": "--sub-scale=1.3", "xlarge": "--sub-scale=1.6"}
_CHOICE_FLAGS = {"mpv_alang": {"jpn": "--alang=jpn,ja,jp", "eng": "--alang=eng,en", "ger": "--alang=ger,deu,de",
                               "jpn_eng": "--alang=jpn,ja,jp,eng,en", "eng_jpn": "--alang=eng,en,jpn,ja,jp",
                               "ger_jpn": "--alang=ger,deu,de,jpn,ja,jp"},
                 "mpv_slang": {"eng": "--slang=eng,en,enUS,en-US", "ger": "--slang=ger,deu,de,deDE,de-DE",
                               "ger_eng": "--slang=ger,deu,de,eng,en", "eng_ger": "--slang=eng,en,ger,deu,de",
                               "jpn": "--slang=jpn,ja,jp", "spa": "--slang=spa,es", "fre": "--slang=fre,fra,fr",
                               "por": "--slang=por,pt,ptBR,pt-BR", "off": "--sid=no"},
                 "mpv_sub_size": {"xsmall": "--sub-font-size=24", "small": "--sub-font-size=30",
                                  "normal": "--sub-font-size=38", "large": "--sub-font-size=50", "xlarge": "--sub-font-size=62"},
                 "mpv_sub_bold": {"on": "--sub-bold=yes", "off": "--sub-bold=no"},
                 "mpv_sub_color": {"white": "--sub-color=1.0/1.0/1.0", "warm": "--sub-color=1.0/0.96/0.84",
                                   "yellow": "--sub-color=1.0/0.9/0.3", "cyan": "--sub-color=0.5/0.93/1.0",
                                   "green": "--sub-color=0.66/0.96/0.64", "gray": "--sub-color=0.83/0.83/0.85"},
                 "mpv_sub_outline": {"none": "--sub-outline-size=0", "thin": "--sub-outline-size=1",
                                     "normal": "--sub-outline-size=2", "thick": "--sub-outline-size=3.5"},
                 "mpv_sub_outline_color": {"black": "--sub-outline-color=0.0/0.0/0.0/1.0",
                                           "dark": "--sub-outline-color=0.15/0.15/0.17/1.0",
                                           "navy": "--sub-outline-color=0.05/0.09/0.16/1.0",
                                           "white": "--sub-outline-color=1.0/1.0/1.0/1.0"},
                 "mpv_sub_blur": {"none": "--sub-blur=0", "soft": "--sub-blur=0.4",
                                  "medium": "--sub-blur=0.9", "strong": "--sub-blur=1.6"},
                 "mpv_sub_spacing": {"tight": "--sub-line-spacing=-4", "normal": "--sub-line-spacing=0",
                                     "relaxed": "--sub-line-spacing=5", "wide": "--sub-line-spacing=11"},
                 "mpv_sub_back": {"none": ("--sub-border-style=outline-and-shadow", "--sub-shadow-offset=0"),
                                  "shadow": ("--sub-border-style=outline-and-shadow", "--sub-shadow-offset=1.5", "--sub-back-color=0.0/0.0/0.0/0.65"),
                                  "deep": ("--sub-border-style=outline-and-shadow", "--sub-shadow-offset=2.8", "--sub-back-color=0.0/0.0/0.0/0.85"),
                                  "box": ("--sub-border-style=background-box", "--sub-back-color=0.0/0.0/0.0/0.55"),
                                  "solid": ("--sub-border-style=background-box", "--sub-back-color=0.0/0.0/0.0/0.85")},
                 "mpv_sub_pos": {"bottom": "--sub-pos=100", "low": "--sub-pos=94", "raised": "--sub-pos=86",
                                 "high": "--sub-pos=76", "top": "--sub-pos=10"},
                 "mpv_sub_styled": {"keep": "--sub-ass-override=no", "scale": "--sub-ass-override=scale",
                                    "style": "--sub-ass-override=yes", "override": "--sub-ass-override=force",
                                    "strip": "--sub-ass-override=strip"},
                 # Exact memory caps (forward + backward cache) for preloading while watching & instant previews.
                 "mpv_cache": {"low": ("--cache=yes", "--demuxer-readahead-secs=300", "--demuxer-max-bytes=100MiB", "--demuxer-max-back-bytes=50MiB"),
                               "medium": ("--cache=yes", "--demuxer-readahead-secs=1800", "--demuxer-max-bytes=384MiB", "--demuxer-max-back-bytes=128MiB"),
                               "high": ("--cache=yes", "--demuxer-readahead-secs=3600", "--demuxer-max-bytes=512MiB", "--demuxer-max-back-bytes=512MiB"),
                               "max": ("--cache=yes", "--demuxer-readahead-secs=12000", "--demuxer-max-bytes=1024MiB", "--demuxer-max-back-bytes=1024MiB"),
                               "unlimited": ("--cache=yes", "--demuxer-readahead-secs=86400", "--demuxer-max-bytes=100GiB", "--demuxer-max-back-bytes=100GiB")}}
_SUB_FONT_SIMPLE = {"sans": "--sub-font=sans-serif", "serif": "--sub-font=serif", "mono": "--sub-font=monospace"}


def _valid_sub_size(value):
    return isinstance(value, str) and (
        value in MPV_CHOICES["mpv_sub_size"][1]
        or (value.isdigit() and SUB_SIZE_MIN <= int(value) <= SUB_SIZE_MAX)
    )


def sub_size():
    v = get_setting("mpv_sub_size")
    return v if _valid_sub_size(v) else "own"


def set_sub_size(value):
    if not _valid_sub_size(value):
        raise ValueError(f"'mpv_sub_size' must be a preset or {SUB_SIZE_MIN}-{SUB_SIZE_MAX}")
    set_setting("mpv_sub_size", str(int(value)) if value.isdigit() else value)


def _valid_sub_color(key, value):
    return isinstance(value, str) and (value in MPV_CHOICES[key][1] or bool(_HEX_COLOR.match(value)))


def sub_color(key):
    v = get_setting(key)
    return v.lower() if _valid_sub_color(key, v) else "own"


def set_sub_color(key, value):
    if not _valid_sub_color(key, value):
        raise ValueError(f"'{key}' must be a preset or #rrggbb")
    set_setting(key, value.lower())


ER_SUB_KEYS = ("sub_er_anchors", "sub_er_dim", "sub_er_font", "sub_er_tracking", "sub_er_contrast")
_ER_DEFAULTS = {"sub_easy_read": "off", "sub_er_anchors": "bigger", "sub_er_dim": "on",
                "sub_er_font": "lexend", "sub_er_tracking": "subtle", "sub_er_contrast": "on"}
SUB_LOOK_KEYS = ("sub_styled", "sub_font", "sub_size", "sub_bold", "sub_color", "sub_outline",
                 "sub_outline_color", "sub_blur", "sub_spacing", "sub_back", "sub_pos",
                 "sub_easy_read", *ER_SUB_KEYS)
SUB_PRESETS = {
    "own": {"id": "own", "name": "My config",
            "values": {**{k: "own" for k in SUB_LOOK_KEYS}, **_ER_DEFAULTS}},
    "animehub": {"id": "animehub", "name": "Anime Hub",
                 "values": {"sub_styled": "style", "sub_font": "app", "sub_size": "normal", "sub_bold": "on",
                            "sub_color": "white", "sub_outline": "none", "sub_outline_color": "black",
                            "sub_blur": "none", "sub_spacing": "tight", "sub_back": "shadow", "sub_pos": "bottom",
                            **_ER_DEFAULTS}},
    "easyread": {"id": "easyread", "name": "Easy read",
                 "values": {"sub_styled": "style", "sub_font": "lexend", "sub_size": "normal", "sub_bold": "off",
                            "sub_color": "warm", "sub_outline": "thin", "sub_outline_color": "black",
                            "sub_blur": "none", "sub_spacing": "relaxed", "sub_back": "box", "sub_pos": "low",
                            **_ER_DEFAULTS, "sub_easy_read": "on"}},
    "yellow": {"id": "yellow", "name": "Classic yellow",
               "values": {"sub_styled": "style", "sub_font": "sans", "sub_size": "normal", "sub_bold": "on",
                          "sub_color": "yellow", "sub_outline": "normal", "sub_outline_color": "black",
                          "sub_blur": "soft", "sub_spacing": "normal", "sub_back": "shadow", "sub_pos": "low",
                          **_ER_DEFAULTS}},
    "contrast": {"id": "contrast", "name": "High contrast",
                 "values": {"sub_styled": "style", "sub_font": "sans", "sub_size": "large", "sub_bold": "on",
                            "sub_color": "white", "sub_outline": "thick", "sub_outline_color": "black",
                            "sub_blur": "none", "sub_spacing": "relaxed", "sub_back": "deep", "sub_pos": "low",
                            **_ER_DEFAULTS}},
    "boxed": {"id": "boxed", "name": "Boxed",
              "values": {"sub_styled": "style", "sub_font": "app", "sub_size": "normal", "sub_bold": "off",
                         "sub_color": "warm", "sub_outline": "thin", "sub_outline_color": "black",
                         "sub_blur": "none", "sub_spacing": "normal", "sub_back": "box", "sub_pos": "low",
                         **_ER_DEFAULTS}},
}


def easy_read_prefs():
    """All Easy-read subtitle settings as one dict for mpv, phone player, and IPC."""
    return {
        "on": mpv_choice("mpv_sub_easy_read") == "on",
        "anchors": mpv_choice("mpv_sub_er_anchors"),
        "dim": mpv_choice("mpv_sub_er_dim") == "on",
        "font": mpv_choice("mpv_sub_er_font"),
        "tracking": mpv_choice("mpv_sub_er_tracking"),
        "contrast": mpv_choice("mpv_sub_er_contrast") == "on",
    }


def current_sub_look():
    """The active Subtitle look settings as {sub_*: value}."""
    out = {}
    for k in SUB_LOOK_KEYS:
        if k == "sub_font":
            out[k] = sub_font()
        elif k == "sub_size":
            out[k] = sub_size()
        elif k in ("sub_color", "sub_outline_color"):
            out[k] = sub_color("mpv_" + k)
        else:
            out[k] = mpv_choice("mpv_" + k)
    return out


def _clean_sub_values(raw):
    if not isinstance(raw, dict):
        return {**{k: "own" for k in SUB_LOOK_KEYS}, **_ER_DEFAULTS}
    out = {}
    for k in SUB_LOOK_KEYS:
        default = _ER_DEFAULTS.get(k, "own")
        v = raw.get(k, default)
        if k == "sub_font":
            ok = isinstance(v, str) and (v in SUB_FONTS or (v.startswith("u:") and fonts.sub_font_info(v[2:])))
            out[k] = v if ok else "own"
        elif k == "sub_size":
            out[k] = (str(int(v)) if isinstance(v, str) and v.isdigit() else v) if _valid_sub_size(v) else "own"
        elif k in ("sub_color", "sub_outline_color"):
            out[k] = v.lower() if _valid_sub_color("mpv_" + k, v) else "own"
        else:
            out[k] = v if v in MPV_CHOICES["mpv_" + k][1] else default
    return out


def _write_sub_values(vals):
    for k, v in vals.items():
        set_setting("mpv_" + k, v)


class Profiles:
    """Built-in presets plus up to 24 saved profiles for one group of
    settings (subtitle look TODO 290, player TODO 296). `current` reads the
    group's values, `clean` makes stored values safe, `write` applies them.
    Saved ones live in `<store>_profiles`. "Reset to" always goes back to
    the built-in `fallback` (Elias removed Set as default, 2026-11-28)."""

    LIMIT = 24

    def __init__(self, what, store, presets, fallback, current, clean, write):
        self.what, self.store, self.presets, self.fallback = what, store, presets, fallback
        self.current, self.clean, self.write = current, clean, write

    def saved(self):
        """Saved user profiles: [{id, name, values}]."""
        try:
            raw = json.loads(get_setting(self.store + "_profiles") or "[]")
        except ValueError:
            return []
        if not isinstance(raw, list):
            return []
        out, seen = [], set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            pid = item.get("id")
            name = str(item.get("name") or "").strip()[:40]
            if not isinstance(pid, str) or not pid.startswith("p_") or pid in seen or not name:
                continue
            seen.add(pid)
            out.append({"id": pid, "name": name, "values": self.clean(item.get("values"))})
        return out[:self.LIMIT]

    def find(self, pid):
        if isinstance(pid, str) and pid in self.presets:
            return self.presets[pid]
        return next((p for p in self.saved() if p["id"] == pid), None)

    def default(self):
        return self.fallback

    def active(self):
        """Id of the built-in preset or saved profile matching the current values, else 'custom'."""
        cur = self.current()
        for p in [*self.presets.values(), *self.saved()]:
            if self.matches(p, cur):
                return p["id"]
        return "custom"

    def matches(self, prof, cur):
        return all(cur.get(k) == v for k, v in self.clean(prof["values"]).items())

    def apply(self, pid):
        prof = self.find(pid)
        if not prof:
            raise ValueError(f"unknown {self.what} profile '{pid}'")
        self.write(self.clean(prof["values"]))
        return prof

    def save(self, name, make_default=False):  # make_default: old clients; no default to set any more
        clean = re.sub(r"\s+", " ", str(name or "")).strip()[:40]
        if not clean:
            raise ValueError("enter a profile name")
        if any(clean.casefold() == p["name"].casefold() for p in self.presets.values()):
            raise ValueError(f"'{clean}' is a built-in preset — pick another name")
        items = self.saved()
        vals = self.current()
        existing = next((p for p in items if p["name"].casefold() == clean.casefold()), None)
        if existing:
            existing["name"] = clean
            existing["values"] = vals
            saved = existing
        else:
            if len(items) >= self.LIMIT:
                raise ValueError(f"up to {self.LIMIT} saved profiles — delete one first")
            saved = {"id": "p_" + uuid.uuid4().hex[:8], "name": clean, "values": vals}
            items.append(saved)
        set_setting(self.store + "_profiles", json.dumps(items))
        return saved

    def delete(self, pid):
        items = self.saved()
        kept = [p for p in items if p["id"] != pid]
        if len(kept) == len(items):
            raise ValueError(f"unknown saved profile '{pid}'")
        set_setting(self.store + "_profiles", json.dumps(kept))

    def set_default(self, pid):
        """Kept for old clients (routes only grow): checks the id, stores nothing."""
        if not self.find(pid):
            raise ValueError(f"unknown {self.what} profile '{pid}'")

    def payload(self, prefix):
        """The additive settings payload keys: <prefix>_profiles, _profile, _default_profile."""
        return {prefix + "_profiles": self.saved(), prefix + "_profile": self.active(),
                prefix + "_default_profile": self.default()}

    def run(self, body):
        """POST /api/<group>/profile: apply, save, delete, default or reset."""
        op = body.get("op")
        if op == "apply":
            self.apply(body.get("id"))
        elif op == "save":
            if "default" in body and not isinstance(body["default"], bool):
                raise ValueError("'default' must be a boolean")
            self.save(body.get("name"), make_default=bool(body.get("default")))
        elif op == "delete":
            self.delete(body.get("id"))
        elif op == "default":
            pid = body.get("id")
            self.set_default(pid)
            if body.get("apply") is True:
                self.apply(pid)
        elif op == "reset":
            self.apply(self.default())
        else:
            raise ValueError("unknown profile op — use apply, save, delete, default or reset")


class _SubProfiles(Profiles):
    def matches(self, prof, cur):
        vals = self.clean(prof["values"])
        skip_er = vals.get("sub_easy_read") == "off" and cur.get("sub_easy_read") == "off"
        return all(cur.get(k) == v for k, v in vals.items() if not (skip_er and k in ER_SUB_KEYS))


SUB_PROFILES = _SubProfiles("subtitle", "mpv_sub", SUB_PRESETS, "own", current_sub_look, _clean_sub_values, _write_sub_values)
sub_profiles = SUB_PROFILES.saved
sub_default_profile = SUB_PROFILES.default
active_sub_profile = SUB_PROFILES.active
apply_sub_profile = SUB_PROFILES.apply
save_sub_profile = SUB_PROFILES.save
delete_sub_profile = SUB_PROFILES.delete
set_default_sub_profile = SUB_PROFILES.set_default


def sub_font():
    """Subtitle font setting: a built-in id or "u:<fid>" for an existing TTF/OTF font."""
    v = get_setting("mpv_sub_font")
    if v in SUB_FONTS:
        return v
    if isinstance(v, str) and v.startswith("u:") and fonts.sub_font_info(v[2:]):
        return v
    return "own"


def set_sub_font(value):
    if not isinstance(value, str):
        raise ValueError("'mpv_sub_font' must be a string")
    if value in SUB_FONTS or (value.startswith("u:") and fonts.sub_font_info(value[2:])):
        set_setting("mpv_sub_font", value)
        return
    raise ValueError("unknown subtitle font '%s'" % value)


def _sub_font_flags():
    """Flags for mpv_sub_font, always space-free (ani-cli splits ANI_CLI_PLAYER_FLAGS
    on whitespace). Multi-word font names and custom font dirs go into a tiny
    --include config file inside the data dir."""
    v = sub_font()
    if v == "own":
        return []
    if v in _SUB_FONT_SIMPLE:
        return [_SUB_FONT_SIMPLE[v]]
    if v in _BUNDLED_SUB_FONTS:
        folder, family = PLAYER_FONTS, _BUNDLED_SUB_FONTS[v]
    else:
        info = fonts.sub_font_info(v[2:])
        if not info:
            return []
        folder, family = info
    conf = config.DATA / "mpv-sub.conf"
    body = f"sub-fonts-dir={folder.as_posix()}\nsub-font={family}\n"
    try:
        if not conf.is_file() or conf.read_text(encoding="utf-8") != body:
            conf.parent.mkdir(parents=True, exist_ok=True)
            # A name of its own: two players starting at once never share one.
            tmp = conf.with_name(f".{conf.name}.{uuid.uuid4().hex}.part")
            try:
                tmp.write_text(body, encoding="utf-8")
                system.replace(tmp, conf)
            finally:
                tmp.unlink(missing_ok=True)
    except OSError:
        return []
    spelled = system.space_free_path(conf)
    if spelled:
        return [f"--include={spelled}"]
    return [f"--sub-font={family}"] if not any(c.isspace() for c in family) else []


def mpv_choice(key):
    v = get_setting(key)
    return v if v in MPV_CHOICES[key][1] else MPV_CHOICES[key][0]


def start_volume_flag():
    v = mpv_choice("mpv_start_volume")
    if v == "last":
        v = get_setting("mpv_last_volume")
    return f"--volume={v}" if isinstance(v, (int, float, str)) and str(v).replace(".", "", 1).isdigit() else None


def remember_volume(volume):
    """The volume a session ended on, for "Remember last volume"."""
    if mpv_choice("mpv_start_volume") == "last" and isinstance(volume, (int, float)) and not isinstance(volume, bool):
        set_setting("mpv_last_volume", str(round(volume)))


# Settings → mpv → Keys. Action → mpv's own default key ("" = none), in the
# order Settings lists them. Only keys the user moved are bound (by
# player-mouse.lua), so an untouched action is still mpv's own.
PLAYER_KEYS = {
    # Playing
    "pause": "SPACE", "frame_next": ".", "frame_back": ",", "speed_up": "]", "speed_down": "[", "speed_reset": "BS",
    # Jumping
    # Skip back/forward jump the Skip length (TODO 298); the rest are fixed.
    "back": "LEFT", "forward": "RIGHT", "back_1": "Shift+LEFT", "forward_1": "Shift+RIGHT", "back_5": "", "forward_5": "",
    "back_10": "", "forward_10": "", "back_60": "DOWN", "forward_60": "UP",
    "chapter_prev": "PGDWN", "chapter_next": "PGUP",
    # Jump to a point: the start (mpv's Home), then 10 % to 90 % (no keys in mpv)
    "start": "HOME", **{f"pct_{n}0": "" for n in range(1, 10)},
    # Episode: skip an opening/ending, finish (Enter's other half), switch
    # episodes without marking anything watched. Enter itself stays skip-credits.lua's.
    "skip": "", "finish": "", "prev_ep": "", "next_ep": "",
    # Sound and tracks
    "vol_up": "0", "vol_down": "9", "mute": "m", "subs": "j", "subs_toggle": "v", "easy_read": "", "audio": "SHARP",
    # Window
    "fullscreen": "f", "screenshot": "s", "menu": "", "quit": "q"}
# Each action's second key (TODO 296): mpv's own second ones (p pauses, * and / set the volume).
PLAYER_KEYS2 = {**{a: "" for a in PLAYER_KEYS}, "pause": "p", "vol_up": "*", "vol_down": "/"}
_KEY_NAMES = {"SPACE", "ENTER", "TAB", "BS", "DEL", "INS", "HOME", "END", "PGUP", "PGDWN",
              "UP", "DOWN", "LEFT", "RIGHT", "ESC", "SHARP", "MBTN_MID", "MBTN_BACK", "MBTN_FORWARD", *(f"F{n}" for n in range(1, 13))}
_KEY = re.compile(r"((?:Ctrl|Alt|Shift|Meta)\+)*(.+)\Z")


def valid_key(key):
    """An mpv key name the editor can make: modifiers, then one printable
    character or a named key. "" means no key."""
    if key == "":
        return True
    m = _KEY.match(key) if isinstance(key, str) else None
    base = m and m.group(2)
    return bool(base) and (base in _KEY_NAMES or (len(base) == 1 and base.isprintable() and not base.isspace() and base != "#"))


def _moved(raw, defaults):
    if not isinstance(raw, dict):
        return {}
    return {a: k for a, k in raw.items() if a in defaults and valid_key(k) and k != defaults[a]}


def _stored(key):
    try:
        return json.loads(get_setting(key) or "{}")
    except ValueError:
        return {}


def key_overrides():
    """The first keys the user moved: action → key."""
    return _moved(_stored("mpv_keys"), PLAYER_KEYS)


def key2_overrides():
    """The second keys the user moved: action → key ("" = taken away)."""
    return _moved(_stored("mpv_keys2"), PLAYER_KEYS2)


def player_keys():
    """Every action's first key, the moved ones over mpv's defaults."""
    return {**PLAYER_KEYS, **key_overrides()}


def player_keys2():
    """Every action's second key ("" = none)."""
    return {**PLAYER_KEYS2, **key2_overrides()}


def clean_keys(over, over2, take=False):
    """Both sets of moved keys checked. With `take`, a first key another
    action's (or its own) second key held takes it from there. Raises
    ValueError on a bad action or key, or one key on two actions."""
    for name, part, defaults in (("mpv_keys", over, PLAYER_KEYS), ("mpv_keys2", over2, PLAYER_KEYS2)):
        if not isinstance(part, dict):
            raise ValueError("'%s' must be an object of action → key" % name)
        for a, k in part.items():
            if a not in defaults:
                raise ValueError("unknown action '%s' — one of: %s" % (a, ", ".join(defaults)))
            if not valid_key(k):
                raise ValueError("'%s' is not a key mpv knows" % k)
    first = {**PLAYER_KEYS, **over}
    second = {**PLAYER_KEYS2, **over2}
    taken = {k for k in first.values() if k}
    if take:
        second = {a: ("" if k in taken else k) for a, k in second.items()}
    used = [k for k in (*first.values(), *second.values()) if k]
    if len(used) != len(set(used)):
        raise ValueError("two actions can't share one key")
    return ({a: k for a, k in first.items() if k != PLAYER_KEYS[a]},
            {a: k for a, k in second.items() if k != PLAYER_KEYS2[a]})


def set_player_keys(overrides, overrides2=None):
    """Save the whole set of moved first keys (and second keys; left out,
    the saved ones stay). Raises ValueError on a bad one."""
    over, over2 = clean_keys(overrides, key2_overrides() if overrides2 is None else overrides2,
                             take=overrides2 is None)
    set_setting("mpv_keys", json.dumps(over))
    set_setting("mpv_keys2", json.dumps(over2))


def key_prefs():
    """What player-mouse.lua binds: the moved keys (first and second), and
    the default keys nothing uses any more (bound to nothing, so the old key stops)."""
    moved, moved2 = key_overrides(), key2_overrides()
    keys, keys2 = player_keys(), player_keys2()
    old = {PLAYER_KEYS[a] for a in moved} | {PLAYER_KEYS2[a] for a in moved2}
    free = sorted({k for k in old if k} - set(keys.values()) - set(keys2.values()))
    return {"bind": moved, "free": free, "all": keys,
            # additive (TODO 296): second keys
            "bind2": {a: k for a, k in moved2.items() if k}, "all2": keys2}


def player_prefs():
    """What the player look reads itself: skip length and the mouse."""
    return {"skip": int(mpv_choice("mpv_skip_seconds")), "click": mpv_choice("mpv_click"),
            "click_windowed": mpv_choice("mpv_click_windowed"),
            "double": mpv_choice("mpv_double"), "wheel": mpv_choice("mpv_wheel"),
            "right": mpv_choice("mpv_right"), "right_double": mpv_choice("mpv_right_double"), "priority": mpv_choice("mpv_priority"),
            "loaded": mpv_choice("mpv_loaded"), "thumb": mpv_choice("mpv_thumb"),
            "keys": key_prefs()}


def player_look():
    """Which of the hub's player looks is picked (Decision 52)."""
    v = get_setting("mpv_look")
    return v if v in PLAYER_LOOKS else next(iter(PLAYER_LOOKS))


# Player profiles (TODO 296): Settings → Player's start, controls, mouse and
# Keys in one pick, like the subtitle look's.
PLAYER_MODE_KEYS = ("fullscreen", "design", "smooth")
PLAYER_CHOICE_KEYS = ("start_volume", "loaded", "thumb", "skip_seconds", "priority", "click", "click_windowed",
                      "double", "right", "right_double", "wheel")


def _player_defaults():
    return {**{k: MPV_OPTIONS["mpv_" + k][0] for k in PLAYER_MODE_KEYS}, "look": next(iter(PLAYER_LOOKS)),
            **{k: MPV_CHOICES["mpv_" + k][0] for k in PLAYER_CHOICE_KEYS}}


def _player_preset(pid, name, keys=None, keys2=None, **over):
    """A built-in preset: the defaults with `over` on top, and its Keys
    (first and second; mpv's own unless given)."""
    return {"id": pid, "name": name,
            "values": {**{k: over.get(k, v) for k, v in _player_defaults().items()},
                       "keys": dict(keys or {}), "keys2": dict(keys2 or {})}}


PLAYER_PRESETS = {p["id"]: p for p in (
    # Everything left to mpv.conf and input.conf.
    _player_preset("own", "My config", fullscreen="own", design="own", smooth="own", start_volume="own",
                   priority="config", click="own", click_windowed="own", double="own", right="own",
                   right_double="own", wheel="own"),
    # A fresh install (Elias's setup, 2026-11-28): fullscreen, last volume,
    # these settings win, click pauses, double-click fullscreen, wheel volume.
    _player_preset("animehub", "Anime Hub"),
    # Popular players' own shortcuts (TODO 296), from their help pages
    # (2026-11-28). Where a player has no key for an action, mpv's own stays;
    # where mpv's own key would clash, the action has none.
    # YouTube: Space/k pause, ←→ 5 s, j/l 10 s (Skip), , . frames, > < speed, Home/0
    # start, 1-9 to 10-90 %, Ctrl+←→ chapters, Shift+N/P next/previous video,
    # ↑↓ volume, m, f, c captions on/off; slim bar.
    _player_preset("youtube", "YouTube", look="deck",
                   keys={"back": "j", "forward": "l", "back_5": "LEFT", "forward_5": "RIGHT", "speed_up": ">", "speed_down": "<",
                         "chapter_prev": "Ctrl+LEFT", "chapter_next": "Ctrl+RIGHT", "vol_up": "UP", "vol_down": "DOWN",
                         "back_60": "", "forward_60": "", "subs": "", "subs_toggle": "c",
                         **{f"pct_{n}0": str(n) for n in range(1, 10)}, "prev_ep": "P", "next_ep": "N"},
                   keys2={"pause": "k", "start": "0"}),
    # Netflix: Space pause, ←→ 10 s (Skip), ↑↓ volume, m, f, s skips the intro.
    _player_preset("netflix", "Netflix",
                   keys={"vol_up": "UP", "vol_down": "DOWN", "back_60": "", "forward_60": "",
                         "skip": "s", "screenshot": ""}),
    # Prime Video: Netflix's keys, plus c subtitles and a audio tracks.
    _player_preset("prime", "Prime Video",
                   keys={"vol_up": "UP", "vol_down": "DOWN", "back_60": "", "forward_60": "",
                         "subs": "c", "audio": "a"}),
    # VLC: Space pause, Shift/Alt/Ctrl+←→ short/10 s (Skip)/1 min jumps, + - = speed,
    # e next frame, Ctrl+↑↓ volume, m, f, v subtitles, b audio, Shift+S
    # snapshot, Ctrl+Q quit, n/p next/previous; a bottom bar, a click does nothing.
    _player_preset("vlc", "VLC", look="deck", click="off", click_windowed="off",
                   keys={"back": "Alt+LEFT", "forward": "Alt+RIGHT", "back_5": "Shift+LEFT", "forward_5": "Shift+RIGHT",
                         "back_1": "", "forward_1": "", "back_60": "Ctrl+LEFT", "forward_60": "Ctrl+RIGHT",
                         "speed_up": "+", "speed_down": "-", "speed_reset": "=", "frame_next": "e",
                         "vol_up": "Ctrl+UP", "vol_down": "Ctrl+DOWN", "subs": "v", "subs_toggle": "", "audio": "b",
                         "screenshot": "S", "quit": "Ctrl+q", "next_ep": "n", "prev_ep": "p"},
                   keys2={"pause": "", "back_5": "LEFT", "forward_5": "RIGHT", "speed_up": "]", "speed_down": "["}),
    # mpv's plain controls over the hub's.
    _player_preset("mpv", "Plain mpv", design="off"),
)}


def current_player_setup():
    """Settings → Player's profile values now, keys included."""
    return {**{k: mpv_mode("mpv_" + k) for k in PLAYER_MODE_KEYS}, "look": player_look(),
            **{k: mpv_choice("mpv_" + k) for k in PLAYER_CHOICE_KEYS}, "keys": key_overrides(),
            "keys2": key2_overrides()}


def _clean_player_values(raw):
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for k, d in _player_defaults().items():
        v = raw.get(k, d)
        ok = (v in MPV_MODES if k in PLAYER_MODE_KEYS else v in PLAYER_LOOKS if k == "look"
              else v in MPV_CHOICES["mpv_" + k][1])
        out[k] = v if ok else d
    if "keys" in raw:
        k1 = raw["keys"] if isinstance(raw["keys"], dict) else {}
        k2 = raw.get("keys2") if isinstance(raw.get("keys2"), dict) else {}
        try:
            out["keys"], out["keys2"] = clean_keys(_moved(k1, PLAYER_KEYS), _moved(k2, PLAYER_KEYS2))
        except ValueError:
            out["keys"], out["keys2"] = {}, {}
    return out


def _write_player_values(vals):
    for k, v in vals.items():
        if k == "keys":
            set_player_keys(v, vals.get("keys2", {}))
        elif k == "keys2":
            continue
        else:
            set_setting("mpv_" + k, v)


PLAYER_PROFILES = Profiles("player", "mpv_player", PLAYER_PRESETS, "animehub", current_player_setup,
                           _clean_player_values, _write_player_values)


def mpv_flags():
    """The hub's flags on top of the user's mpv.conf, one per option not
    left to it. Flags beat mpv.conf for that option only."""
    out = []
    for key, (_, on, off) in MPV_OPTIONS.items():
        mode = mpv_mode(key)
        if mode != "own":
            flags = on if mode == "on" else off
            out.extend((flags,) if isinstance(flags, str) else flags)
    styled = mpv_choice("mpv_sub_styled")
    for key, flags in _CHOICE_FLAGS.items():
        if key == "mpv_sub_size":
            val = sub_size()
            if styled == "scale":
                flag = _SUB_SCALE_FLAGS.get(val) or (f"--sub-scale={int(val) / 38:.2f}" if val.isdigit() else None)
            else:
                flag = flags.get(val) or (f"--sub-font-size={val}" if val.isdigit() else None)
        elif key in ("mpv_sub_color", "mpv_sub_outline_color"):
            val = sub_color(key)
            prop = "--sub-color" if key == "mpv_sub_color" else "--sub-outline-color"
            flag = flags.get(val) or (f"{prop}={val}" if val.startswith("#") else None)
        else:
            flag = flags.get(mpv_choice(key))
        if flag:
            out.extend((flag,) if isinstance(flag, str) else flag)
    if automation_enabled("mpv_sub_sdh"):
        out.append("--sub-filter-sdh=yes")
    out.extend(_sub_font_flags())
    volume = start_volume_flag()
    if volume:
        out.append(volume)
    return out


def skip_prefs():
    out = {}
    for kind in ("op", "ed"):
        v = get_setting("skip_" + kind)
        out[kind] = v if v in SKIP_MODES else "prompt"
    return out


def _backup_payload():
    from . import backup  # backup.py needs this module
    return backup.payload()


def _update_payload():
    from . import update  # update.py needs this module
    return update.payload()


def _recap_after():
    from . import recap  # recap.py needs this module
    return str(recap.after_months())


def _discord_payload():
    from . import discord  # discord.py needs this module
    return discord.payload()


def _tools_payload():
    from . import tools  # tools.py needs this module
    return tools.payload()


def automation_enabled(key):
    default = AUTOMATION_DEFAULTS[key]
    raw = get_setting(key)
    return default if raw is None else raw == "1"


def set_automation(key, on):
    set_setting(key, "1" if on else "0")


VPN_IFACE_RE = re.compile(r"^(wg|tun|tap|ppp|ipsec|proton|pvpn|nordlynx|nordtun|mullvad|expressvpn|surfshark|cscotun|gpd|utun)", re.I)
VPN_IFACE_SKIP = re.compile(r"^(lo|tailscale|zt|docker|br-|veth|virbr|vboxnet|vmnet)", re.I)
# Windows names adapters by product ("ProtonVPN", "Mullvad"), and
# WireGuard/OpenVPN adapters after the user's tunnel, so the driver's
# description counts too. Tailscale rides Wintun as well: skip wins.
VPN_ADAPTER_RE = re.compile(r"vpn|wireguard|wintun|tap-windows|nordlynx|mullvad|proton|surfshark|cisco anyconnect|globalprotect|fortinet", re.I)
VPN_ADAPTER_SKIP = re.compile(r"tailscale|zerotier|loopback|hyper-v|virtualbox|vmware|wsl|docker|bluetooth", re.I)


def vpn_status():
    """Best-effort VPN check for the online-episode warning: an up network
    interface that is a tunnel — WireGuard/tun devices have no hardware
    address (ARPHRD_NONE, type 65534) or a VPN client's usual name. Mesh
    networks (Tailscale, ZeroTier) and container bridges don't count."""
    if system.WINDOWS:
        return _vpn_status_windows()
    if system.ANDROID:
        return android.vpn_status()  # Android hides /sys/class/net from apps (Decision 88)
    try:
        names = sorted(os.listdir("/sys/class/net"))
    except OSError:
        return {"active": False, "iface": None, "known": False}
    for n in names:
        if VPN_IFACE_SKIP.match(n):
            continue
        base = Path("/sys/class/net") / n
        try:
            state = (base / "operstate").read_text().strip()
            kind = (base / "type").read_text().strip()
        except OSError:
            continue
        if state == "down":
            continue
        if VPN_IFACE_RE.match(n) or kind == "65534":
            return {"active": True, "iface": n, "known": True}
    return {"active": False, "iface": None, "known": True}


def site_ok():
    """May the hub reach the streaming site before anyone clicked (linking,
    list refreshes, preparing)? The same rule as the play click's warning:
    with a VPN up, on a system that can't tell, or with the warning off."""
    vpn = vpn_status()
    return vpn["active"] or not vpn["known"] or not automation_enabled("vpn_warn")


def _vpn_status_windows():
    """vpn_status on Windows (TODO 74): an up adapter whose name or driver
    description reads as a VPN client's."""
    try:
        adapters = system.windows_adapters()
    except OSError:
        return {"active": False, "iface": None, "known": False}
    for name, desc, up in adapters:
        text = f"{name} {desc}"
        if up and not VPN_ADAPTER_SKIP.search(text) and VPN_ADAPTER_RE.search(text):
            return {"active": True, "iface": name, "known": True}
    return {"active": False, "iface": None, "known": True}


def default_values():
    """What a fresh install has, spelled the way Settings' rows hold it, so a
    row can tell what you changed (Decision 148)."""
    from . import recap  # recap.py needs this module
    on = {**AUTOMATION_DEFAULTS, "upscale_banners": False, "keep_running": False, "start_at_login": False}
    return {**{k: "on" if v else "off" for k, v in on.items()},
            **{k: v[0] for k, v in MPV_OPTIONS.items()}, **{k: v[0] for k, v in MPV_CHOICES.items()},
            "mpv_hwdec": "own" if system.mpv_conf_sets("hwdec") else MPV_OPTIONS["mpv_hwdec"][0],
            "mpv_look": next(iter(PLAYER_LOOKS)), "mpv_sub_font": "own", "skip_op": "prompt", "skip_ed": "prompt",
            "stream_quality": "best", "stream_mode": "sub", "stream_mode_switch": STREAM_MODE_SWITCH[0],
            "notify_airing_lists": NOTIFY_AIRING_LISTS[0], "notify_airing_delay": NOTIFY_AIRING_DELAYS[0],
            "recap_after": str(recap.AFTER_DEFAULT), "update_channel": "stable", "upscale_style": "natural"}


def settings_payload():
    """TODO 15: the settings surface's read side — the automation toggles
    (Decision 5), the running config as plain values (paths as strings,
    never the token), scan health, and the detected tools the README
    promises. The library root is chosen in the UI's folder picker
    (Decision 32: /api/browse + /api/library-root, written back to the
    config file); adopting a changed root stays explicit (Decision 23.7)."""
    with database.session(), settings_snapshot():
        return _settings_payload()


def _settings_payload():
    from . import notify, whats_new
    up = upscale.payload()
    upd = _update_payload()
    return {
        "auto_progress_sync": automation_enabled("auto_progress_sync"),
        "auto_add_watch": automation_enabled("auto_add_watch"),
        "auto_catch_up": automation_enabled("auto_catch_up"),
        "peer_bg_sync": automation_enabled("peer_bg_sync"),
        "anilist_watched": automation_enabled("anilist_watched"),
        "vpn_icon": automation_enabled("vpn_icon"),
        "vpn_warn": automation_enabled("vpn_warn"),
        "prepare_online": automation_enabled("prepare_online"),
        "aniskip": automation_enabled("aniskip"),
        "aniskip_vpn_warn": automation_enabled("aniskip_vpn_warn"),
        "upscale_banners": up["on"],
        "hide_spoilers": automation_enabled("hide_spoilers"),
        "measure_lengths": automation_enabled("measure_lengths"),
        "remember_tracks": automation_enabled("remember_tracks"),
        "phone_play_both": automation_enabled("phone_play_both"),
        "notify_enabled": automation_enabled("notify_enabled"),
        "notify_airing": automation_enabled("notify_airing"),
        "notify_downloads": automation_enabled("notify_downloads"),
        "notify_updates": automation_enabled("notify_updates"),
        # additive: device-local notifications status & options
        "notify": notify.status_payload(),
        # additive (Decision 85): the "Remember Season 1?" popup and its wait in months
        "recap_ask": automation_enabled("recap_ask"),
        "recap_after": _recap_after(),
        # additive (Decision 45): mpv options, "on" / "off" / "own"
        "mpv": {**{key[4:]: mpv_mode(key) for key in MPV_OPTIONS}, "marks": automation_enabled("mpv_marks"),
                "sub_sdh": automation_enabled("mpv_sub_sdh"),
                "look": player_look(), "looks": list(PLAYER_LOOKS),
                **{key[4:]: mpv_choice(key) for key in MPV_CHOICES},
                # additive (Decision 147): their mpv.conf has shaders, which "Sharper video: off" keeps
                "own_shaders": (own := system.mpv_conf_sets("glsl-shaders")),
                "sharp": "off" if not own and mpv_choice("mpv_sharp") == "none" else mpv_choice("mpv_sharp"),
                "sub_size": sub_size(), "sub_color": sub_color("mpv_sub_color"),
                "sub_outline_color": sub_color("mpv_sub_outline_color"), "sub_font": sub_font(),
                **SUB_PROFILES.payload("sub"),
                # additive (TODO 296): Settings → Player profiles
                **PLAYER_PROFILES.payload("player"),
                "keys": player_keys(), "key_defaults": PLAYER_KEYS,
                # additive (TODO 296): each action's second key
                "keys2": player_keys2(), "key2_defaults": PLAYER_KEYS2},
        # additive (Decision 51): the server without the window; only the desktop app can
        "background_ok": background.launcher() is not None,
        "keep_running": config.KEEP_RUNNING,
        "start_at_login": config.START_AT_LOGIN,
        "update": upd,
        # additive: bundled highlights for Stable releases and Unstable builds
        "whats_new": whats_new.payload(upd),
        # Flat as well: a Settings switch reads its own key (`adv` in app.js).
        "update_check": automation_enabled("update_check"),
        "update_vpn_only": automation_enabled("update_vpn_only"),
        "tour_done": get_setting("tour_done") == "1",
        # additive: the first-play explainer has been seen
        "play_tip_done": get_setting("play_tip_done") == "1",
        # Additive: the Android app's one-time offer of AniSkip was answered (TODO 348).
        "aniskip_asked": get_setting("aniskip_asked") == "1",
        # additive: opening/ending skip modes, {"op": …, "ed": …}
        "skip": skip_prefs(),
        "library_root": str(config.LIBRARY) if config.LIBRARY else None,
        # additive (Decision 42): extra folders, [{id, path, state ok/missing}]
        "library_extra": [{"id": n, "path": str(p), "state": "ok" if p.is_dir() else "missing"}
                          for n, p in config.EXTRA],
        "data_dir": str(config.DATA),
        "config_path": str(CONFIG_PATH),
        "port": config.PORT,
        "window": config.WINDOW,
        "scan": dict(library.scan_state),
        "tools": {"mpv": system.find_program("mpv"), "ani-cli": anicli.anicli_path(), "upscayl": up["found"]},
        # additive: banner upscaling — on/off, where Upscayl is, worker progress
        "upscale": up,
        # additive: episode lengths read from the files — on/off, tool, progress
        "lengths": lengths.payload(),
        # additive: the tour's last page says "mpv 0.39 found"
        "mpv_version": mpv_version(),
        # ani-cli bridge preferences: quality + default audio for new links.
        "stream": {**anicli.stream_prefs(), "version": anicli.anicli_version(),
                   "check": anicli.anicli_check(), **anicli.anicli_status(),
                   "qualities": list(anicli.STREAM_QUALITIES),
                   # additive (TODO 324): switching Sub/Dub on a downloaded show
                   "mode_switch": stream_mode_switch()},
        # additive (Decision 88): the hub runs inside the Android app; with no
        # PC, every episode plays in the phone player. termux: why ani-cli
        # can't be reached in Termux, "" when it can.
        "android": system.ANDROID,
        # additive (Decision 88): the app may read the phone's files (Android's "All files access").
        "files_ok": system.ANDROID and android.files_ok(),
        "termux": android.problem() if system.ANDROID else "",
        # additive (TODO 249): live Termux download readiness (files, library, yt-dlp/ffmpeg, storage, installer)
        "dl_ready": android.dl_status() if system.ANDROID else None,
        # additive (Decision 126): what friends see in Discord, {ok, on, state, text}
        "discord": _discord_payload(),
        "discord_status": automation_enabled("discord_status"),
        # additive (Decision 134): backup and restore — {ok, dir, at, error, undo}
        "backup": _backup_payload(),
        # additive (Decision 148): a fresh install's value of every row, {key: value}
        "defaults": default_values(),
        # additive (Decision 87): Windows installs its tools on a click — can / missing / job
        "tools_install": _tools_payload(),
    }


_mpv_versions = {}


def mpv_version():
    """"0.39.0" from `mpv --version` (asked once per mpv path), or None."""
    exe = system.find_program("mpv")
    if not exe:
        return None
    if exe not in _mpv_versions:
        try:
            out = subprocess.run([exe, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, timeout=10, **system.quiet()).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        m = re.match(r"mpv\s+v?(\d[\w.+-]*)", out.strip())
        _mpv_versions[exe] = m.group(1) if m else None
    return _mpv_versions[exe]


def adopt_root():
    """Decision 23.7: adopting a changed library root is an explicit step,
    never a silent scan side effect. Marks the configured root as the
    indexed one, which lifts the root-changed tombstone guard so the next
    scan (GET /api/library re-scans every call) records the old root's rows
    as gone."""
    if config.LIBRARY is None:
        return {"error": "No library folder is configured.", "ok": False}
    set_setting("library_root", str(config.LIBRARY))
    library.scan_state["root"] = "ok"
    return {"ok": True, "library_root": str(config.LIBRARY)}


def _user_dir(path):
    """An absolute, normalized folder path from user input. normpath keeps
    the user's own spelling (no symlink resolution: /mnt/Storage stays
    /mnt/Storage even if it links elsewhere). Raises ValueError with a
    message meant for the UI."""
    p = os.path.expanduser(path.strip())
    if not os.path.isabs(p):
        raise ValueError("Enter a full folder path, e.g. %s." % (r"D:\Anime" if system.WINDOWS else "/home/you/Anime"))
    p = Path(os.path.normpath(p))
    if not p.is_dir():
        raise ValueError(f"Not a folder: {p}")
    return p


def browse_dirs(path=None):
    """The library folder picker's read side (Decision 32): one level of
    subfolders so the UI can walk to a folder. Folders only, hidden ones
    skipped. The hub only answers its own localhost page (check_local), so
    this lists nothing the user's file manager wouldn't. Places are the
    usual Linux mount spots plus home, for drives outside $HOME."""
    if path in (None, ""):
        base = config.LIBRARY if config.LIBRARY and config.LIBRARY.is_dir() else system.browse_start()
    else:
        base = _user_dir(path)
    try:
        with os.scandir(base) as it:
            dirs = sorted((e.name for e in it
                           if not e.name.startswith(".") and e.is_dir()),
                          key=str.casefold)
    except PermissionError:
        raise ValueError(f"Can't open {base}: permission denied.")
    except OSError as e:
        raise ValueError(f"Can't open {base}: {e.strerror or e}.")
    return {
        "path": str(base),
        "parent": str(base.parent) if base.parent != base else None,
        "dirs": [{"name": d, "path": str(base / d)} for d in dirs],
        "places": [{"label": label, "path": str(p)} for label, p in system.browse_places()],
    }


def make_dir(parent, name):
    """Create a subfolder inside an existing browsed folder and return its
    browse listing so the picker steps straight into it."""
    base = _user_dir(parent)
    clean = system.check_folder_name(name)
    target = base / clean
    if target.exists() or target.is_symlink():
        if target.is_dir():
            raise ValueError(f"A folder named “{clean}” already exists here.")
        raise ValueError(f"A file named “{clean}” already exists here.")
    try:
        target.mkdir()
    except FileExistsError:
        raise ValueError(f"A folder or file named “{clean}” already exists here.")
    except PermissionError:
        raise ValueError(f"Can't create a folder in {base}: permission denied.")
    except OSError as e:
        raise ValueError(f"Can't create folder: {e.strerror or e}.")
    listing = browse_dirs(str(target))
    return {"ok": True, "created": str(target), **listing}


# Two settings saved at once (the PC and a phone) must not both rewrite the
# file from the same old copy, nor share the temp file.
_config_lock = threading.Lock()


def write_config_key(key, value):
    """Set one key in the config file, keeping every other key (unknown
    ones included) as the user wrote them. A missing file is created; an
    unreadable one is refused rather than overwritten — it is the user's
    file. Written via a temp file + rename so a crash never truncates it."""
    with _config_lock:
        _write_config_key(key, value)


def _write_config_key(key, value):
    path = CONFIG_PATH
    try:
        # utf-8-sig: Windows editors may start the file with a BOM.
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as e:  # ValueError: bad JSON or not UTF-8
        raise ValueError(f"Could not read the config file {path} ({e}) — fix or remove it first.")
    if not isinstance(raw, dict):
        raise ValueError(f"The config file {path} must contain a JSON object — fix or remove it first.")
    raw[key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    system.replace(tmp, path)


def set_upscale(on):
    """Settings' banner-upscaling switch: saved as 'upscale_banners' in the
    config file (where it always lived), applied at once. Off puts the
    AniList originals back (after the run in progress, if any)."""
    write_config_key("upscale_banners", bool(on))
    config.UPSCALE_BANNERS = bool(on)
    if on:
        upscale.turned_on()
    else:
        upscale.turned_off()


def set_background(key, on):
    """Settings' two server switches (Decision 51). They live in the config
    file because the desktop wrapper reads them, and it can't read the
    database. The wrapper picks up a change within a second."""
    if not background.launcher():
        raise ValueError("Only the desktop app can do this.")
    if key == "start_at_login":
        try:
            background.set_login(on)
        except (OSError, subprocess.SubprocessError) as e:
            raise ValueError(f"Could not change the login entry: {e}")
    write_config_key(key, bool(on))
    setattr(config, key.upper(), bool(on))


def _write_extra(extra):
    write_config_key("library_extra", [{"id": n, "path": str(p)} for n, p in extra])
    config.EXTRA = tuple(extra)
    CONFIG["library_extra"] = list(extra)


def add_library_extra(path):
    """Decision 42: one more library folder. It gets the next unused
    number — or its old one, when the same folder was added before — so
    its shows keep their history. Folders inside each other are refused
    (their files would show up twice)."""
    if config.LIBRARY is None:
        raise ValueError("Choose the main library folder first.")
    p = _user_dir(path)
    for _, other in library.roots():
        a, b = p.resolve(), other.resolve()
        if a == b:
            raise ValueError("That folder is already in your library.")
        if a.is_relative_to(b) or b.is_relative_to(a):
            raise ValueError(f"That folder is inside {other} or holds it — pick one that isn't.")
    try:
        known = json.loads(get_setting("library_extra_known") or "{}")
    except ValueError:
        known = {}
    used = {n for n, _ in config.EXTRA} | set(known.values())
    n = known.get(str(p)) if known.get(str(p)) not in {m for m, _ in config.EXTRA} else None
    n = n or max(used | {1}) + 1
    known[str(p)] = n
    set_setting("library_extra_known", json.dumps(known))
    _write_extra([*config.EXTRA, (n, p)])
    return {"ok": True, "id": n, "path": str(p)}


def remove_library_extra(n):
    """Stop scanning an extra folder. Its watch history stays (17.3) and
    comes back if the folder is added again."""
    if n not in {m for m, _ in config.EXTRA}:
        raise ValueError("No such extra folder.")
    _write_extra([(m, p) for m, p in config.EXTRA if m != n])
    return {"ok": True}


def set_library_root(path, adopt=False):
    """Decision 32: the library folder is chosen in the UI and written back
    to the config file's library_root, effective immediately (the next
    /api/library call scans it). Decision 23.7 still holds: switching away
    from an indexed root only tombstones the old one with adopt=True — the
    UI sends that after the user confirmed the switch; without it the scan
    flags the root as changed and the "Connect folder" step remains."""
    p = _user_dir(path)
    write_config_key("library_root", str(p))
    config.LIBRARY = p
    CONFIG["library_root"] = p
    if adopt:
        set_setting("library_root", str(p))
        library.scan_state["root"] = "ok"
    return {"ok": True, "library_root": str(p)}
