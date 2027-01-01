"""Backup and restore (Decision 134): everything that lives only on this
device in one .zip, and back again, also on a new PC.

The file holds
- manifest.json: when, which version, why it was made.
- data.json: the user's tables (KEEP) as plain rows, and which AniList entry
  and episode each file on disk was ("slots").
- overrides.json, subtitles/, fonts/: as they are in the data folder.

It never holds a login (anilist_token.json, mal_token.json), a paired phone
or PC, unsent list changes, or anything that can be fetched again. Rows, not
the database file: a backup is untrusted, and a crafted SQLite file is a
much bigger thing to trust than a list of values. An older backup is rebuilt
at its own database version and walked through the migrations since.

A restore replaces what is here. It saves the current state first (undo),
writes all tables in one transaction, and never touches logins, pairings,
folders or the lists on AniList and MyAnimeList.

Episode ids come from the path inside the library folder, so the same
folders give the same ids on any PC. With different folders the rows find
their files again by AniList entry and episode (relink), the key the phone
sync uses (Decision 91)."""

import json
import os
import re
import secrets
import sqlite3
import threading
import time
import zipfile
import zlib
from datetime import datetime
from pathlib import Path

from . import VERSION, background, database, fonts, library, mapping, metadata, settings, subtitles, system, util
from .config import config

FORMAT = 1
WEEK = 7 * 24 * 3600
KEEP_AUTO, KEEP_UPDATE, KEEP_UNDO = 4, 3, 3
UNDO_DAYS = 7
TOKEN_TTL = 3600

MAX_FILE = 1024 ** 3               # the .zip itself
MAX_DATA = 256 * 1024 * 1024       # data.json unpacked
MAX_SMALL = 8 * 1024 * 1024        # manifest.json, overrides.json
MAX_SUB = 2 * subtitles.MAX_SUB_BYTES  # stored as UTF-8, which can be longer than what was added
MAX_TOTAL = 2 * 1024 ** 3          # everything unpacked
MAX_ENTRIES = 50_000

# Every table is in one of these two: a test fails for a new one in neither.
KEEP = ("settings", "episodes", "shows_meta", "curation", "tombstones", "completion_events", "stream_links",
        "season_releases", "episode_numbers", "track_prefs", "playlists", "playlist_items", "continue_hidden",
        "rewatches", "custom_subtitles", "source_prefs", "notify_prefs", "notify_sent", "auto_downloads", "auto_download_eps",
        # Fetched, but they say which entry a folder's season is, and asking
        # AniList for hundreds again takes many minutes.
        "media", "franchises", "franchise_members")
SKIP = ("remote_devices", "sync_peer", "sync_gone",  # pairings, and marks that belong to one
        "outbox",                                     # unsent changes: never sent from a backup
        "catalog_cache", "season_thumbs", "stream_misses", "entry_art", "art_sources", "file_lengths",
        "file_checks", "file_marks")                  # about the very files on this disk
JSON_COLUMNS = (("shows_meta", "episodes_meta"), ("media", "data"), ("stream_links", "episodes"), ("stream_links", "meta"),
                ("curation", "prefs"), ("rewatches", "done"), ("track_prefs", "audio"), ("track_prefs", "sub"))
# Settings that are about this PC or this run, not about the user.
LOCAL = ("library_root", "library_extra_known", "phone_remote", "tour_done", "start_menu_exe", "download_running",
         "update_checked", "update_found", "update_git_build", "anicli_update_checked", "anicli_update_found",
         "whats_new_seen", "whats_new_ver", "whats_new_last",
         "backup_dir", "backup_at", "backup_error", "backup_files", "backup_undo", "backup_app", "page_look")
# The page's own Appearance picks (localStorage). Performance stays: it is about the graphics chip.
LOOK_KEYS = ("accent", "motion", "art", "bar", "fan", "glow", "grain", "font_text", "font_title", "font_num", "hubZoom")

_SUB_FILE = re.compile(r"subtitles/([0-9a-f]{16})(\.srt|\.ass|\.ssa|\.vtt)\Z")
_FONT_FILE = re.compile(r"fonts/([\w-][\w .-]{0,119}\.(?:ttf|otf|woff2?))\Z", re.I)
_WIN_NAME = re.compile(r"(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:[ .].*)?\Z", re.I)
_SLOT = re.compile(r"[1-9]\d{0,9}:[1-9]\d{0,5}\Z")
_EP_ID = re.compile(r"[0-9a-f]{16}\Z")

