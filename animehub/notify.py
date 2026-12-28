"""Device-local native notifications (Linux, Windows, Android).

Fires native OS notifications for:
  - Airing episodes (from schedule.json's exact AniList airingAt timestamps,
    with optional post-airing delay, list scope, per-show bell/mute overrides,
    watched-episode skipping, baseline seeding on first enable, and batching
    when multiple episodes aired while away).
  - Downloads finished / failed (batched per show so a whole-season download
    produces one summary instead of a storm).
  - App and ani-cli updates (riding the existing consented update check).

Zero external Python dependencies, zero external servers:
  - Linux: `notify-send` (with `--action` + `--wait` when libnotify >= 0.8).
  - Windows: WinRT Toast via hidden PowerShell (`CREATE_NO_WINDOW`). A click
    goes to AnimeHub.exe through its own link type (`animehub:open/<route>`,
    `animehub:act/<tok>/<route>`), or, without the exe, to the browser
    (`http://127.0.0.1:<port>/notify-action/<tok>`). Tokens are single-use.
  - Android: `io.github.elias8832.animehub.Notifier` (immediate posts +
    local `AlarmManager` scheduling for upcoming airings while the app is closed).
"""

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from . import alpics, anicli, background, database, schedule, settings, system, util
from .config import config

PREF_MODES = ("on", "mute")
FRESH_WINDOW = 24 * 3600       # never fire airings older than 24 h
SENT_KEEP_DAYS = 120           # prune old dedupe rows periodically
ACTION_TTL = 24 * 3600         # one-time action tokens for Windows toasts
GO_TTL = 15                    # how long an open page can still pick up show_route
LINUX_WAIT_TIMEOUT = 15 * 60   # max seconds a `notify-send --wait` child stays alive
CHECK_EVERY = 60               # airing loop interval in seconds
SCHEDULE_AHEAD_DAYS = 7        # how far ahead Android schedules local alarms
SCHEDULE_LIMIT = 24            # max upcoming alarms pushed to Android

_ROUTE_RE = re.compile(r"^[A-Za-z0-9_/-]{1,80}\Z")

_lock = threading.Lock()
_wake = threading.Event()
_dl_batches = {}               # media_id -> {"show": str, "ok": [tok], "fail": [(tok, err)]}
_actions = {}                  # token -> {"action", "route", "media_id", "ep", "exp"}
_go = None                     # {"route", "n"}: where the open app window should go
_linux_actions_cap = None      # cached bool: notify-send supports --action
_last_prune = 0.0

_WEB_DIR = Path(__file__).resolve().parent.parent / "web"
_DEFAULT_ICON = _WEB_DIR / "icon-192.png"


def _now_iso():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _safe_route(route):
    r = (route or "").strip().lstrip("#/")
    return r if _ROUTE_RE.fullmatch(r) else "home"


# --- per-show overrides & dedupe log --------------------------------------

def all_prefs():
    """Map of str(media_id) -> 'on' | 'mute'."""
    with database.db() as c:
        rows = c.execute("SELECT media_id, mode FROM notify_prefs").fetchall()
    return {str(mid): mode for mid, mode in rows if mode in PREF_MODES}


def pref_for(media_id):
    if not media_id:
        return None
    with database.db() as c:
        row = c.execute("SELECT mode FROM notify_prefs WHERE media_id=?", (int(media_id),)).fetchone()
    return row[0] if row and row[0] in PREF_MODES else None


def _skip_aired(media_id, now=None):
    """Following a show starts with its next episode: one that already aired
    never pings."""
    t = float(now if now is not None else time.time())
    late = t - int(settings.notify_airing_delay()) * 60
    for item in (schedule._read() or {}).get("items") or ():
        if item.get("id") == media_id and "ep" in item and float(item.get("at") or 0) <= late:
            _mark_sent("airing", f"{media_id}:{int(item['ep'])}", t)


def set_pref(media_id, mode, now=None):
    """Set a show's notification override: 'on', 'mute', or None/'default'."""
    if isinstance(media_id, bool) or not isinstance(media_id, int) or media_id <= 0:
        raise ValueError("'media_id' must be a positive integer")
    if mode in (None, "", "default"):
        with database.db() as c:
            c.execute("DELETE FROM notify_prefs WHERE media_id=?", (media_id,))
        res = None
    elif mode in PREF_MODES:
        with database.db() as c:
            c.execute(
                "INSERT INTO notify_prefs(media_id, mode, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(media_id) DO UPDATE SET mode=excluded.mode, updated_at=excluded.updated_at",
                (media_id, mode, _now_iso()),
            )
        res = mode
        if mode == "on":
            _skip_aired(media_id, now)
    else:
        raise ValueError("'mode' must be one of: on, mute, default")
    refresh_android_schedule()
    _wake.set()
    return res


