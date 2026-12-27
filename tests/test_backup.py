"""Backup and restore (Decision 134): what is in the file and what never is,
a restore on another PC, undo, and files that lie."""
import json
import os
import shutil
import sqlite3
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  (throwaway dirs, before animehub)
from animehub import autodl, backup, database, library, metadata, playlists, remote, server, settings, subtitles, system
from animehub.config import CONFIG, apply_config, config

FONT = (support.ROOT / "web" / "fonts" / "jetbrains-mono-latin.woff2").read_bytes()
SHOW = 21827  # Violet Evergarden


class Case(unittest.TestCase):
    def setUp(self):
        self.base = support.TMP / "backup" / self.id().rsplit(".", 1)[1]
        shutil.rmtree(self.base, ignore_errors=True)
        backup._tokens.clear()
        self.addCleanup(apply_config, CONFIG)
        self.pc("old")

    def pc(self, name, layout="Violet Evergarden/Violet Evergarden - E{:02d}.mkv", eps=3):
        """This hub becomes another PC: its own data folder and library."""
        lib = self.base / name / "anime"
        for n in range(1, eps + 1):
            f = lib / layout.format(n)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.touch()
        apply_config(dict(CONFIG, library_root=lib, data_dir=self.base / name / "data"))
        config.POSTERS.mkdir(parents=True, exist_ok=True)
        database.init_db()
        library._scan_memo["sig"] = None
        library.scan_library()

    def match(self):
        """The folder's AniList match and its franchise, as the metadata pass stores them."""
        entry = {"id": SHOW, "type": "ANIME", "format": "TV", "episodes": 13, "status": "FINISHED",
                 "title": {"english": "Violet Evergarden", "romaji": "Violet Evergarden"}, "relations": {"edges": []},
                 "startDate": {"year": 2018, "month": 1, "day": 11}, "coverImage": {}, "synonyms": []}
        with database.db() as c:
            for s in library.scan_library():
                c.execute("INSERT OR REPLACE INTO shows_meta(show_id, anilist_id, title) VALUES(?,?,?)", (s["id"], SHOW, s["title"]))
            c.execute("INSERT OR REPLACE INTO media(id, data, ts) VALUES(?,?,?)", (SHOW, json.dumps(entry), time.time()))
            c.execute("INSERT OR REPLACE INTO franchises(id, ts) VALUES(?,?)", (SHOW, time.time()))
            c.execute("INSERT OR REPLACE INTO franchise_members(media_id, franchise_id, pos) VALUES(?,?,0)", (SHOW, SHOW))

    def eps(self):
        scan = library.scan_library()
        library.merge_db(scan)
        return {e["number"]: e for s in scan for e in library.eps_of(s)}

    def fill(self):
        """Something of everything only this PC knows."""
        self.match()
        eps = self.eps()
        with database.db() as c:
            c.execute("INSERT INTO episodes(id, watched, position, duration, last_played) VALUES(?,1,0,1400,'2026-12-01 20:00:00')", (eps[1]["id"],))
            c.execute("INSERT INTO episodes(id, watched, position, duration, last_played) VALUES(?,0,612,1400,'2026-12-02 20:00:00')", (eps[2]["id"],))
            c.execute("INSERT INTO episodes(id, watched, last_played) VALUES('stream:5:1', 1, '2026-12-03 20:00:00')")
            c.execute("INSERT INTO curation(ref, status, score, updated_at) VALUES('aid:5', 'CURRENT', 80, '2026-12-03 20:00:00')")
            c.execute("INSERT INTO remote_devices(name, token_hash) VALUES('Phone', 'SECRET-phone-hash')")
            c.execute("INSERT INTO sync_peer(id, address, token) VALUES(1, 'pc', 'SECRET-peer-token')")
            c.execute("INSERT INTO outbox(media_id, payload) VALUES(5, '{\"note\": \"SECRET-unsent\"}')")
        pid = playlists.apply({"op": "create", "name": "Rainy days"})
        self.assertNotIn("error", pid)
        settings.set_setting("mpv_sub_size", "42")
        settings.set_setting("phone_remote", "1")
        subtitles.add_subtitle(f"aid:{SHOW}:1", "E01.de.srt", b"1\n00:00:01,000 --> 00:00:02,000\nHallo\n")
        (config.DATA / "fonts").mkdir(exist_ok=True)
        (config.DATA / "fonts" / "My_Mono.woff2").write_bytes(FONT)
        metadata._save_overrides({"Violet Evergarden": {"anilistId": SHOW}})
        for f in (config.ANILIST_TOKEN_FILE, config.MAL_TOKEN_FILE):
            f.write_text('{"access_token": "SECRET-login"}')
        backup.set_look({"accent": "#9ccbe8", "fontCss": {"css": "SECRET-css"}, "hubZoom": 110})

    def state(self):
        """Every kept table's rows, for before/after."""
        with database.db() as c:
            out = {t: sorted(map(repr, c.execute(f"SELECT * FROM {t}"))) for t in backup.KEEP}
        out["settings"] = [r for r in out["settings"] if not any(repr(k) in r for k in backup.LOCAL)]
        out["files"] = sorted((str(p.relative_to(config.DATA)), p.read_bytes()) for d in ("subtitles", "fonts")
                              for p in (config.DATA / d).glob("*") if p.is_file())
        out["overrides"] = metadata.load_overrides()
        return out

    def make(self):
        return backup.create(self.base / "b.zip")

    def bring(self, path):
        path = Path(path)
        with open(path, "rb") as f:
            got = backup.receive(f, path.stat().st_size)
        return got, backup.restore(got["token"])