_lock = threading.Lock()        # one backup or restore at a time
_slots_lock = threading.Lock()
_tokens = {}                    # token -> {"path", "at", "temp", "undo", "name"}


class BackupError(ValueError):
    """A reason the user can read."""


DAMAGED = "This file is damaged or isn't an AnimeHub backup. Nothing changed."
NEWER = "This backup is from a newer AnimeHub. Update this one first. Nothing changed."


def folder():
    return config.DATA / "backups"


# --- which episode each file is ----------------------------------------------

def _slots_file():
    return config.DATA / "episode-slots.json"


def _read_slots():
    try:
        d = json.loads(_slots_file().read_text(encoding="utf-8"))
        slots, pending = d["slots"], d["pending"]
        if isinstance(slots, dict) and isinstance(pending, list):
            return slots, pending
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}, []


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        system.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _library_whole():
    """The last scan read every folder: only then does "not in it" mean gone."""
    st = library.scan_state
    return (st.get("state") == "ok" and st.get("root") != "changed"
            and "missing" not in (st.get("extra") or {}).values())


def _disk_slots(scan):
    """{episode id: "<AniList id>:<n>"} of the files (as peersync.slot_map)."""
    return {ep["id"]: f"{u['media_id']}:{n}" for s in scan for u in mapping.release_units(s)
            if mapping.unit_fits(u, u["total"]) for ep, n in u["eps"]}


def relink(scan=None):
    """Remember which entry and episode each file is (a backup made while the
    drive is unplugged still knows), and after a restore hand the facts of
    files that aren't here to the same episode's file that is. Runs after
    each metadata pass, when new folders have their match (`scan`: that
    pass's, merged). Returns how many episodes found their file."""
    if scan is None:
        scan = library.scan_library()
        library.merge_db(scan)
    with _slots_lock:
        now = _disk_slots(scan)
        if not _library_whole():
            return 0
        slots, pending = _read_slots()
        known = {**slots, **now}
        left, moved = _move_facts(scan, pending, known, now) if pending else ([], 0)
        if known != slots or left != pending:
            _write_json(_slots_file(), {"slots": known, "pending": left})
    if moved:
        from . import peersync
        peersync.changed()
    return moved


def _move_facts(scan, pending, slots, now):
    here = {ep["id"] for s in scan for ep in library.eps_of(s)}
    by_slot = {}
    for eid, slot in now.items():
        by_slot.setdefault(slot, []).append(eid)
    left, moved = [], 0
    with database.db() as c:
        for old in pending:
            if old in here:
                continue  # the same folders: its row already fits
            news = by_slot.get(slots.get(old))
            if not news:
                left.append(old)
                continue
            row = c.execute("SELECT watched, position, duration, last_played FROM episodes WHERE id=?", (old,)).fetchone()
            if not row:
                continue
            took = False
            for new in news:
                mine = c.execute("SELECT watched, position, last_played FROM episodes WHERE id=?", (new,)).fetchone()
                if mine and (mine[1] or mine[2]):
                    continue  # already played here
                c.execute("""INSERT INTO episodes(id, watched, position, duration, last_played) VALUES(?,?,?,?,?)
                             ON CONFLICT(id) DO UPDATE SET watched=excluded.watched, position=excluded.position,
                             duration=excluded.duration, last_played=excluded.last_played""",
                          (new, int(bool(row[0] or (mine and mine[0]))), *row[1:]))
                took = True
            if took:  # moved, not copied: History would list it twice
                c.execute("DELETE FROM episodes WHERE id=?", (old,))
                c.execute("DELETE FROM tombstones WHERE kind='episode' AND key=?", (old,))
                c.execute("UPDATE custom_subtitles SET slot=? WHERE slot=?", ("ep:" + news[0], "ep:" + old))
                moved += 1
        _move_hidden(c, scan)
    return left, moved