def _was_sent(kind, key):
    with database.db() as c:
        return c.execute("SELECT 1 FROM notify_sent WHERE kind=? AND key=?", (kind, key)).fetchone() is not None


def _mark_sent(kind, key, now=None):
    ts = float(now if now is not None else time.time())
    with database.db() as c:
        c.execute(
            "INSERT OR IGNORE INTO notify_sent(kind, key, sent_at) VALUES(?,?,?)",
            (kind, key, ts),
        )


def _prune_sent(now=None):
    global _last_prune
    t = float(now if now is not None else time.time())
    if t - _last_prune < 6 * 3600:
        return
    _last_prune = t
    cutoff = t - SENT_KEEP_DAYS * 86400
    with database.db() as c:
        c.execute("DELETE FROM notify_sent WHERE sent_at < ?", (cutoff,))


# --- capability & status payload ------------------------------------------

def _linux_notify_bin():
    return shutil.which("notify-send")


def _linux_supports_actions():
    global _linux_actions_cap
    if _linux_actions_cap is not None:
        return _linux_actions_cap
    exe = _linux_notify_bin()
    if not exe:
        _linux_actions_cap = False
        return False
    try:
        out = subprocess.run(
            [exe, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
        _linux_actions_cap = "--action" in out and "--wait" in out
    except (OSError, subprocess.SubprocessError):
        _linux_actions_cap = False
    return _linux_actions_cap


def _android_permission():
    """Return True/False on Android, None elsewhere."""
    if not system.ANDROID:
        return None
    try:
        from java import jclass
        return bool(jclass("io.github.elias8832.animehub.Notifier").hasPermission())
    except Exception:
        return None


def _windows_off():
    """Windows takes a toast and shows nothing while notifications are off
    there, for everything or for Anime Hub. Its switches say so ("" = on)."""
    import winreg
    base = "Software\\Microsoft\\Windows\\CurrentVersion\\"
    for path, name, what in (("PushNotifications", "ToastEnabled", "Notifications are off"),
                             ("Notifications\\Settings\\" + WINDOWS_APP_ID, "Enabled", "Anime Hub's notifications are off")):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base + path) as key:
                if winreg.QueryValueEx(key, name)[0] == 0:
                    return what + " in Windows. Turn them on in Windows Settings → System → Notifications."
        except OSError:
            pass  # never touched: on
    return ""


def status_payload():
    """Additive `notify` block inside `/api/settings`."""
    supported = True
    blocked = False
    reason = ""
    can_actions = True
    perm = None
    if system.ANDROID:
        perm = _android_permission()
        if perm is False:
            reason = "Allow notifications in Android to receive pings."
    elif system.WINDOWS:
        supported = bool(shutil.which("powershell.exe") or shutil.which("powershell"))
        if not supported:
            reason = "PowerShell is needed for Windows notifications."
        else:
            reason = _windows_off()
            blocked = bool(reason)
    else:
        exe = _linux_notify_bin()
        supported = bool(exe)
        can_actions = _linux_supports_actions() if supported else False
        if not supported:
            reason = "Install libnotify (notify-send) to enable desktop notifications."
    return {
        "enabled": settings.automation_enabled("notify_enabled"),
        "airing": settings.automation_enabled("notify_airing"),
        "airing_lists": settings.notify_airing_lists(),
        "airing_delay": settings.notify_airing_delay(),
        "downloads": settings.automation_enabled("notify_downloads"),
        "updates": settings.automation_enabled("notify_updates"),
        "supported": supported,
        "blocked": blocked,
        "can_actions": can_actions,
        "permission": perm,
        "reason": reason,
    }


def on_settings_changed(changed, prev_enabled=None, now=None):
    """React when any notification setting is updated via POST /api/settings."""
    t = float(now if now is not None else time.time())
    if "notify_enabled" in changed:
        now_on = settings.automation_enabled("notify_enabled")
        if now_on and not prev_enabled:
            # Seed baseline so enabling notifications never spams past airings.
            settings.set_setting("notify_enabled_at", str(int(t)))
    if "notify_airing" in changed or "notify_airing_lists" in changed:
        # More shows count from now on; what they aired before stays quiet.
        settings.set_setting("notify_enabled_at", str(int(t)))
    if any(k in changed for k in ("notify_enabled", "notify_airing", "notify_airing_lists", "notify_airing_delay")):
        refresh_android_schedule()
        _wake.set()


# --- artwork lookup (local cache only, never network) ---------------------

def _poster_path(media_id, entry=None):
    """Best local image path for a show's notification icon, or the app icon."""
    if media_id:
        try:
            with database.db() as c:
                row = c.execute(
                    "SELECT poster FROM shows_meta WHERE anilist_id=? AND poster IS NOT NULL LIMIT 1",
                    (int(media_id),),
                ).fetchone()
            if row and row[0]:
                p = Path(row[0])
                if not p.is_absolute():
                    p = config.DATA / p
                if p.is_file():
                    return str(p)
        except Exception as e:
            util.log_once("notification without its poster: %r" % e)
        # Check cached AniList PNG→JPEG copy if available.
        cover = (entry or {}).get("cover") or (entry or {}).get("poster") or ""
        if isinstance(cover, str) and cover.startswith(alpics.BASE):
            rel = cover[len(alpics.BASE):]
            if alpics.PATH.fullmatch(rel):
                cand = alpics.folder() / (alpics._name(rel) + ".jpg")
                if cand.is_file():
                    return str(cand)
    if _DEFAULT_ICON.is_file():
        return str(_DEFAULT_ICON)
    return ""


# --- airing eligibility & checking ----------------------------------------

def _qualifies(status, pref, lists_mode):
    if pref == "mute":
        return False
    if pref == "on":
        return True
    st = (status or "").upper()
    if lists_mode == "watching":
        return st in ("CURRENT", "REPEATING")
    if lists_mode == "watching_planning":
        return st in ("CURRENT", "REPEATING", "PLANNING")
    return st in ("CURRENT", "REPEATING", "PAUSED", "PLANNING")


def _episode_watched_locally(media_id, ep_num):
    """True when the user already marked this episode watched locally."""
    try:
        sid = f"stream:{int(media_id)}:{int(ep_num)}"
        with database.db() as c:
            row = c.execute("SELECT watched FROM episodes WHERE id=?", (sid,)).fetchone()
            if row and row[0]:
                return True
            # Also check any local file recorded with matching media_id + ep number.
            rows = c.execute(
                "SELECT id FROM episodes WHERE watched=1 AND id NOT LIKE 'stream:%'"
            ).fetchall()
            if not rows:
                return False
            watched_ids = {r[0] for r in rows}
        from . import library, streaming
        scan = library.scan_library()
        files, _ = streaming.entry_files(scan, int(media_id))
        for e in files or ():
            if e.get("number") == int(ep_num) and e.get("id") in watched_ids:
                return True
    except Exception as e:
        util.log_once("can't tell whether an episode is watched, so it may be announced: %r" % e)
    return False


def _entry_title(entry, media_id):
    return (entry or {}).get("title") or (entry or {}).get("name") or f"Anime #{media_id}"


def _airing_candidates(now=None):
    """Shared context for check_airing and upcoming_airings."""
    from . import anilist
    t = float(now if now is not None else time.time())
    if anilist.account_name() is None:
        return t, None, None
    data = anilist.anilist_cache_stale()
    if not data or not isinstance(data.get("entries"), list):
        return t, None, None
    sched = schedule._read()
    if not sched or not isinstance(sched.get("items"), list):
        return t, data, None
    account = anilist.account_id()
    if account is not None and sched.get("account_id") is not None and sched.get("account_id") != account:
        return t, data, None
    return t, data, sched


def _can_download_action():
    if system.ANDROID:
        return True
    return bool(anicli.anicli_path())


def _downloads_itself(media_id):
    from . import autodl
    return autodl.is_on(media_id)


def _alarm_id(media_id, ep):
    """One id per episode, shared by Android's alarm and its notification."""
    return ((media_id * 10000) + (ep % 10000)) & 0x7FFFFFFF


def _alarm_already_showed(media_id, ep):
    """Android: True when the episode's own alarm posted it (also while the
    app was closed). Otherwise it is claimed here, so a late alarm stays quiet."""
    if not system.ANDROID:
        return False
    try:
        from java import jclass
        return not jclass("io.github.elias8832.animehub.Notifier").claimAiring(_alarm_id(media_id, ep))
    except Exception as e:
        util.log("android notify claim failed: %s" % e)
        return False


def check_airing(now=None):
    """Inspect cached schedule.json and fire airing notifications for due episodes.
    Returns the number of episodes notified (useful for tests)."""
    if not (settings.automation_enabled("notify_enabled") and settings.automation_enabled("notify_airing")):
        return 0
    t = float(now if now is not None else time.time())
    _prune_sent(t)
    raw_at = settings.get_setting("notify_enabled_at")
    try:
        enabled_at = float(raw_at) if raw_at else 0.0
    except ValueError:
        enabled_at = 0.0
    if enabled_at <= 0.0:
        # First run without a baseline: seed now so we never spam backlog.
        settings.set_setting("notify_enabled_at", str(int(t)))
        return 0

    t, data, sched = _airing_candidates(t)
    if not data or not sched:
        return 0

    entries = {int(e["id"]): e for e in data.get("entries") or () if e.get("id")}
    prefs = all_prefs()
    lists_mode = settings.notify_airing_lists()
    delay = int(settings.notify_airing_delay()) * 60
    today = datetime.fromtimestamp(t).strftime("%Y-%m-%d")

    due = []
    for item in sched.get("items") or ():
        mid = item.get("id")
        if not mid or int(mid) not in entries:
            continue
        mid = int(mid)
        entry = entries[mid]
        if not _qualifies(entry.get("status"), prefs.get(str(mid)), lists_mode):
            continue

        if "ep" in item and "at" in item:
            ep = int(item["ep"])
            fire_at = float(item["at"]) + delay
            if fire_at > t or fire_at < enabled_at or (t - fire_at) > FRESH_WINDOW:
                continue
            key = f"{mid}:{ep}"
            if _was_sent("airing", key):
                continue
            if int(entry.get("progress") or 0) >= ep or _episode_watched_locally(mid, ep):
                _mark_sent("airing", key, t)
                continue
            if _alarm_already_showed(mid, ep):
                _mark_sent("airing", key, t)
                continue
            due.append({
                "kind": "ep",
                "key": key,
                "media_id": mid,
                "ep": ep,
                "title": _entry_title(entry, mid),
                "icon": _poster_path(mid, entry),
                "fire_at": fire_at,
            })
        elif item.get("date") == today:
            if t < enabled_at:
                continue
            key = f"{mid}:start:{today}"
            if _was_sent("airing", key):
                continue
            if int(entry.get("progress") or 0) >= 1 or _episode_watched_locally(mid, 1):
                _mark_sent("airing", key, t)
                continue
            due.append({
                "kind": "start",
                "key": key,
                "media_id": mid,
                "ep": 1,
                "title": _entry_title(entry, mid),
                "icon": _poster_path(mid, entry),
                "fire_at": t,
            })

    if not due:
        return 0

    # Mark sent before firing so concurrent calls can never duplicate.
    for d in due:
        _mark_sent("airing", d["key"], t)

    if len(due) == 1:
        d = due[0]
        body = f"Episode {d['ep']} is out" if d["kind"] == "ep" else "Starts today"
        actions = []
        if d["kind"] == "ep":
            actions.append(("play", "Play"))
            if _can_download_action() and not _downloads_itself(d["media_id"]):
                actions.append(("download", "Download"))
        send(
            title=d["title"],
            body=body,
            channel="airing",
            route=f"franchise/{d['media_id']}",
            icon=d["icon"],
            actions=actions,
            meta={"media_id": d["media_id"], "ep": d["ep"]},
        )
    else:
        due.sort(key=lambda x: x["fire_at"], reverse=True)
        bits = [
            f"{d['title']} E{d['ep']}" if d["kind"] == "ep" else f"{d['title']} starts today"
            for d in due[:3]
        ]
        if len(due) > 3:
            bits.append(f"+{len(due) - 3} more")
        send(
            title=f"{len(due)} new episodes aired",
            body=", ".join(bits),
            channel="airing",
            route="week",
            icon=due[0]["icon"],
            actions=[],
            meta={},
        )
    return len(due)


def upcoming_airings(now=None, limit=SCHEDULE_LIMIT):
    """Next upcoming airing alerts within SCHEDULE_AHEAD_DAYS (for Android AlarmManager)."""
    if not (settings.automation_enabled("notify_enabled") and settings.automation_enabled("notify_airing")):
        return []
    t, data, sched = _airing_candidates(now)
    if not data or not sched:
        return []
    entries = {int(e["id"]): e for e in data.get("entries") or () if e.get("id")}
    prefs = all_prefs()
    lists_mode = settings.notify_airing_lists()
    delay = int(settings.notify_airing_delay()) * 60
    horizon = t + SCHEDULE_AHEAD_DAYS * 86400
    can_dl = _can_download_action()

    out = []
    for item in sched.get("items") or ():
        mid = item.get("id")
        if not mid or int(mid) not in entries or "ep" not in item or "at" not in item:
            continue
        mid = int(mid)
        entry = entries[mid]
        if not _qualifies(entry.get("status"), prefs.get(str(mid)), lists_mode):
            continue
        ep = int(item["ep"])
        fire_at = float(item["at"]) + delay
        if fire_at <= t or fire_at > horizon:
            continue
        if _was_sent("airing", f"{mid}:{ep}"):
            continue
        if int(entry.get("progress") or 0) >= ep:
            continue
        out.append({
            "id": _alarm_id(mid, ep),
            "media_id": mid,
            "ep": ep,
            "title": _entry_title(entry, mid),
            "body": f"Episode {ep} is out",
            "fire_at_ms": int(fire_at * 1000),
            "route": f"franchise/{mid}",
            "icon": _poster_path(mid, entry),
            "can_download": can_dl,
        })
    out.sort(key=lambda x: x["fire_at_ms"])
    return out[:limit]


def refresh_android_schedule():
    """Push upcoming airing alarms to Android's AlarmManager (no-op off Android)."""
    if not system.ANDROID:
        return
    try:
        from java import jclass
    except ImportError:
        return
    try:
        items = upcoming_airings()
        jclass("io.github.elias8832.animehub.Notifier").scheduleAirings(json.dumps(items))
    except Exception as e:
        util.log("android notify schedule failed: %s" % e)


# --- download & update hooks ----------------------------------------------

def on_download_event(job, ok, remaining_for_show=0):
    """Called by downloader when a job completes, fails or (ok=None) is cancelled.
    Batches multi-episode downloads for the same show into one summary; a
    cancelled episode isn't counted, but can be the one the summary waited for.
    The same goes for a failed one that is tried again by itself (autodl.py)."""
    mid = int(job.get("media_id") or 0)
    if not (settings.automation_enabled("notify_enabled") and settings.automation_enabled("notify_downloads")):
        with _lock:
            _dl_batches.pop(mid, None)
        return False
    show = job.get("show") or f"Anime #{mid}"
    tok = str(job.get("token") or "")
    err = job.get("error") or ""

    batch_to_send = None
    with _lock:
        b = _dl_batches.setdefault(mid, {"show": show, "ok": [], "fail": []})
        b["show"] = show
        if ok is None:
            pass
        elif ok:
            b["ok"].append(tok)
        elif ok is not None:
            b["fail"].append((tok, err))
        if remaining_for_show <= 0:
            batch_to_send = _dl_batches.pop(mid, None)

    if not batch_to_send or not (batch_to_send["ok"] or batch_to_send["fail"]):
        return False

    oks = batch_to_send["ok"]
    fails = batch_to_send["fail"]
    icon = _poster_path(mid)
    route = f"franchise/{mid}" if mid else "home"

    if len(oks) == 1 and not fails:
        ep_num = int(oks[0]) if oks[0].isdigit() else None
        send(
            title=show,
            body=f"Episode {oks[0]} downloaded",
            channel="downloads",
            route=route,
            icon=icon,
            actions=[("play", "Play")] if (mid and ep_num) else [],
            meta={"media_id": mid, "ep": ep_num},
        )
    elif len(oks) > 1 and not fails:
        first_ep = int(oks[0]) if oks[0].isdigit() else None
        send(
            title=show,
            body=f"{len(oks)} episodes downloaded",
            channel="downloads",
            route=route,
            icon=icon,
            actions=[("play", "Play")] if (mid and first_ep) else [],
            meta={"media_id": mid, "ep": first_ep},
        )
    elif not oks and len(fails) == 1:
        ftok, ferr = fails[0]
        ep_num = int(ftok) if ftok.isdigit() else None
        body = f"Episode {ftok} download failed" + (f" — {ferr}" if ferr else "")
        send(
            title=show,
            body=body,
            channel="downloads",
            route=route,
            icon=icon,
            actions=[("retry_download", "Retry")] if (mid and ftok) else [],
            meta={"media_id": mid, "ep": ep_num or ftok},
        )
    elif not oks and len(fails) > 1:
        send(
            title=show,
            body=f"{len(fails)} episodes failed to download",
            channel="downloads",
            route=route,
            icon=icon,
            actions=[],
            meta={"media_id": mid},
        )
    else:
        send(
            title=show,
            body=f"{len(oks)} downloaded · {len(fails)} failed",
            channel="downloads",
            route=route,
            icon=icon,
            actions=[],
            meta={"media_id": mid},
        )
    return True


def on_update_found(kind, label):
    """Called when a consented update check finds a newer AnimeHub or ani-cli."""
    if not label:
        return False
    if not (settings.automation_enabled("notify_enabled") and settings.automation_enabled("notify_updates")):
        return False
    key = f"{kind}:{label}"
    if _was_sent("update", key):
        return False
    _mark_sent("update", key)
    if kind == "anicli":
        send(
            title=f"ani-cli {label} is out",
            body="Open Settings to update.",
            channel="updates",
            route="settings/online",
            icon=_poster_path(0),
            actions=[],
            meta={},
        )
    else:
        send(
            title=f"Anime Hub {label} is out",
            body="Open Settings to install.",
            channel="updates",
            route="settings/data",
            icon=_poster_path(0),
            actions=[],
            meta={},
        )
    return True


def send_test():
    """Explicit test button from Settings → Notifications."""
    st = status_payload()
    here = "this phone" if system.ANDROID else "the PC"
    if not st["supported"]:
        return {"error": st["reason"] or f"Notifications aren't available on {here}."}
    if system.ANDROID and st["permission"] is False:
        return {"error": "Allow notifications in Android first."}
    if st.get("blocked"):
        return {"error": st["reason"]}
    ok = send(
        title="Anime Hub",
        body=f"Notifications are working on {here}.",
        channel="updates",
        route="settings/notify",
        icon=_poster_path(0),
        actions=[],
        meta={},
    )
    return {"ok": True} if ok else {"error": "Could not send a test notification."}


# --- action tokens & execution (click / Play / Download / Retry) ----------

def _register_action(action, route, meta=None):
    now = time.time()
    tok = secrets.token_hex(24)
    entry = {
        "action": action,
        "route": _safe_route(route),
        "media_id": (meta or {}).get("media_id"),
        "ep": (meta or {}).get("ep"),
        "exp": now + ACTION_TTL,
    }
    with _lock:
        # Opportunistically drop expired tokens.
        expired = [k for k, v in _actions.items() if v["exp"] <= now]
        for k in expired:
            _actions.pop(k, None)
        _actions[tok] = entry
    return tok


def lookup_action(token):
    """Peek a registered action without consuming it (for GET confirmation page)."""
    now = time.time()
    with _lock:
        item = _actions.get(token)
        if not item or item["exp"] <= now:
            _actions.pop(token, None)
            return None
        return dict(item)


def consume_action(token, execute=True):
    """Consume (and optionally execute) a registered one-time action token."""
    now = time.time()
    with _lock:
        item = _actions.pop(token, None)
    if not item or item["exp"] <= now:
        return {"error": "This notification action has expired."}
    if not execute:
        return {"ok": True, "route": item["route"]}
    return handle_action(item["action"], item)


def _open_route(route):
    """Open or focus AnimeHub at `#<route>`."""
    safe = _safe_route(route)
    if system.ANDROID:
        return {"ok": True, "route": safe}
    wrapper = background.launcher()
    if wrapper:
        try:
            subprocess.Popen(
                [wrapper, "--route", safe],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **system.quiet(),
            )
            return {"ok": True, "route": safe}
        except OSError as e:
            util.log("notification open wrapper failed: %s" % e)
    url = f"http://127.0.0.1:{config.PORT}/#{safe}"
    try:
        webbrowser.open(url)
    except Exception as e:
        util.log("notification open browser failed: %s" % e)
    return {"ok": True, "route": safe}


def show_route(route):
    """AnimeHub.exe brought the open window to the front (Windows, TODO 357):
    its page picks the place up from /api/now and goes there."""
    global _go
    _go = {"route": _safe_route(route), "n": int(time.time() * 1000)}
    return {"ok": True, "route": _go["route"]}


def pending_route():
    """For /api/now: the last show_route, for a few seconds."""
    go = _go
    return go if go and time.time() * 1000 - go["n"] < GO_TTL * 1000 else None


def _vpn_blocks_online():
    """True when online playback/download must ask the user about VPN first."""
    return settings.automation_enabled("vpn_warn") and not settings.vpn_status().get("active")


def _played(res, media_id):
    """Playback that didn't start opens the show page, so the click is never lost."""
    if isinstance(res, dict) and res.get("error"):
        util.log("notification play action failed: %s" % res["error"])
        return _open_route(f"franchise/{int(media_id)}")
    return res


def handle_action(action, meta):
    """Run a notification click or button action safely (respecting VPN rules)."""
    act = (action or "default").strip()
    meta = meta or {}
    route = _safe_route(meta.get("route") or (f"franchise/{meta['media_id']}" if meta.get("media_id") else "home"))
    mid = meta.get("media_id")
    ep = meta.get("ep")

    if act in ("default", "open", ""):
        return _open_route(route)

    if act == "play" and mid and ep:
        try:
            from . import library, player, streaming
            scan = library.scan_library()
            files, _ = streaming.entry_files(scan, int(mid))
            local = next((e for e in files or () if e.get("number") == int(ep)), None)
            if local:
                return _played(player.start_play(local["id"]), mid)
            if _vpn_blocks_online():
                # Never bypass the VPN warning: open the show page instead.
                return _open_route(f"franchise/{int(mid)}")
            return _played(streaming.start_stream(f"stream:{int(mid)}:{int(ep)}"), mid)
        except Exception as e:
            util.log("notification play action failed: %s" % e)
            return _open_route(route)

    if act in ("download", "retry_download") and mid and ep:
        try:
            if _vpn_blocks_online():
                return _open_route(f"franchise/{int(mid)}")
            from . import downloader
            res = downloader.download_enqueue(int(mid), [str(ep)])
            if isinstance(res, dict) and res.get("error"):
                util.log("notification download action failed: %s" % res["error"])
                return _open_route(f"franchise/{int(mid)}")
            return res
        except Exception as e:
            util.log("notification download action failed: %s" % e)
            return _open_route(route)

    return _open_route(route)


# --- platform senders -----------------------------------------------------

def _send_linux(title, body, channel, route, icon, actions, meta):
    exe = _linux_notify_bin()
    if not exe:
        return False
    cmd = [exe, "--app-name=Anime Hub", "-h", "string:desktop-entry:anime-hub"]
    if icon and os.path.isfile(icon):
        cmd += ["--icon", icon]
    use_actions = _linux_supports_actions()
    if use_actions:
        cmd.append("--action=default=Open")
        for aid, lbl in actions or ():
            cmd.append(f"--action={aid}={lbl}")
    cmd += ["--", title, body]
    payload = {**(meta or {}), "route": _safe_route(route)}

    def _run():
        try:
            if use_actions:
                res = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=LINUX_WAIT_TIMEOUT,
                    check=False,
                )
                chosen = (res.stdout or "").strip()
                if chosen:
                    handle_action(chosen, payload)
            else:
                subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
        except subprocess.TimeoutExpired:
            pass
        except OSError as e:
            util.log("linux notify failed: %s" % e)

    threading.Thread(target=_run, name="notify-linux", daemon=True).start()
    return True