class RoundTrip(Case):
    def test_every_table_is_kept_or_left_out_on_purpose(self):
        """A new table must be put in backup.KEEP (the user's own) or
        backup.SKIP (fetched again, or a login); in neither it would be lost."""
        with database.db() as c:
            have = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        self.assertEqual(have, set(backup.KEEP) | set(backup.SKIP))

    def test_no_login_or_pairing_is_in_the_file(self):
        self.fill()
        with zipfile.ZipFile(self.make()) as z:
            self.assertIsNone(z.testzip())
            everything = b"".join(n.encode() + z.read(n) for n in z.namelist())
            names = set(z.namelist())
            tables = json.loads(z.read("data.json"))["tables"]
        self.assertNotIn(b"SECRET", everything)
        self.assertNotIn(str(self.base).encode(), everything)  # nor where things are on this PC
        self.assertFalse(set(tables) & set(backup.SKIP))
        self.assertEqual({n.split("/")[0] for n in names}, {"manifest.json", "data.json", "overrides.json", "subtitles", "fonts"})

    def test_a_new_pc_with_the_same_folders_gets_everything(self):
        self.fill()
        self.eps()  # a scan stamps played episodes with their show
        want, path = self.state(), self.make()
        self.pc("new")
        settings.set_setting("tour_done", "0")
        got, done = self.bring(path)
        self.assertEqual(got["info"]["watched"], 2)
        self.assertEqual((got["info"]["stopped"], got["info"]["playlists"], got["info"]["subtitles"], got["info"]["fonts"]), (1, 1, 1, 1))
        have = self.state()
        for d in (want, have):
            d.pop("tombstones")
        self.assertEqual(have, want)
        self.assertEqual(done["look"], {"accent": "#9ccbe8", "hubZoom": 110})
        eps = self.eps()
        self.assertTrue(eps[1]["watched"])
        self.assertEqual(eps[2]["position"], 612)
        self.assertEqual(settings.get_setting("tour_done"), "0")       # the tour goes on
        self.assertNotEqual(settings.get_setting("phone_remote"), "1")  # nothing opens to the Wi-Fi unasked
        self.assertFalse(config.ANILIST_TOKEN_FILE.exists())

    def test_automatic_downloads_come_back_as_they_were(self):
        """Also the episodes cancelled there: a restore must not fetch them again."""
        with database.db() as c:
            c.execute("INSERT INTO auto_downloads VALUES(9, 3, 'Show', '2026-12-27')")
            c.execute("INSERT INTO auto_download_eps VALUES(9, 4, 'skipped', 1, 0, 0)")
        path = self.make()
        autodl.switch(9, False)
        autodl._state[9] = {"state": "busy", "ep": 5, "msg": ""}
        self.addCleanup(autodl._state.clear)
        self.bring(path)
        self.assertEqual(autodl.payload(), {"9": {"title": "Show", "state": "idle", "ep": None, "msg": ""}})
        self.assertEqual(autodl._eps(9)[4]["state"], "skipped")

    def test_a_restore_keeps_this_pcs_logins_pairings_and_unsent_changes(self):
        self.fill()
        path = self.make()
        self.bring(path)
        self.assertIn("SECRET-login", config.ANILIST_TOKEN_FILE.read_text())
        with database.db() as c:
            for t in ("remote_devices", "sync_peer", "outbox"):
                self.assertEqual(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0], 1, t)
        self.assertEqual(settings.get_setting("phone_remote"), "1")

    def test_it_replaces_and_undo_puts_it_back(self):
        self.fill()
        path = self.make()
        settings.set_setting("mpv_sub_size", "60")
        with database.db() as c:
            c.execute("INSERT INTO episodes(id, watched) VALUES('stream:9:1', 1)")
            c.execute("DELETE FROM remote_devices")
        subtitles.add_subtitle("aid:9:1", "E01.en.srt", b"1\n00:00:01,000 --> 00:00:02,000\nLater\n")
        (config.DATA / "fonts" / "Later.woff2").write_bytes(FONT + b"\0")
        later = self.state()
        _, done = self.bring(path)
        self.assertFalse(done["undo"])
        self.assertEqual(settings.get_setting("mpv_sub_size"), "42")
        self.assertFalse((config.DATA / "fonts" / "Later.woff2").exists())
        self.assertEqual(len(list((config.DATA / "subtitles").iterdir())), 1)
        self.assertIsNotNone(backup.payload()["undo"])
        r = backup.restore(backup.undo_check()["token"])
        self.assertTrue(r["undo"])
        self.assertEqual(self.state(), later)
        self.assertIsNone(backup.payload()["undo"])
        with self.assertRaises(backup.BackupError):
            backup.undo_check()

    def test_a_backup_while_the_hub_writes_is_one_moment(self):
        self.fill()
        stop = threading.Event()

        def write():
            n = 0
            while not stop.is_set():
                n += 1
                with database.db() as c:  # always both or neither
                    c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('a', ?)", (n,))
                    c.execute("INSERT OR REPLACE INTO episodes(id, position) VALUES('stream:7:1', ?)", (n,))
        t = threading.Thread(target=write)
        t.start()
        try:
            for i in range(8):
                with zipfile.ZipFile(backup.create(self.base / f"{i}.zip")) as z:
                    tables = json.loads(z.read("data.json"))["tables"]
                a = dict(map(tuple, tables["settings"]["rows"])).get("a")
                pos = next((r[2] for r in tables["episodes"]["rows"] if r[0] == "stream:7:1"), None)
                self.assertEqual(a and int(a), pos and int(pos))
        finally:
            stop.set()
            t.join()