def _move_hidden(c, scan):
    """Shows taken off Continue watching, by folder: their folder here."""
    ids = {s["id"] for s in scan}
    by_entry = {(s.get("meta") or {}).get("anilist_id"): s["id"] for s in scan if (s.get("meta") or {}).get("anilist_id")}
    for sid, at, aid in c.execute("""SELECT h.show_id, h.at, m.anilist_id FROM continue_hidden h
                                     JOIN shows_meta m ON m.show_id = h.show_id""").fetchall():
        if sid not in ids and aid in by_entry:
            c.execute("INSERT OR IGNORE INTO continue_hidden(show_id, at) VALUES(?,?)", (by_entry[aid], at))
            c.execute("DELETE FROM continue_hidden WHERE show_id=?", (sid,))


# --- making one ---------------------------------------------------------------

def clean_look(look):
    """The page's Appearance picks, known keys and plain short values only."""
    if not isinstance(look, dict):
        return {}
    return {k: look[k] for k in LOOK_KEYS
            if isinstance(look.get(k), (str, int, float)) and len(str(look[k])) <= 200}


def set_look(look):
    settings.set_setting("page_look", json.dumps(clean_look(look)))


def _json_setting(key, kind):
    try:
        v = json.loads(settings.get_setting(key) or "")
    except ValueError:
        return kind()
    return v if isinstance(v, kind) else kind()


def _rows():
    """(database version, {table: {"columns", "rows"}}) from one consistent
    copy: SQLite's own backup, safe while the hub writes."""
    mem = sqlite3.connect(":memory:")
    try:
        src = sqlite3.connect(config.DB, timeout=10)
        try:
            src.backup(mem)
        finally:
            src.close()
        have = {r[0] for r in mem.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        out = {}
        for t in KEEP:
            if t not in have:
                continue
            cur = mem.execute(f"SELECT * FROM {t}")
            cols = [d[0] for d in cur.description]
            rows = [[v if not isinstance(v, bytes) else None for v in r] for r in cur]
            if t == "settings":
                look = next((r[1] for r in rows if r[0] == "page_look"), None)
                out["look"] = look
                rows = [r for r in rows if r[0] not in LOCAL]
            out[t] = {"columns": cols, "rows": rows}
        return mem.execute("PRAGMA user_version").fetchone()[0], out
    finally:
        mem.close()


def create(dest, why="manual"):
    """Write a backup to `dest` (a new file; whole or not at all)."""
    dest = Path(dest)
    if config.LIBRARY is not None and why != "update":  # an update's runs before the new version touches the database
        try:
            relink()
        except Exception as e:
            util.log("backup: file list not refreshed: %s" % e)
    version, tables = _rows()
    try:
        look = clean_look(json.loads(tables.pop("look", None) or "{}"))
    except ValueError:
        look = {}
    with _slots_lock:
        slots = _read_slots()[0]
    ids = {r[tables["episodes"]["columns"].index("id")] for r in tables["episodes"]["rows"]} if "episodes" in tables else set()
    manifest = {"format": FORMAT, "app": VERSION, "database": version, "why": why,
                "created": datetime.now().astimezone().isoformat(timespec="seconds"), "look": look,
                "upscale_banners": bool(config.UPSCALE_BANNERS), "keep_running": bool(config.KEEP_RUNNING),
                "start_at_login": bool(config.START_AT_LOGIN)}
    data = {"tables": tables, "slots": {i: s for i, s in slots.items() if i in ids}}
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{secrets.token_hex(6)}.part")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest.json", json.dumps(manifest, indent=1))
            z.writestr("data.json", json.dumps(data, separators=(",", ":")))
            z.writestr("overrides.json", json.dumps(metadata.load_overrides()))
            for f in _own_files("subtitles", _SUB_FILE):
                z.write(f, "subtitles/" + f.name)
            for f in _own_files("fonts", _FONT_FILE):
                z.write(f, "fonts/" + f.name)
        system.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def _own_files(name, pattern):
    d = config.DATA / name
    if not d.is_dir():
        return []
    return sorted(f for f in d.iterdir() if pattern.match(f"{name}/{f.name}") and f.is_file() and not f.is_symlink())


def _new_name(d, kind=""):
    stem = "AnimeHub-backup-" + (kind + "-" if kind else "") + time.strftime("%Y-%m-%d-%H%M")
    path, n = d / f"{stem}.zip", 2
    while path.exists():
        path, n = d / f"{stem}-{n}.zip", n + 1
    return path