def _build_windows_toast_xml(title, body, launch_url, icon, button_links):
    img = ""
    if icon and os.path.isfile(icon):
        uri = Path(icon).resolve().as_uri()
        img = f'<image placement="appLogoOverride" src="{xml_escape(uri)}"/>'
    acts = ""
    if button_links:
        inner = "".join(
            f'<action content="{xml_escape(lbl)}" activationType="protocol" arguments="{xml_escape(url)}"/>'
            for lbl, url in button_links
        )
        acts = f"<actions>{inner}</actions>"
    return (
        f'<toast activationType="protocol" launch="{xml_escape(launch_url)}">'
        f"<visual><binding template=\"ToastGeneric\">"
        f"{img}"
        f"<text>{xml_escape(title)}</text>"
        f"<text>{xml_escape(body)}</text>"
        f"</binding></visual>"
        f"{acts}"
        f"</toast>"
    )


WINDOWS_APP_ID = "AnimeHub"
# PowerShell reads the XML from an env var, so anime titles never touch its parsing.
WINDOWS_TOAST_SCRIPT = (
    "$ErrorActionPreference = 'Stop';"
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
    "$xml.LoadXml($env:ANIMEHUB_TOAST_XML);"
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml);"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:ANIMEHUB_TOAST_APP).Show($toast)"
)