class OtherFolders(Case):
    LAYOUT = "Shows/VE/{:02d}.mkv"

    def test_episodes_find_their_files_once_the_new_folder_is_matched(self):
        self.fill()
        with database.db() as c:
            c.execute("INSERT INTO continue_hidden(show_id, at) VALUES(?, '2026-12-05 00:00:00')", (library.scan_library()[0]["id"],))
        path = self.make()
        self.pc("new", self.LAYOUT, eps=2)
        self.bring(path)
        self.assertFalse(self.eps()[1]["watched"])  # not matched to AniList yet
        self.assertEqual(backup.relink(), 0)
        self.match()
        self.assertEqual(backup.relink(), 2)
        eps = self.eps()
        self.assertTrue(eps[1]["watched"])
        self.assertEqual((eps[2]["position"], eps[2]["last_played"]), (612, "2026-12-02 20:00:00"))
        with database.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM episodes WHERE last_played='2026-12-01 20:00:00'").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT show_id FROM continue_hidden").fetchall(), [(library.scan_library()[0]["id"],)])
        self.assertEqual(backup.relink(), 0)

    def test_what_was_already_played_here_stays(self):
        self.fill()
        path = self.make()
        self.pc("new", self.LAYOUT)
        self.bring(path)
        self.match()
        with database.db() as c:
            c.execute("INSERT INTO episodes(id, position, last_played) VALUES(?, 99, '2026-12-20 20:00:00')", (self.eps()[2]["id"],))
        backup.relink()
        self.assertEqual(self.eps()[2]["position"], 99)

    def test_a_backup_made_with_the_drive_unplugged_still_knows_the_episodes(self):
        self.fill()
        backup.relink()
        shutil.move(config.LIBRARY, self.base / "unplugged")
        path = self.make()
        self.pc("new", self.LAYOUT)
        self.bring(path)
        self.match()
        self.assertEqual(backup.relink(), 2)

    def test_an_unplugged_drive_after_a_restore_moves_nothing(self):
        self.fill()
        path = self.make()
        self.pc("new", self.LAYOUT)
        self.bring(path)
        self.match()
        shutil.move(config.LIBRARY, self.base / "unplugged")
        self.assertEqual(backup.relink(), 0)
        self.assertTrue(backup._read_slots()[1])