def _keep_newest(kind, path, limit):
    """Drop this PC's older backups of one kind. Only files this list names:
    another PC may save into the same folder."""
    files = _json_setting("backup_files", dict)
    mine = [f for f in files.get(kind, []) if isinstance(f, str) and f != str(path)] + [str(path)]
    for old in mine[:-limit]:
        try:
            Path(old).unlink(missing_ok=True)
        except OSError as e:
            util.log("backup: couldn't remove %s: %s" % (old, e))
    files[kind] = mine[-limit:]
    settings.set_setting("backup_files", json.dumps(files))


def _reason(e):
    if isinstance(e, BackupError):
        return str(e)
    if isinstance(e, PermissionError):
        return "AnimeHub can't write there."
    if isinstance(e, OSError) and e.errno == 28:
        return "The disk is full."
    return "The backup didn't work. The log says why."


# --- automatic ones -----------------------------------------------------------

def auto_dir():
    d = settings.get_setting("backup_dir")
    return Path(d) if d else None


def set_auto(path):
    """Settings → weekly backups: a folder (makes one right away), or None = off."""
    if path is None:
        settings.set_setting("backup_dir", "")
        settings.set_setting("backup_error", "")
        return
    d = settings._user_dir(path)
    if not os.access(d, os.W_OK):
        raise ValueError("AnimeHub can't write to that folder.")
    settings.set_setting("backup_dir", str(d))
    auto(force=True)


def auto(force=False, now=None):
    """The weekly backup, when it's due. True when one was made."""
    d = auto_dir()
    if d is None:
        return False
    now = time.time() if now is None else now
    try:
        last = float(settings.get_setting("backup_at") or 0)
    except ValueError:
        last = 0
    if not force and 0 <= now - last < WEEK:
        return False
    try:
        if not d.is_dir():  # an unplugged drive: never a new folder in its place
            raise BackupError("The backup folder isn't there right now.")
        with _lock:
            path = create(_new_name(d, "weekly"), "weekly")
            _keep_newest("weekly", path, KEEP_AUTO)
    except Exception as e:
        util.log("weekly backup failed: %r" % e)
        settings.set_setting("backup_error", _reason(e))
        return False
    settings.set_setting("backup_at", str(int(now)))
    settings.set_setting("backup_error", "")
    return True


def loop():
    time.sleep(120)
    while True:
        try:
            tidy()
            auto()
        except Exception as e:
            util.log("weekly backup: %r" % e)
        time.sleep(3600)


def _app():
    """This copy's version, down to the build or commit."""
    from . import update
    return f"{VERSION}+{update.BUILD['number'] if update.BUILD else update.head() or ''}"


def _peek(key):
    """A setting read before the migrations ran: the table may not exist."""
    conn = sqlite3.connect(config.DB, timeout=10)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def before_update():
    """At start, before the database is touched: the first start of a new
    version, however it was installed, saves a backup made of what the old
    one left. Returns what updated() stores once the database is ready."""
    if system.ANDROID:  # no way to get the file out of the app yet
        return None
    app = _app()
    if not config.DB.is_file() or _peek("backup_app") == app:
        return {"app": app}
    try:
        d = Path(_peek("backup_dir") or "")
        d = d if str(d) != "." and d.is_dir() and os.access(d, os.W_OK) else folder()
        version, tables = _rows()
        if not any(tables.get(t, {}).get("rows") for t in ("episodes", "shows_meta", "curation", "playlists")):
            return {"app": app}
        return {"app": app, "path": create(_new_name(d, "update"), "update")}
    except Exception as e:
        util.log("backup before the update failed: %r" % e)
        return {"app": app, "error": "Before the update: " + _reason(e)}


def updated(got):
    if not got:
        return
    if got.get("path"):
        _keep_newest("update", got["path"], KEEP_UPDATE)
    if got.get("error"):
        settings.set_setting("backup_error", got["error"])
    settings.set_setting("backup_app", got["app"])


# --- looking at one -----------------------------------------------------------

def _no_constant(name):
    raise ValueError(name)


def _load(z, info, limit):
    """One entry's bytes; what it unpacks to counts, not what it claims."""
    if info.flag_bits & 1 or info.file_size > limit:
        raise BackupError(DAMAGED)
    with z.open(info) as f:
        body = f.read(limit + 1)
    if len(body) > limit:
        raise BackupError(DAMAGED)
    return body


def _load_json(z, info, limit):
    d = json.loads(_load(z, info, limit).decode("utf-8"), parse_constant=_no_constant)
    if not isinstance(d, dict):
        raise BackupError(DAMAGED)
    return d