def _register_windows_app():
    """Windows drops toasts from an app it doesn't know, without an error. This
    per-user key names Anime Hub and its icon; no Start menu shortcut needed."""
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Software\\Classes\\AppUserModelId\\" + WINDOWS_APP_ID,
                            0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "Anime Hub")
        winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, str(_DEFAULT_ICON))


def _links_open_the_app():
    """Do `animehub:` links reach the AnimeHub.exe this hub runs under? It
    registers them at its start and passes the command on; a hub without it, an
    older one, or a second copy that registered itself since: no."""
    command = os.environ.get("ANIME_HUB_LINKS")
    if not command or not background.launcher():
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software\\Classes\\animehub\\shell\\open\\command") as key:
            return winreg.QueryValueEx(key, "")[0] == command
    except OSError:
        return False


def _show_windows_toast(ps, xml_text):
    """Show one toast; "" when Windows took it, else what went wrong."""
    try:
        _register_windows_app()
        r = subprocess.run(
            [ps, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", WINDOWS_TOAST_SCRIPT],
            env={**os.environ, "ANIMEHUB_TOAST_XML": xml_text, "ANIMEHUB_TOAST_APP": WINDOWS_APP_ID},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
            timeout=30, check=False, **system.quiet(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    return "" if r.returncode == 0 else (r.stderr.strip() or "PowerShell exit code %s" % r.returncode)


def _send_windows(title, body, channel, route, icon, actions, meta):
    ps = shutil.which("powershell.exe") or shutil.which("powershell")
    if not ps:
        return False
    route = _safe_route(route)
    if _links_open_the_app():
        launch_url = f"animehub:open/{route}"  # no token: it only shows a page, also after a restart
        link = f"animehub:act/%s/{route}"
    else:
        link = f"http://127.0.0.1:{config.PORT}/notify-action/%s"
        launch_url = link % _register_action("default", route, meta)
    buttons = [(lbl, link % _register_action(aid, route, meta)) for aid, lbl in actions or ()]
    xml_text = _build_windows_toast_xml(title, body, launch_url, icon, buttons)

    def _run():
        err = _show_windows_toast(ps, xml_text)
        if err:
            util.log("windows notify failed: %s" % err)

    threading.Thread(target=_run, name="notify-win", daemon=True).start()
    return True


def _send_android(title, body, channel, route, icon, actions, meta):
    try:
        from java import jclass
        nid = (abs(hash((channel, route, title, body))) & 0x7FFFFFFF) or 1
        act_list = [{"id": aid, "label": lbl, "media_id": (meta or {}).get("media_id"),
                     "ep": (meta or {}).get("ep")} for aid, lbl in (actions or ())]
        return bool(jclass("io.github.elias8832.animehub.Notifier").post(
            str(channel or "airing"),
            int(nid),
            str(title),
            str(body),
            _safe_route(route),
            str(icon or ""),
            json.dumps(act_list),
        ))
    except Exception as e:
        util.log("android notify failed: %s" % e)
        return False


def send(title, body, channel="airing", route="home", icon="", actions=None, meta=None):
    """Dispatch a native notification for the current platform."""
    if system.ANDROID:
        return _send_android(title, body, channel, route, icon, actions, meta)
    if system.WINDOWS:
        return _send_windows(title, body, channel, route, icon, actions, meta)
    return _send_linux(title, body, channel, route, icon, actions, meta)


# --- background airing watcher loop ---------------------------------------

def loop():
    """Background daemon thread checking schedule.json once per minute."""
    from . import anilist
    _wake.wait(20)
    while True:
        _wake.clear()
        try:
            if settings.automation_enabled("notify_enabled") and settings.automation_enabled("notify_airing"):
                if anilist.account_name() is not None:
                    # Keep schedule.json fresh even when Calendar isn't visited.
                    schedule.schedule()
                check_airing()
                if system.ANDROID:
                    refresh_android_schedule()
        except Exception as e:
            util.log("notify loop error: %s" % e)
        _wake.wait(CHECK_EVERY)