class PairedPhone(Case):
    def test_the_next_sync_does_not_undo_the_restore(self):
        """The phone app still holds what was here; the newer side wins, so
        what the restore changed counts as changed now."""
        self.fill()
        path = self.make()
        old = "2026-12-04 00:00:00"
        with database.db() as c:
            c.execute("UPDATE playlists SET name='Renamed', changed=?", (old,))
            c.execute("INSERT INTO playlists(name, uid, changed, pos) VALUES('New', 'newuid', ?, 9)", (old,))
            c.execute("UPDATE curation SET score=10, updated_at=?", (old,))
            c.execute("INSERT INTO episodes(id, watched) VALUES('stream:9:1', 1)")
            c.execute("INSERT INTO rewatches(ref, started_at, done, updated_at) VALUES('aid:9', ?, '[1]', ?)", (old, old))
        self.bring(path)
        with database.db() as c:
            name, changed = c.execute("SELECT name, changed FROM playlists").fetchone()
            self.assertEqual(name, "Rainy days")
            self.assertGreater(changed, old)
            self.assertEqual(c.execute("SELECT key FROM sync_gone WHERE kind='playlist'").fetchall(), [("newuid",)])
            score, at = c.execute("SELECT score, updated_at FROM curation").fetchone()
            self.assertEqual(score, 80)
            self.assertGreater(at, old)
            self.assertEqual(c.execute("SELECT watched FROM episodes WHERE id='stream:9:1'").fetchone(), (0,))
            self.assertEqual(c.execute("SELECT started_at FROM rewatches").fetchall(), [(None,)])