class _Backup:
    """A checked backup: its rows sit in a scratch database of this version."""

    def __init__(self, path):
        self.mem = None
        try:
            if Path(path).stat().st_size > MAX_FILE:
                raise BackupError("This file is too big for a backup.")
            self.zip = zipfile.ZipFile(path)
        except (OSError, zipfile.BadZipFile, ValueError, NotImplementedError) as e:
            raise e if isinstance(e, BackupError) else BackupError(DAMAGED)
        try:
            self._read()
        except BackupError:
            self.close()
            raise
        except (OSError, zipfile.BadZipFile, zlib.error, EOFError, ValueError, KeyError, TypeError, AttributeError, IndexError,
                RuntimeError, NotImplementedError, OverflowError, RecursionError, MemoryError, sqlite3.Error) as e:
            self.close()
            util.log("backup refused: %r" % e)
            raise BackupError(DAMAGED)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.zip.close()
        if self.mem:
            self.mem.close()

    def _read(self):
        infos = self.zip.infolist()
        if len(infos) > MAX_ENTRIES or sum(i.file_size for i in infos) > MAX_TOTAL:
            raise BackupError(DAMAGED)
        names = {i.filename: i for i in infos}
        if len(names) != len(infos):
            raise BackupError(DAMAGED)
        m = self.manifest = _load_json(self.zip, names["manifest.json"], MAX_SMALL)
        fmt, version = m["format"], m["database"]
        if type(fmt) is not int or type(version) is not int or fmt < 1 or version < 1:
            raise BackupError(DAMAGED)
        if fmt > FORMAT or version > len(database.MIGRATIONS):
            raise BackupError(NEWER)
        self.created = datetime.fromisoformat(m["created"]).isoformat(timespec="seconds")
        # Only names of these two shapes are ever read, so none can climb out.
        self.subs = {i.filename.split("/")[1]: i for i in infos if _SUB_FILE.match(i.filename)}
        self.fonts = {i.filename.split("/")[1]: i for i in infos
                      if _FONT_FILE.match(i.filename) and not _WIN_NAME.match(i.filename.split("/")[1])}
        data = _load_json(self.zip, names["data.json"], MAX_DATA)
        self.slots = {k: v for k, v in data["slots"].items()
                      if _EP_ID.match(k) and isinstance(v, str) and _SLOT.match(v)}
        ov = _load_json(self.zip, names["overrides.json"], MAX_SMALL) if "overrides.json" in names else {}
        self.overrides = {k: v for k, v in ov.items() if isinstance(v, dict)}
        self._build(version, data["tables"])

    def _build(self, version, tables):
        """The rows in a database made here at the backup's own version, then
        moved up to this one like any old database."""
        c = self.mem = sqlite3.connect(":memory:", isolation_level=None)
        for step in database.MIGRATIONS[:version]:
            step(c)
        for t in KEEP:
            cols = [r[1] for r in c.execute(f"PRAGMA table_info({t})")]
            if not cols:
                continue
            c.execute(f"DELETE FROM {t}")
            got = tables.get(t)
            if got is None:
                continue
            at = [(i, name) for i, name in enumerate(got["columns"]) if name in cols]
            width = len(got["columns"])
            if len({name for _, name in at}) != len(at):
                raise BackupError(DAMAGED)
            rows = []
            for r in got["rows"]:
                if len(r) != width or any(not (v is None or type(v) in (int, float, str)) for v in r):
                    raise BackupError(DAMAGED)
                rows.append([r[i] for i, _ in at])
            if at:
                c.executemany(f"INSERT INTO {t}({','.join(n for _, n in at)}) VALUES({','.join('?' * len(at))})", rows)
        for step in database.MIGRATIONS[version:]:
            step(c)
        self._clean(c)

    def _clean(self, c):
        """Rows that name a file or reach a command line, checked as when
        they were first saved."""
        c.execute(f"DELETE FROM settings WHERE key IN ({','.join('?' * len(LOCAL))})", LOCAL)
        for sid, slot, ext, file in c.execute("SELECT id, slot, ext, file FROM custom_subtitles").fetchall():
            if file != f"{sid}{ext}" or file not in self.subs or not subtitles.valid_slot(slot):
                c.execute("DELETE FROM custom_subtitles WHERE id=?", (sid,))
        c.execute("DELETE FROM stream_links WHERE ltrim(query) LIKE '-%'")
        for t, col in JSON_COLUMNS:  # read back without a second look
            for (raw,) in c.execute(f"SELECT {col} FROM {t} WHERE {col} IS NOT NULL"):
                json.loads(raw)
        # Saved stills go by file name and aren't in here; the page has the entry's own.
        c.execute("UPDATE shows_meta SET episode_thumbs = NULL")

    def info(self):
        """What the page shows before anything happens."""
        n = lambda q: self.mem.execute(q).fetchone()[0]
        return {"created": self.created, "app": str(self.manifest.get("app") or "")[:20],
                "watched": n("SELECT COUNT(*) FROM episodes WHERE watched=1"),
                "stopped": n("SELECT COUNT(*) FROM episodes WHERE watched=0 AND position>0"),
                "playlists": n("SELECT COUNT(*) FROM playlists"),
                "subtitles": n("SELECT COUNT(*) FROM custom_subtitles"),
                "fonts": sum(1 for f in self.fonts if not Path(f).stem.endswith(fonts.BOLD))}


def _stash(path, temp, undo=False, name=None):
    now = time.time()
    for tok, t in list(_tokens.items()):
        if now - t["at"] > TOKEN_TTL or (temp and t["temp"] and bool(t["name"]) == bool(name)):
            _tokens.pop(tok, None)
            if t["temp"]:
                t["path"].unlink(missing_ok=True)
    tok = secrets.token_hex(16)
    _tokens[tok] = {"path": Path(path), "at": now, "temp": temp, "undo": undo, "name": name}
    return tok


def _of(token):
    t = _tokens.get(token) if isinstance(token, str) else None
    if not t or time.time() - t["at"] > TOKEN_TTL or not t["path"].is_file():
        raise BackupError("That took too long. Choose the file again.")
    return t


def download(look=None):
    """The Back up button: make one, hand the page a link to fetch it by."""
    if look is not None:
        set_look(look)
    with _lock:
        try:
            path = create(folder() / f".download-{secrets.token_hex(8)}.zip")
        except Exception as e:
            util.log("backup failed: %r" % e)
            raise BackupError(_reason(e))
        name = _new_name(folder()).name
        return {"ok": True, "token": _stash(path, True, name=name), "name": name, "size": path.stat().st_size}


def download_file(token):
    t = _of(token)
    if not t["name"]:
        raise BackupError("That took too long. Choose the file again.")
    return t["path"], t["name"]


def receive(stream, length):
    """The file the page sends, into the data folder, then a look at it."""
    if not 0 < length <= MAX_FILE:
        raise BackupError("This file is too big for a backup." if length > 0 else DAMAGED)
    folder().mkdir(parents=True, exist_ok=True)
    path = folder() / f".upload-{secrets.token_hex(8)}.zip"
    ok = False
    try:
        with open(path, "wb") as out:
            left = length
            while left:
                chunk = stream.read(min(left, 1 << 20))
                if not chunk:
                    raise BackupError("The file didn't arrive whole. Try again.")
                out.write(chunk)
                left -= len(chunk)
        with _Backup(path) as b:
            info = b.info()
        ok = True
    except OSError as e:
        raise BackupError(_reason(e))
    finally:
        if not ok:
            path.unlink(missing_ok=True)
    return {"ok": True, "token": _stash(path, True), "info": info}


def _undo_path():
    u = _json_setting("backup_undo", dict)
    try:
        path, at = Path(u["path"]), float(u["at"])
    except (KeyError, TypeError, ValueError):
        return None, None
    return (path, at) if path.is_file() and time.time() - at < UNDO_DAYS * 86400 else (None, None)


def undo_check():
    path, _ = _undo_path()
    if not path:
        raise BackupError("There is nothing to undo any more.")
    with _Backup(path) as b:
        return {"ok": True, "token": _stash(path, False, undo=True), "info": b.info(), "undo": True}


def tidy():
    """Files a page asked for or sent and never finished with."""
    live = {t["path"] for t in _tokens.values() if time.time() - t["at"] <= TOKEN_TTL}
    if folder().is_dir():
        for f in folder().iterdir():
            if f.name.startswith((".download-", ".upload-", ".AnimeHub-")) and f not in live and time.time() - f.stat().st_mtime > TOKEN_TTL:
                f.unlink(missing_ok=True)