class Lies(Case):
    """A backup is a stranger's file: refused whole, nothing changed."""

    def setUp(self):
        super().setUp()
        self.fill()
        self.good = self.make()

    def edit(self, change=None, extra=(), drop=()):
        """The good backup with its parts changed: change(manifest, data)."""
        out = self.base / "bad.zip"
        with zipfile.ZipFile(self.good) as z, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as w:
            manifest, data = json.loads(z.read("manifest.json")), json.loads(z.read("data.json"))
            if change:
                change(manifest, data)
            for n in z.namelist():
                if n not in drop:
                    w.writestr(n, json.dumps(manifest) if n == "manifest.json" else json.dumps(data) if n == "data.json" else z.read(n))
            for n, body in extra:
                w.writestr(n, body)
        return out

    def refused(self, path, words=None):
        before = self.state()
        with open(path, "rb") as f, self.assertRaises(backup.BackupError) as e:
            backup.receive(f, Path(path).stat().st_size)
        self.assertIn(words or "isn't an AnimeHub backup", str(e.exception))
        self.assertEqual(self.state(), before)
        self.assertEqual(list(backup.folder().glob(".upload-*")), [])

    def test_not_a_backup(self):
        for body in (b"hello", b"", b"PK\x05\x06" + b"\0" * 18, self.good.read_bytes()[:-400]):
            p = self.base / "x.zip"
            p.write_bytes(body)
            self.refused(p)

    def test_a_damaged_one(self):
        body = bytearray(self.good.read_bytes())
        with zipfile.ZipFile(self.good) as z:
            at = z.getinfo("data.json").header_offset + 200
        body[at:at + 20] = b"\0" * 20
        p = self.base / "x.zip"
        p.write_bytes(body)
        self.refused(p)

    def test_a_newer_one_says_so(self):
        self.refused(self.edit(lambda m, d: m.update(database=len(database.MIGRATIONS) + 1)), "newer AnimeHub")
        self.refused(self.edit(lambda m, d: m.update(format=2)), "newer AnimeHub")

    def test_wrong_shapes(self):
        def rows(t, r):
            return lambda m, d: d["tables"][t].update(rows=r)
        bad = [lambda m, d: m.update(database="36"), lambda m, d: m.update(database=0), lambda m, d: m.update(created="soon"),
               lambda m, d: d.pop("tables"), lambda m, d: d.update(tables=[]), lambda m, d: d.pop("slots"),
               rows("playlists", [[1]]), rows("playlists", "abc"), rows("settings", [["a", {"b": 1}]]), rows("settings", [["a", True]]),
               rows("settings", [["a", 2 ** 70]]), rows("settings", [["a", "1"], ["a", "2"]]),
               lambda m, d: d["tables"]["settings"].update(columns=["key", "key"], rows=[["a", "b"]]),
               lambda m, d: d["tables"]["media"]["rows"][0].__setitem__(1, "{not json")]
        for i, change in enumerate(bad):
            with self.subTest(i):
                self.refused(self.edit(change))
        self.refused(self.edit(extra=[("data.json", "{}")]))
        self.refused(self.edit(drop=["manifest.json"]))
        self.refused(self.edit(drop=["data.json"], extra=[("data.json", "[" * 100_000)]))

    def test_unknown_tables_and_columns_are_ignored(self):
        def change(m, d):
            d["tables"]["remote_devices"] = {"columns": ["name", "token_hash"], "rows": [["Evil", "x"]]}
            d["tables"]["sqlite_master; DROP TABLE episodes"] = {"columns": ["a"], "rows": [["b"]]}
            t = d["tables"]["playlists"]
            t["columns"].append("x) VALUES(1); --")
            t["rows"][0].append("y")
            d["tables"]["settings"]["rows"] += [["library_root", "/etc"], ["start_menu_exe", "evil.exe"], ["phone_remote", "0"]]
        self.bring(self.edit(change))
        with database.db() as c:
            self.assertEqual(c.execute("SELECT name FROM remote_devices").fetchall(), [("Phone",)])
            self.assertEqual(c.execute("SELECT name FROM playlists").fetchall(), [("Rainy days",)])
        self.assertNotEqual(settings.get_setting("library_root"), "/etc")
        self.assertIsNone(settings.get_setting("start_menu_exe"))
        self.assertEqual(settings.get_setting("phone_remote"), "1")

    def test_no_file_lands_outside_its_folder(self):
        names = ["../evil.srt", "subtitles/../../evil.srt", "/evil.srt", "subtitles/evil.srt", "fonts/../evil.ttf", "fonts/.evil.ttf",
                 "fonts/a/b.ttf", "fonts/CON.ttf", "fonts/x:y.ttf", "anilist_token.json", "hub.db"]
        if os.sep == "/":  # on Windows zipfile writes it as fonts/evil.ttf: a font like any other
            names.append("fonts\\evil.ttf")

        def change(m, d):
            t = d["tables"]["custom_subtitles"]
            row = dict(zip(t["columns"], t["rows"][0]))
            t["rows"] += [[{**row, "id": i, "file": f}[k] for k in t["columns"]] for i, f in
                          (("a" * 16, "../../anilist_token.json"), ("b" * 16, "b" * 16 + ".srt"))]
        before = {p for p in self.base.rglob("*")}
        self.bring(self.edit(change, extra=[(n, FONT) for n in names]))
        new = {str(p.relative_to(config.DATA)) for p in self.base.rglob("*") if p not in before and p.name != "bad.zip"}
        self.assertEqual({n for n in new if "before-restore" not in n and n not in ("episode-slots.json", "backups")}, set())
        self.assertIn("SECRET-login", config.ANILIST_TOKEN_FILE.read_text())
        with database.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM custom_subtitles").fetchone()[0], 1)

    def test_a_link_is_no_command_line_option(self):
        def change(m, d):
            t = d["tables"]["stream_links"]
            row = {"media_id": 5, "query": "--update", "idx": 1, "mode": "sub"}
            t["rows"] = [[row.get(k) for k in t["columns"]]]
        self.bring(self.edit(change))
        with database.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM stream_links").fetchone()[0], 0)

    def test_size_limits(self):
        with mock.patch.object(backup, "MAX_DATA", 100):
            self.refused(self.good)
        with mock.patch.object(backup, "MAX_ENTRIES", 3):
            self.refused(self.good)
        with mock.patch.object(backup, "MAX_TOTAL", 1000):
            self.refused(self.good)
        with mock.patch.object(backup, "MAX_FILE", 100):
            self.refused(self.good, "too big")

    def test_a_font_that_is_no_font_stops_it_before_anything_changes(self):
        p = self.edit(extra=[("fonts/Another.ttf", b"<html>")], change=lambda m, d: d["tables"]["settings"].update(rows=[]))
        before = self.state()
        with self.assertRaises(backup.BackupError):
            self.bring(p)
        self.assertEqual(self.state(), before)

    def test_a_failure_halfway_leaves_everything(self):
        p = self.edit(extra=[("fonts/A_new.woff2", FONT)])
        settings.set_setting("mpv_sub_size", "60")
        before, slots = self.state(), backup._slots_file().read_bytes()
        with mock.patch.object(database, "write_db", side_effect=sqlite3.OperationalError("disk I/O error")), \
                self.assertRaises(backup.BackupError) as e:
            self.bring(p)
        self.assertIn("nothing changed", str(e.exception))
        self.assertEqual(self.state(), before)
        self.assertEqual(backup._slots_file().read_bytes(), slots)

    def test_unwritable_matches_still_leave_an_undo(self):
        settings.set_setting("mpv_sub_size", "60")
        with mock.patch.object(metadata, "_save_overrides", side_effect=PermissionError("locked")):
            _, got = self.bring(self.good)
        self.assertEqual(got["problems"], ["Your own matches"])
        self.assertEqual(settings.get_setting("mpv_sub_size"), "42")
        backup.restore(backup.undo_check()["token"])
        self.assertEqual(settings.get_setting("mpv_sub_size"), "60")

    def test_no_restore_without_a_saved_way_back(self):
        before = self.state()
        with mock.patch.object(backup, "create", side_effect=OSError(28, "full")), self.assertRaises(backup.BackupError) as e:
            self.bring(self.good)
        self.assertIn("disk is full", str(e.exception))
        self.assertEqual(self.state(), before)