# --- bringing it back ---------------------------------------------------------

def restore(token, look=None, busy=None):
    """Replace what is here with the backup. `busy`: why it can't be now."""
    if busy:
        raise BackupError(busy)
    t = _of(token)
    if t["name"]:
        raise BackupError(DAMAGED)
    if not _lock.acquire(blocking=False):
        raise BackupError("A backup is being made. Try again in a moment.")
    try:
        with _Backup(t["path"]) as b:
            if look is not None:
                set_look(look)
            try:
                before = create(_new_name(folder(), "before-restore"), "restore")
            except Exception as e:
                util.log("restore stopped, the current state couldn't be saved: %r" % e)
                raise BackupError("Couldn't save what's here first, so nothing changed. " + _reason(e))
            problems = _apply(b)
            _keep_newest("restore", before, KEEP_UNDO)
            settings.set_setting("backup_undo", "" if t["undo"] else json.dumps({"path": str(before), "at": time.time()}))
            info, new_look = b.info(), clean_look(b.manifest.get("look"))
            problems += _apply_config(b.manifest)
    finally:
        _lock.release()
    _tokens.pop(token, None)
    if t["temp"]:
        t["path"].unlink(missing_ok=True)
    _refresh()
    return {"ok": True, "info": info, "look": new_look, "undo": t["undo"], "problems": problems}


def _apply(b):
    """Files first (new ones hurt nobody), then every table at once, then the
    files the backup doesn't have. Any failure before the commit leaves the
    app as it was."""
    fresh = []
    slots = _slots_file().read_bytes() if _slots_file().is_file() else None
    try:
        for name, infos, limit in (("subtitles", b.subs, MAX_SUB), ("fonts", b.fonts, fonts.MAX_BYTES)):
            d = config.DATA / name
            if infos:
                d.mkdir(parents=True, exist_ok=True)
            for fname, info in infos.items():
                body = _load(b.zip, info, limit)
                if name == "fonts" and body[:4] not in fonts.KINDS:
                    raise BackupError(DAMAGED)
                dest = d / fname
                if dest.is_file() and dest.read_bytes() == body:
                    continue
                old = dest.read_bytes() if dest.is_file() else None
                fresh.append((dest, old))
                fonts._write(dest, body)
        with _slots_lock:
            _write_json(_slots_file(), {"slots": {**_read_slots()[0], **b.slots}, "pending": sorted(b.slots)})
        with database.write_db() as c:
            was = _synced(c) if c.execute("SELECT 1 FROM remote_devices LIMIT 1").fetchone() else None
            for t in KEEP:
                cur = b.mem.execute(f"SELECT * FROM {t}")
                cols = [d[0] for d in cur.description]
                if t == "settings":
                    c.execute(f"DELETE FROM settings WHERE key NOT IN ({','.join('?' * len(LOCAL))})", LOCAL)
                else:
                    c.execute(f"DELETE FROM {t}")
                c.executemany(f"INSERT INTO {t}({','.join(cols)}) VALUES({','.join('?' * len(cols))})", cur)
            if was is not None:
                _tell_phones(c, was)
    except BaseException as e:
        for dest, old in reversed(fresh):
            try:
                dest.unlink(missing_ok=True) if old is None else fonts._write(dest, old)
            except OSError:
                pass
        if slots is None:
            _slots_file().unlink(missing_ok=True)
        else:
            _slots_file().write_bytes(slots)
        if isinstance(e, BackupError) or not isinstance(e, Exception):
            raise
        util.log("restore failed: %r" % e)
        raise BackupError("The restore didn't work, so nothing changed. " + (_reason(e) if isinstance(e, OSError) else "The log says why."))
    problems = []
    try:  # the tables are in: from here on it is restored, and undo must work
        with metadata._overrides_lock:
            metadata._save_overrides(b.overrides)
    except OSError as e:
        util.log("restore: overrides.json: %s" % e)
        problems.append("Your own matches")
    for name, pattern, keep in (("subtitles", _SUB_FILE, b.subs), ("fonts", _FONT_FILE, b.fonts)):
        for f in _own_files(name, pattern):
            if f.name not in keep:
                try:
                    f.unlink(missing_ok=True)
                except OSError as e:
                    util.log("restore: couldn't remove %s: %s" % (f, e))
    return problems