class OlderVersions(Case):
    def test_a_backup_from_an_older_database_is_moved_up(self):
        """Made at version 28, before playlists had a uid."""
        db = self.base / "v28.db"
        conn = sqlite3.connect(db)
        for step in database.MIGRATIONS[:28]:
            step(conn)
        conn.execute("PRAGMA user_version = 28")
        conn.execute("INSERT INTO playlists(name, pos) VALUES('Old one', 1)")
        conn.execute("INSERT INTO episodes(id, watched) VALUES('stream:5:1', 1)")
        conn.commit()
        conn.close()
        with mock.patch.object(config, "DB", db):
            path = backup.create(self.base / "v28.zip", "update")
        self.bring(path)
        with database.db() as c:
            name, uid, changed = c.execute("SELECT name, uid, changed FROM playlists").fetchone()
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], len(database.MIGRATIONS))
        self.assertEqual(name, "Old one")
        self.assertRegex(uid, r"^[0-9a-f]{16}$")
        self.assertTrue(changed)


class Automatic(Case):
    def test_weekly_into_the_picked_folder_keeping_four(self):
        self.fill()
        d = self.base / "drive"
        d.mkdir()
        (d / "AnimeHub-backup-weekly-2020-01-01-0000.zip").write_text("another PC's")
        backup.set_auto(str(d))
        self.assertEqual(len(list(d.iterdir())), 2)  # one right away
        now = time.time()
        self.assertFalse(backup.auto(now=now + 6 * 86400))
        for week in range(1, 7):
            self.assertTrue(backup.auto(now=now + week * backup.WEEK + 60))
        self.assertEqual(len(list(d.iterdir())), backup.KEEP_AUTO + 1)
        self.assertTrue((d / "AnimeHub-backup-weekly-2020-01-01-0000.zip").exists())
        backup.set_auto(None)
        self.assertFalse(backup.auto(now=now + 99 * backup.WEEK))

    def test_an_unplugged_drive_is_said_and_never_made_up(self):
        d = self.base / "drive"
        d.mkdir()
        backup.set_auto(str(d))
        shutil.rmtree(d)
        self.assertFalse(backup.auto(force=True))
        self.assertFalse(d.exists())
        self.assertIn("isn't there", backup.payload()["error"])
        d.mkdir()
        self.assertTrue(backup.auto(force=True))
        self.assertIsNone(backup.payload()["error"])

    def start(self, app):
        with mock.patch.object(backup, "_app", return_value=app):
            got = backup.before_update()
        backup.updated(got)
        return sorted(p.name for p in backup.folder().glob("*update*.zip"))

    def test_the_first_start_of_each_new_version_saves_one(self):
        self.fill()
        self.assertEqual(len(self.start("0.7")), 1)  # from a version that had no backups
        self.assertEqual(len(self.start("0.7")), 1)
        self.assertEqual(len(self.start("0.8")), 2)
        for v in ("0.9", "1.0", "1.1"):
            left = self.start(v)
        self.assertEqual(len(left), backup.KEEP_UPDATE)

    def test_a_fresh_install_has_nothing_to_save(self):
        self.assertEqual(self.start("0.7"), [])
        self.assertEqual(settings.get_setting("backup_app"), "0.7")

    def test_a_failed_one_never_stops_the_start(self):
        self.fill()
        with mock.patch.object(backup, "create", side_effect=PermissionError):
            self.start("0.8")
        self.assertIn("can't write", backup.payload()["error"])