def _synced(c):
    """What a paired phone app holds a copy of (Decision 91)."""
    lists = {}
    for r in c.execute("SELECT uid, id, name, color, note, icon, pinned, head, view, dim, pos FROM playlists").fetchall():
        lists[r[0]] = (r[2:], c.execute("SELECT ref FROM playlist_items WHERE playlist_id=? ORDER BY pos", (r[1],)).fetchall())
    return {"lists": lists,
            "curation": {r[0]: r[1:] for r in c.execute(
                "SELECT ref, status, score, favourite, rewatches, started_at, finished_at, prefs FROM curation")},
            "rewatches": {r[0]: r[1:] for r in c.execute("SELECT ref, started_at, done FROM rewatches")},
            "hidden": {r[0] for r in c.execute("SELECT show_id FROM continue_hidden")},
            "streams": [r[0] for r in c.execute("SELECT id FROM episodes WHERE id LIKE 'stream:%'")]}


def _tell_phones(c, was):
    """A paired phone still has the newer state, and the newer one wins a
    sync: what the restore changed counts as changed now, or the next sync
    would quietly undo half of it."""
    now, new = util.utc_stamp(), _synced(c)
    for uid, val in new["lists"].items():
        if was["lists"].get(uid) != val:
            c.execute("UPDATE playlists SET changed=? WHERE uid=?", (now, uid))
        c.execute("DELETE FROM sync_gone WHERE kind='playlist' AND key=?", (uid,))
    gone = [("playlist", uid) for uid in was["lists"] if uid and uid not in new["lists"]]
    gone += [("continue", sid) for sid in was["hidden"] - new["hidden"]]
    c.executemany("INSERT OR REPLACE INTO sync_gone(kind, key, ts) VALUES(?,?,?)", [(*g, now) for g in gone])
    for sid in new["hidden"] - was["hidden"]:
        c.execute("UPDATE continue_hidden SET at=? WHERE show_id=?", (now, sid))
        c.execute("DELETE FROM sync_gone WHERE kind='continue' AND key=?", (sid,))
    for t in ("curation", "rewatches"):
        c.executemany(f"UPDATE {t} SET updated_at=? WHERE ref=?",
                      [(now, ref) for ref, val in new[t].items() if was[t].get(ref) != val])
    c.executemany("INSERT OR IGNORE INTO rewatches(ref, started_at, done, updated_at) VALUES(?, NULL, '[]', ?)",
                  [(ref, now) for ref in was["rewatches"] if ref not in new["rewatches"]])
    # An online episode with no row reads as "not on this device", not as unwatched.
    c.executemany("INSERT OR IGNORE INTO episodes(id) VALUES(?)", [(i,) for i in was["streams"]])


def _apply_config(m):
    """The switches that live in the config file. Never a folder, a port or
    a host name from a backup."""
    problems = []
    if isinstance(m.get("upscale_banners"), bool) and m["upscale_banners"] != config.UPSCALE_BANNERS:
        try:
            settings.set_upscale(m["upscale_banners"])
        except (OSError, ValueError) as e:
            util.log("restore: %s" % e)
            problems.append("Sharper banners")
    if background.launcher():
        for key in ("keep_running", "start_at_login"):
            if isinstance(m.get(key), bool) and m[key] != getattr(config, key.upper()):
                try:
                    settings.set_background(key, m[key])
                except (OSError, ValueError) as e:
                    util.log("restore: %s" % e)
                    problems.append("Start at login" if key == "start_at_login" else "Keep running")
    return problems


def _refresh():
    """What the hub keeps in memory about the rows just replaced."""
    from . import autodl, discord, peersync, progress
    library._scan_memo["sig"] = None
    with progress._completion_lock:
        progress._completion_pending.clear()
        progress._completion_next.clear()
        progress._completion_loaded = False
    with subtitles._lock:
        subtitles._undo.clear()
    autodl.forget()
    discord.refresh()
    peersync.changed()
    peersync.soon()


def payload():
    """Settings → System → Backup."""
    d = auto_dir()
    try:
        at = float(settings.get_setting("backup_at") or 0)
    except ValueError:
        at = 0
    path, undo_at = _undo_path()
    return {"ok": not system.ANDROID, "dir": str(d) if d else None, "at": at or None,
            "error": settings.get_setting("backup_error") or None, "undo": undo_at if path else None}