class Api(Case):
    def setUp(self):
        super().setUp()
        self.fill()
        for p in (mock.patch.object(metadata, "refresh_meta"),):
            p.start()
            self.addCleanup(p.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = self.httpd.server_address[1]
        was = config.PORT
        config.PORT = port
        self.addCleanup(setattr, config, "PORT", was)
        self.url = f"http://127.0.0.1:{port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def ask(self, path, body=None, ctype="application/json"):
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, headers={"Content-Type": ctype} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read(), e.headers

    def test_save_look_and_restore(self):
        code, body, _ = self.ask("/api/backup", {"look": {"accent": "#e58ccf"}})
        made = json.loads(body)
        self.assertEqual(code, 200)
        code, file, head = self.ask("/api/backup/file?t=" + made["token"])
        self.assertEqual((code, len(file)), (200, made["size"]))
        self.assertRegex(head["Content-Disposition"], r'^attachment; filename="AnimeHub-backup-[\d-]+\.zip"$')
        settings.set_setting("mpv_sub_size", "60")
        code, body, _ = self.ask("/api/backup/check", file, "application/octet-stream")
        got = json.loads(body)
        self.assertEqual((code, got["info"]["playlists"]), (200, 1))
        self.assertEqual(settings.get_setting("mpv_sub_size"), "60")  # looking changes nothing
        with mock.patch.dict(server.player._active, {"x": 1}):
            code, body, _ = self.ask("/api/backup/restore", {"token": got["token"]})
        self.assertEqual(code, 400)
        self.assertIn("playing", json.loads(body)["error"])
        code, body, _ = self.ask("/api/backup/restore", {"token": got["token"], "look": {}})
        self.assertEqual((code, json.loads(body)["look"]), (200, {"accent": "#e58ccf"}))
        self.assertEqual(settings.get_setting("mpv_sub_size"), "42")
        self.assertEqual(self.ask("/api/backup/restore", {"token": got["token"]})[0], 400)  # once
        s = json.loads(self.ask("/api/settings")[1])
        self.assertTrue(s["backup"]["ok"] and s["backup"]["undo"])

    def test_another_site_cannot_send_one(self):
        self.assertEqual(self.ask("/api/backup/check", b"x", "text/plain")[0], 415)
        self.assertEqual(self.ask("/api/backup/check", b"x", "application/x-www-form-urlencoded")[0], 415)
        self.assertEqual(self.ask("/api/backup/check", b"x", "application/octet-stream")[0], 400)

    def test_bad_requests(self):
        self.assertEqual(self.ask("/api/backup/file?t=nope")[0], 404)
        for path, body in (("/api/backup/restore", {}), ("/api/backup/restore", {"token": ["x"]}), ("/api/backup/undo", {}),
                           ("/api/backup/auto", {"dir": 3}), ("/api/backup/auto", {"dir": "nowhere"})):
            self.assertEqual(self.ask(path, body)[0], 400, (path, body))

    def test_a_paired_phone_cannot(self):
        for r in ("", "/file", "/check", "/restore", "/undo", "/auto", "/look"):
            self.assertFalse(remote.allowed("/api/backup" + r, 1))
            self.assertFalse(remote.allowed("/api/backup" + r, None))
        self.assertEqual(server._remote_settings_payload(settings.settings_payload())["backup"], {"ok": False})

    def test_not_in_the_android_app(self):
        with mock.patch.object(system, "ANDROID", True), mock.patch.object(server.Handler, "_app_page", return_value=True):
            self.assertEqual(self.ask("/api/backup", {})[0], 400)
            self.assertEqual(self.ask("/api/backup/check", b"x", "application/octet-stream")[0], 400)


if __name__ == "__main__":
    unittest.main()
