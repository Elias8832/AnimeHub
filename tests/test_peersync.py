"""Sync between the Android app and a PC (Decision 91): episodes merge
three-way (a side that changed wins, both changed: further along), each
write checks the slot is still what the merge saw, playlists and list
entries go to the newer side, and pairing runs through the phone remote's
real listener."""
import json
import shutil
import threading
import time
import unittest
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from tests import support
from animehub import database, downloader, library, peersync, player, playlists, progress, remote, server, settings, streaming
from animehub.config import config

PC_DB = support.TMP / "peersync-pc.db"
APP_DB = support.TMP / "peersync-app.db"


@contextmanager
def device(path):
    """Run as one device: its own database, no library folder."""
    with patch.object(config, "DB", path), patch.object(config, "LIBRARY", None):
        yield


def fresh():
    for p in (PC_DB, APP_DB):
        for f in p.parent.glob(p.name + "*"):
            f.unlink()
        with device(p):
            database.init_db()


def fake_call(address, path, token=None, body=None):
    """The PC's two routes, run against the PC's database."""
    assert token == "tok"
    with device(PC_DB):
        if path == "/api/sync/facts":
            return json.loads(json.dumps(peersync.facts_payload())), None
        if path == "/api/sync/apply":
            body = json.loads(json.dumps(body))
            assert peersync.check_apply(body) is None, peersync.check_apply(body)
            return peersync.apply_payload(body), None
    raise AssertionError(path)


def sync():
    with device(APP_DB), patch.object(peersync, "_call", fake_call):
        return peersync.sync_once()


def ep(path, eid, watched=0, position=0, duration=0, last=None):
    with device(path), database.db() as c:
        c.execute("INSERT INTO episodes(id, watched, position, duration, last_played) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(id) DO UPDATE SET watched=excluded.watched, position=excluded.position, "
                  "duration=excluded.duration, last_played=excluded.last_played",
                  (eid, watched, position, duration, last))


def row(path, eid):
    with device(path), database.db() as c:
        r = c.execute("SELECT watched, position, duration, last_played FROM episodes WHERE id=?", (eid,)).fetchone()
    return r and (bool(r[0]), r[1], r[2], r[3])


def paired():
    with device(APP_DB), database.db() as c:
        c.execute("INSERT INTO sync_peer(id, address, token, paired) VALUES(1, 'http://pc:8788', 'tok', '2026-11-12 10:00:00')")


class Merge(unittest.TestCase):
    A = [True, 0.0, 1400.0, "2026-11-10 20:00:00"]
    B = [False, 600.0, 1400.0, "2026-11-11 20:00:00"]

    def test_only_one_side_changed_wins_even_backwards(self):
        base = {"1:1": self.A}
        unticked = [False, 0.0, 1400.0, "2026-11-10 20:00:00"]
        self.assertEqual(peersync.merge_episodes({"1:1": unticked}, {"1:1": self.A}, base), {"1:1": unticked})
        self.assertEqual(peersync.merge_episodes({"1:1": self.A}, {"1:1": unticked}, base), {"1:1": unticked})

    def test_both_changed_further_along_wins(self):
        got = peersync.merge_episodes({"1:1": self.A}, {"1:1": self.B}, None)
        self.assertEqual(got, {"1:1": [True, 600.0, 1400.0, "2026-11-11 20:00:00"]})

    def test_a_slot_only_one_side_has(self):
        self.assertEqual(peersync.merge_episodes({}, {"1:2": self.B}, {}), {"1:2": self.B})
        # Missing here (a deleted file): unchanged, not unwatched. An explicit
        # EMPTY is a real untick and wins.
        self.assertEqual(peersync.merge_episodes({}, {"1:2": self.B}, {"1:2": self.B}), {"1:2": self.B})
        self.assertEqual(peersync.merge_episodes({"1:2": peersync.EMPTY}, {"1:2": self.B}, {"1:2": self.B}),
                         {"1:2": peersync.EMPTY})

    def test_an_older_peer_merges_as_before(self):
        # Its answer has no every_slot: a slot it leaves out is EMPTY.
        self.assertEqual(peersync.merge_episodes({"1:2": self.B}, {}, {"1:2": self.B}, False), {"1:2": peersync.EMPTY})
        self.assertEqual(peersync.merge_episodes({"1:2": self.B}, {}, {"1:2": self.B}), {"1:2": self.B})

    def test_addresses(self):
        for raw in ("192.168.1.20:8789", " http://192.168.1.20:8789/ ", "HTTP://192.168.1.20:8789",
                    "http://192.168.1.20:8789/pair?c=123456"):
            self.assertEqual(peersync.normal_address(raw), "http://192.168.1.20:8789")
        self.assertEqual(peersync.normal_address("127.0.0.1:8789"), "http://127.0.0.1:8789")
        for raw in ("", "192.168.1.20", "http://:80", 5,
                    "file:///etc/passwd", "ftp://192.168.1.20:21",
                    "169.254.169.254:80", "http://169.254.169.254:80/",
                    "[fe80::1]:8789", "0.0.0.0:8789"):
            with self.assertRaises(peersync.SyncError, msg=str(raw)):
                peersync.normal_address(raw)

    def test_apply_shape_is_checked(self):
        ok = {"episodes": {"5:1": [peersync.EMPTY, self.A]}, "playlists": {}, "gone": {}, "curation": {}}
        self.assertIsNone(peersync.check_apply(ok))
        for bad in ({"episodes": {"x:1": [peersync.EMPTY, self.A]}},
                    {"episodes": {"5:1": [peersync.EMPTY, [True, -1, 0, None]]}},
                    {"playlists": {"abc": {"name": "x", "changed": "", "items": []}}},
                    {"playlists": {"0123456789abcdef": {"name": "x", "changed": "", "items": [{"ref": "sid:9", "title": "x"}]}}},
                    {"playlists": {"0123456789abcdef": {"name": "x", "changed": "", "items": [], "color": {}}}},
                    {"curation": {"aid:1": {"updated_at": "x", "status": ["no"]}}}):
            self.assertIsNotNone(peersync.check_apply(bad), bad)


class Episodes(unittest.TestCase):
    def setUp(self):
        fresh()
        paired()

    def test_first_sync_brings_the_pcs_watching_over_and_back(self):
        ep(PC_DB, "stream:5:1", 1, 0, 1420, "2026-11-10 20:00:00")
        ep(PC_DB, "stream:5:2", 0, 612.5, 1420, "2026-11-10 20:30:00")
        ep(APP_DB, "stream:9:3", 1, 0, 1400, "2026-11-11 08:00:00")
        sync()
        self.assertEqual(row(APP_DB, "stream:5:1"), (True, 0, 1420, "2026-11-10 20:00:00"))
        self.assertEqual(row(APP_DB, "stream:5:2"), (False, 612.5, 1420, "2026-11-10 20:30:00"))
        self.assertEqual(row(PC_DB, "stream:9:3"), (True, 0, 1400, "2026-11-11 08:00:00"))
        with device(APP_DB):
            self.assertEqual(peersync.peer()["snapshot"]["5:2"], [False, 612.5, 1420.0, "2026-11-10 20:30:00"])
            self.assertIsNotNone(peersync.peer()["last_ok"])
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})  # nothing left to do

    def test_an_untick_reaches_the_other_side(self):
        ep(PC_DB, "stream:5:1", 1, 0, 1420, "2026-11-10 20:00:00")
        sync()
        ep(APP_DB, "stream:5:1", 0, 0, 1420, "2026-11-10 20:00:00")
        sync()
        self.assertFalse(row(PC_DB, "stream:5:1")[0])

    def test_an_untick_on_the_pc_reaches_the_app(self):
        ep(PC_DB, "stream:5:1", 1, 0, 1420, "2026-11-10 20:00:00")
        sync()
        ep(PC_DB, "stream:5:1", 0, 0, 0, None)  # not meaningful: sent as an explicit EMPTY
        sync()
        self.assertFalse(row(APP_DB, "stream:5:1")[0])

    def test_a_file_deleted_on_the_pc_keeps_the_apps_mark(self):
        pc_slots = {"7:3": ["file-abc"]}
        real = peersync.slot_map
        ep(PC_DB, "file-abc", 1, 0, 1400, "2026-11-12 08:00:00")
        with patch.object(peersync, "slot_map", lambda: dict(pc_slots) if config.DB == PC_DB else real()):
            sync()
            self.assertEqual(row(APP_DB, "stream:7:3"), (True, 0, 1400, "2026-11-12 08:00:00"))
            pc_slots.clear()  # watched, then deleted (or the drive unplugged)
            self.assertEqual(sync(), {"pulled": 0, "pushed": 0})
            self.assertEqual(row(APP_DB, "stream:7:3"), (True, 0, 1400, "2026-11-12 08:00:00"))
            self.assertIsNone(row(PC_DB, "stream:7:3"))  # nothing new for the PC: no online twin made
            # Played again on the app: that is new, and reaches the PC as its online episode.
            ep(APP_DB, "stream:7:3", 1, 300, 1400, "2026-11-13 08:00:00")
            sync()
            self.assertEqual(row(PC_DB, "stream:7:3"), (True, 300, 1400, "2026-11-13 08:00:00"))
            pc_slots["7:3"] = ["file-abc", "stream:7:3"]  # downloaded again (slot_map adds its online row)
            self.assertEqual(sync(), {"pulled": 0, "pushed": 0})  # the two agree

    def test_both_played_the_later_stop_point_wins(self):
        sync()
        ep(PC_DB, "stream:5:4", 0, 300, 1420, "2026-11-12 09:00:00")
        ep(APP_DB, "stream:5:4", 0, 900, 1420, "2026-11-12 10:00:00")
        sync()
        self.assertEqual(row(PC_DB, "stream:5:4"), (False, 900, 1420, "2026-11-12 10:00:00"))
        self.assertEqual(row(APP_DB, "stream:5:4"), (False, 900, 1420, "2026-11-12 10:00:00"))

    def test_a_slot_that_moved_meanwhile_is_left_for_next_time(self):
        ep(PC_DB, "stream:5:1", 0, 100, 1420, "2026-11-12 09:00:00")
        with device(APP_DB):
            done = peersync.apply_episodes({"5:1": [[False, 50.0, 1420.0, "2026-11-12 08:00:00"],
                                                    [False, 999.0, 1420.0, "2026-11-12 09:30:00"]]})
        self.assertEqual(done, [])  # the app had nothing there, not what the merge saw
        with device(PC_DB):
            done = peersync.apply_episodes({"5:1": [[False, 50.0, 1420.0, "2026-11-12 08:00:00"],
                                                    [False, 999.0, 1420.0, "2026-11-12 09:30:00"]]})
        self.assertEqual(done, [])
        self.assertEqual(row(PC_DB, "stream:5:1")[1], 100)

    def test_a_skipped_write_keeps_the_old_agreement(self):
        ep(PC_DB, "stream:5:1", 0, 100, 1420, "2026-11-12 09:00:00")
        real = peersync.apply_episodes
        with patch.object(peersync, "apply_episodes", lambda changes, slots=None: [] if changes else real(changes, slots)):
            sync()  # the app's write "lost the race"
        with device(APP_DB):
            self.assertNotIn("5:1", peersync.peer()["snapshot"])
        sync()
        self.assertEqual(row(APP_DB, "stream:5:1")[1], 100)

    def test_facts_go_to_the_files_of_the_slot(self):
        ep(PC_DB, "stream:7:3", 0, 400, 1400, "2026-11-12 09:00:00")
        with patch.object(peersync, "slot_map", lambda: {"7:3": ["file-abc"]} if config.DB == APP_DB else {"7:3": ["stream:7:3"]}):
            sync()
        self.assertEqual(row(APP_DB, "file-abc"), (False, 400, 1400, "2026-11-12 09:00:00"))
        self.assertIsNone(row(APP_DB, "stream:7:3"))

    def test_a_file_and_its_online_twin_are_one_slot(self):
        ep(APP_DB, "file-abc", 1, 0, 1400, "2026-11-12 08:00:00")
        ep(APP_DB, "stream:7:3", 0, 200, 1400, "2026-11-12 09:00:00")
        with device(APP_DB), patch.object(peersync, "slot_map", lambda: {"7:3": ["file-abc", "stream:7:3"]}):
            self.assertEqual(peersync.episode_facts(), {"7:3": [True, 200.0, 1400.0, "2026-11-12 09:00:00"]})

    def test_stream_ids_and_odd_numbers(self):
        self.assertEqual(peersync._stream_slot("stream:5:3"), "5:3")
        self.assertEqual(peersync._stream_slot("stream:5:03"), "5:3")
        self.assertIsNone(peersync._stream_slot("stream:5:12.5"))
        self.assertIsNone(peersync._stream_slot("stream:5:0"))
        self.assertIsNone(peersync._stream_slot("stream:x:1"))


class Lists(unittest.TestCase):
    def setUp(self):
        fresh()
        paired()

    def lists(self, path):
        with device(path):
            return playlists.all_playlists()

    def test_a_playlist_travels_and_changes_follow(self):
        with device(PC_DB):
            pid = playlists.create("Winter", {"ref": "aid:1", "title": "Frieren", "poster": "/img/1.jpg"})
            playlists.add(pid, {"ref": "sid:folder9", "title": "Home videos", "poster": None})
        sync()
        got = self.lists(APP_DB)
        self.assertEqual([(p["name"], p["items"]) for p in got],
                         [("Winter", [{"ref": "aid:1", "title": "Frieren", "poster": None}])])  # no PC paths, no PC folders
        with device(APP_DB):
            playlists.rename(got[0]["id"], "Winter nights")
            playlists.add(got[0]["id"], {"ref": "aid:2", "title": "Dandadan", "poster": "https://s4.anilist.co/x.jpg"})
        sync()
        pc = self.lists(PC_DB)[0]
        self.assertEqual(pc["name"], "Winter nights")
        self.assertEqual([i["ref"] for i in pc["items"]], ["aid:1", "aid:2", "sid:folder9"])  # its own folder stays
        self.assertEqual(pc["items"][0]["poster"], "/img/1.jpg")
        with device(PC_DB):
            playlists.delete(pc["id"])
        sync()
        self.assertEqual(self.lists(APP_DB), [])
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})

    def test_same_name_before_the_first_sync_is_one_list(self):
        for path, ref in ((PC_DB, "aid:1"), (APP_DB, "aid:2")):
            with device(path):
                playlists.create("Favourites", {"ref": ref, "title": ref})
        sync()
        self.assertEqual(len(self.lists(APP_DB)), 1)
        self.assertEqual(len(self.lists(PC_DB)), 1)
        with device(APP_DB), database.db() as c:
            app_uid = c.execute("SELECT uid FROM playlists").fetchone()[0]
        with device(PC_DB), database.db() as c:
            self.assertEqual(c.execute("SELECT uid FROM playlists").fetchone()[0], app_uid)
        # P6-1: joined, the older one's shows aren't dropped on either side
        for path in (APP_DB, PC_DB):
            self.assertEqual(sorted(i["ref"] for i in self.lists(path)[0]["items"]), ["aid:1", "aid:2"])
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})

    def test_a_list_deleted_before_a_first_sync_is_not_joined_to_its_new_namesake(self):
        # Second pass S1-1: deleted on the PC after its last change, then a
        # fresh list under the same name; the phone's copy goes, not into it.
        F = dict(color=None, note=None, icon=None, pinned=0, head=None, view=None, dim=None, pos=0)
        old, new = "a" * 16, "c" * 16
        mine = {"lists": {old: dict(F, name="Watch later", changed="2026-12-01 10:00:00.000000",
                                    items=[{"ref": "aid:1", "title": "a", "poster": None}])}, "gone": {}}
        theirs = {"lists": {new: dict(F, name="Watch later", changed="2026-12-10 10:00:00.000000",
                                      items=[{"ref": "aid:9", "title": "b", "poster": None}])},
                  "gone": {old: "2026-12-10 09:59:00.000000"}}
        for_me, gone_me, for_them, _, renames = peersync.merge_playlists(mine, theirs, first=True)
        self.assertEqual(renames, {})
        self.assertEqual([i["ref"] for i in for_me[new]["items"]], ["aid:9"])
        self.assertIn(old, gone_me)
        self.assertEqual(for_them, {})

    def test_same_name_after_the_first_sync_stays_two_lists(self):
        # P6-1: only lists made before the first sync become one (Decision 91)
        sync()
        for path, ref in ((APP_DB, "aid:2"), (PC_DB, "aid:1")):
            with device(path):
                playlists.create("Favourites", {"ref": ref, "title": ref})
        sync()
        for path in (APP_DB, PC_DB):
            self.assertEqual(sorted(i["ref"] for p in self.lists(path) for i in p["items"]), ["aid:1", "aid:2"])
            self.assertEqual(len(self.lists(path)), 2)

    def test_an_edit_made_during_a_sync_is_not_overwritten(self):
        """P6-5: the merge decides from facts read at the start; a list or
        entry the PC changed since then keeps its newer edit."""
        with device(PC_DB):
            pid = playlists.create("Weekend", {"ref": "aid:1", "title": "Frieren"})
        sync()
        with device(APP_DB):
            playlists.add(playlists.all_playlists()[0]["id"], {"ref": "aid:2", "title": "Dandadan"})
        with device(APP_DB), database.db() as c:
            c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:5', 'CURRENT', '2026-11-12 10:00:02')")
        with device(PC_DB), database.db() as c:
            c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:5', 'PLANNING', '2026-11-12 10:00:00')")

        def editing_meanwhile(address, path, token=None, body=None):
            if path == "/api/sync/apply":
                with device(PC_DB):
                    playlists.add(pid, {"ref": "aid:3", "title": "Mushishi"})
                    with database.db() as c:
                        c.execute("UPDATE curation SET status='COMPLETED', updated_at='2026-11-12 10:00:03' WHERE ref='aid:5'")
            return fake_call(address, path, token, body)

        with device(APP_DB), patch.object(peersync, "_call", editing_meanwhile):
            peersync.sync_once()
        self.assertEqual([i["ref"] for i in self.lists(PC_DB)[0]["items"]], ["aid:1", "aid:3"])
        with device(PC_DB), database.db() as c:
            self.assertEqual(c.execute("SELECT status FROM curation WHERE ref='aid:5'").fetchone()[0], "COMPLETED")
        sync()  # the next sync carries the newer edits over
        self.assertEqual([i["ref"] for i in self.lists(APP_DB)[0]["items"]], ["aid:1", "aid:3"])

    def test_your_own_entries_newer_wins(self):
        for path, status, when in ((PC_DB, "COMPLETED", "2026-11-12 10:00:00"), (APP_DB, "CURRENT", "2026-11-11 10:00:00")):
            with device(path), database.db() as c:
                c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:5', ?, ?)", (status, when))
        with device(PC_DB), database.db() as c:
            c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('sid:abc', 'CURRENT', '2026-11-12 10:00:00')")
        sync()
        with device(APP_DB), database.db() as c:
            self.assertEqual(c.execute("SELECT status FROM curation WHERE ref='aid:5'").fetchone()[0], "COMPLETED")
            self.assertIsNone(c.execute("SELECT 1 FROM curation WHERE ref='sid:abc'").fetchone())


class UseThePcs(unittest.TestCase):
    """Pairing with "Use the PC's" (Decision 98): the first sync makes this
    device look like the PC and sends the PC nothing; later syncs merge."""

    def setUp(self):
        fresh()
        paired()
        with device(APP_DB), database.db() as c:
            c.execute("UPDATE sync_peer SET take='pc'")

    def test_the_phone_gives_way_and_the_pc_is_untouched(self):
        ep(PC_DB, "stream:5:1", 1, 0, 1420, "2026-11-10 20:00:00")
        ep(PC_DB, "stream:5:2", 0, 300, 1420, "2026-11-09 20:00:00")
        ep(APP_DB, "stream:5:2", 1, 0, 1420, "2026-11-12 20:00:00")   # further along here, still the PC's wins
        ep(APP_DB, "stream:9:3", 0, 812, 1400, "2026-11-11 08:00:00")  # only here: cleared
        with device(PC_DB):
            playlists.create("Winter", {"ref": "aid:1", "title": "Frieren"})
        with device(APP_DB):
            playlists.create("Test list", {"ref": "aid:7", "title": "Test"})
        for path, status in ((PC_DB, "COMPLETED"), (APP_DB, "CURRENT")):
            with device(path), database.db() as c:
                c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:5', ?, '2026-11-01 10:00:00')", (status,))
        with device(APP_DB), database.db() as c:
            c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:8', 'PLANNING', '2026-11-13 10:00:00')")
        self.assertEqual(sync()["pushed"], 0)
        self.assertEqual(row(APP_DB, "stream:5:1"), (True, 0, 1420, "2026-11-10 20:00:00"))
        self.assertEqual(row(APP_DB, "stream:5:2"), (False, 300, 1420, "2026-11-09 20:00:00"))
        self.assertEqual(row(APP_DB, "stream:9:3"), (False, 0, 1400, None))  # its length stays
        self.assertIsNone(row(PC_DB, "stream:9:3"))
        with device(APP_DB):
            self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Winter"])
            with database.db() as c:
                self.assertEqual(c.execute("SELECT ref, status FROM curation ORDER BY ref").fetchall(), [("aid:5", "COMPLETED")])
            self.assertIsNone(peersync.peer()["take"])
        with device(PC_DB):
            self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Winter"])
            with database.db() as c:
                self.assertEqual(c.execute("SELECT status FROM curation WHERE ref='aid:5'").fetchone()[0], "COMPLETED")
        # From now on it merges both ways.
        ep(APP_DB, "stream:5:3", 0, 90, 1420, "2026-11-14 20:00:00")
        sync()
        self.assertEqual(row(PC_DB, "stream:5:3"), (False, 90, 1420, "2026-11-14 20:00:00"))
        with device(PC_DB):
            self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Winter"])  # the dropped list stays gone
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})

    def test_combine_is_the_default(self):
        ep(APP_DB, "stream:9:3", 1, 0, 1400, "2026-11-11 08:00:00")
        with device(APP_DB), database.db() as c:
            c.execute("UPDATE sync_peer SET take=NULL")
        sync()
        self.assertEqual(row(PC_DB, "stream:9:3"), (True, 0, 1400, "2026-11-11 08:00:00"))

    def test_an_unknown_choice_is_refused(self):
        with self.assertRaises(peersync.SyncError):
            peersync.pair("192.168.1.20:8789", "123456", "bogus")
        with device(APP_DB), self.assertRaises(peersync.SyncError):
            peersync.set_sync(True, "none")


class UseThePhones(unittest.TestCase):
    """Pairing with "Use the phone's" (Decision 98 amended): the first sync
    makes the PC look like the phone and leaves the phone untouched; later
    syncs merge both ways."""

    def setUp(self):
        fresh()
        paired()
        with device(APP_DB), database.db() as c:
            c.execute("UPDATE sync_peer SET take='phone'")

    def test_the_pc_gives_way_and_the_phone_is_untouched(self):
        ep(APP_DB, "stream:5:1", 1, 0, 1420, "2026-11-10 20:00:00")
        ep(APP_DB, "stream:5:2", 0, 300, 1420, "2026-11-09 20:00:00")
        ep(PC_DB, "stream:5:2", 1, 0, 1420, "2026-11-12 20:00:00")   # further along on PC, still phone wins
        ep(PC_DB, "stream:9:3", 0, 812, 1400, "2026-11-11 08:00:00")  # only on PC: cleared
        with device(APP_DB):
            playlists.create("Phone list", {"ref": "aid:1", "title": "Frieren"})
        with device(PC_DB):
            playlists.create("PC only", {"ref": "aid:7", "title": "Test"})
        for path, status in ((APP_DB, "COMPLETED"), (PC_DB, "CURRENT")):
            with device(path), database.db() as c:
                c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:5', ?, '2026-11-01 10:00:00')", (status,))
        with device(PC_DB), database.db() as c:
            c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:8', 'PLANNING', '2026-11-13 10:00:00')")
            c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('sid:local', 'CURRENT', '2026-11-13 10:00:00')")
        with device(APP_DB):
            library.hide_continue("aid:11", True)
            library.hide_continue("aid:13", True)
            with database.db() as c:  # hidden BEFORE pairing: "Use the phone's" still pushes it
                c.execute("UPDATE continue_hidden SET at='2026-11-10 10:00:00' WHERE show_id='aid:13'")
        with device(PC_DB):
            library.hide_continue("aid:12", True)
            library.hide_continue("aid:13", False)  # PC had a newer Undo on aid:13: phone's hide still wins
        res = sync()
        self.assertEqual(res["pulled"], 0)
        self.assertGreater(res["pushed"], 0)
        self.assertEqual(row(PC_DB, "stream:5:1"), (True, 0, 1420, "2026-11-10 20:00:00"))
        self.assertEqual(row(PC_DB, "stream:5:2"), (False, 300, 1420, "2026-11-09 20:00:00"))
        self.assertEqual(row(PC_DB, "stream:9:3"), (False, 0, 1400, None))  # its length stays
        self.assertIsNone(row(APP_DB, "stream:9:3"))
        with device(PC_DB):
            self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Phone list"])
            with database.db() as c:
                self.assertEqual(c.execute("SELECT ref, status FROM curation ORDER BY ref").fetchall(),
                                 [("aid:5", "COMPLETED"), ("sid:local", "CURRENT")])
                self.assertEqual(set(r[0] for r in c.execute("SELECT show_id FROM continue_hidden")), {"aid:11", "aid:13"})
        with device(APP_DB):
            self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Phone list"])
            self.assertIsNone(peersync.peer()["take"])
            with database.db() as c:
                self.assertEqual(set(r[0] for r in c.execute("SELECT show_id FROM continue_hidden")), {"aid:11", "aid:13"})
        # One follow-up sync aligns aid:13's timestamp (since PC had a newer Undo), then stays completely quiet.
        sync()
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})
        # From now on it merges both ways.
        ep(PC_DB, "stream:5:3", 0, 90, 1420, "2026-11-14 20:00:00")
        sync()
        self.assertEqual(row(APP_DB, "stream:5:3"), (False, 90, 1420, "2026-11-14 20:00:00"))
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})

    def test_stale_delete_on_pc_does_not_wipe_phones_playlist(self):
        with device(APP_DB):
            playlists.create("Keep me", {"ref": "aid:1", "title": "Frieren"})
            with database.db() as c:
                uid = c.execute("SELECT uid FROM playlists").fetchone()[0]
                c.execute("UPDATE playlists SET changed='2026-11-10 10:00:00'")
        with device(PC_DB), database.db() as c:
            c.execute("INSERT INTO sync_gone(kind, key, ts) VALUES('playlist', ?, '2026-11-20 10:00:00')", (uid,))
        sync()
        sync()
        for path in (PC_DB, APP_DB):
            with device(path):
                self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Keep me"])

    def test_drop_curation_shape_is_checked(self):
        self.assertIsNone(peersync.check_apply({"drop_curation": ["aid:5"]}))
        for bad in ("aid:5", ["sid:5"], [5]):
            self.assertIsNotNone(peersync.check_apply({"drop_curation": bad}), bad)


class OnlyFromNowOn(unittest.TestCase):
    """Pairing with "Only from now on" (Decision 98 amended): existing data
    stays separate on each device; only changes made after pairing sync."""

    def setUp(self):
        fresh()
        paired()
        with device(APP_DB), database.db() as c:
            c.execute("UPDATE sync_peer SET take='new'")

    def test_existing_stays_separate_and_new_changes_sync(self):
        ep(PC_DB, "stream:1:1", 1, 0, 1400, "2026-11-10 20:00:00")
        ep(APP_DB, "stream:2:1", 1, 0, 1400, "2026-11-11 20:00:00")
        with device(PC_DB):
            pc_pl = playlists.create("PC list", {"ref": "aid:1", "title": "One"})
            library.hide_continue("aid:10", True)
            with database.db() as c:
                c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:10', 'COMPLETED', '2026-11-10 10:00:00')")
        with device(APP_DB):
            app_pl = playlists.create("Phone list", {"ref": "aid:2", "title": "Two"})
            library.hide_continue("aid:20", True)
            with database.db() as c:
                c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:20', 'PLANNING', '2026-11-11 10:00:00')")
        # First sync baselines both sides without changing either.
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})
        self.assertIsNone(row(APP_DB, "stream:1:1"))
        self.assertIsNone(row(PC_DB, "stream:2:1"))
        with device(APP_DB):
            self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Phone list"])
            self.assertIsNone(peersync.peer()["take"])
            self.assertIsNotNone(peersync.peer()["baseline"])
        with device(PC_DB):
            self.assertEqual([p["name"] for p in playlists.all_playlists()], ["PC list"])
        # New changes after pairing travel both ways while old items stay separate.
        ep(APP_DB, "stream:3:1", 0, 420, 1400, "2026-11-24 10:00:00")
        ep(PC_DB, "stream:4:1", 1, 0, 1400, "2026-11-24 10:05:00")
        with device(APP_DB):
            playlists.create("Shared", {"ref": "aid:3", "title": "Three"})
            library.hide_continue("aid:30", True)
            with database.db() as c:
                c.execute("INSERT INTO curation(ref, status, updated_at) VALUES('aid:30', 'CURRENT', '2026-11-24 10:00:00')")
        sync()
        self.assertEqual(row(PC_DB, "stream:3:1"), (False, 420, 1400, "2026-11-24 10:00:00"))
        self.assertEqual(row(APP_DB, "stream:4:1"), (True, 0, 1400, "2026-11-24 10:05:00"))
        self.assertIsNone(row(APP_DB, "stream:1:1"))  # pre-existing PC episode still untouched
        self.assertIsNone(row(PC_DB, "stream:2:1"))   # pre-existing phone episode still untouched
        with device(PC_DB):
            self.assertEqual([p["name"] for p in playlists.all_playlists()], ["PC list", "Shared"])
            with database.db() as c:
                self.assertEqual(c.execute("SELECT status FROM curation WHERE ref='aid:30'").fetchone()[0], "CURRENT")
                self.assertIsNone(c.execute("SELECT 1 FROM curation WHERE ref='aid:20'").fetchone())
                self.assertEqual(set(r[0] for r in c.execute("SELECT show_id FROM continue_hidden")), {"aid:10", "aid:30"})
        # Editing a pre-existing item after pairing syncs that item too.
        with device(APP_DB):
            playlists.rename(app_pl, "Phone list 2")
        ep(PC_DB, "stream:1:1", 1, 150, 1400, "2026-11-24 11:00:00")
        sync()
        self.assertEqual(row(APP_DB, "stream:1:1"), (True, 150, 1400, "2026-11-24 11:00:00"))
        with device(PC_DB):
            self.assertIn("Phone list 2", [p["name"] for p in playlists.all_playlists()])
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})


class KeepSeparateAndToggle(unittest.TestCase):
    """Pairing with "Keep them separate" ("none") and toggling data sync
    off and back on without unpairing."""

    def setUp(self):
        fresh()
        paired()

    def test_sync_off_blocks_sync_and_toggle_back_on_uses_choice(self):
        ep(PC_DB, "stream:5:1", 1, 0, 1420, "2026-11-10 20:00:00")
        ep(APP_DB, "stream:9:1", 1, 0, 1400, "2026-11-11 20:00:00")
        with device(APP_DB):
            st = peersync.set_sync(False)
            self.assertTrue(st["paired"])
            self.assertFalse(st["sync"])
            with self.assertRaises(peersync.SyncError):
                peersync.sync_once()
        self.assertIsNone(row(APP_DB, "stream:5:1"))
        self.assertIsNone(row(PC_DB, "stream:9:1"))
        # Turning sync back on with "phone" pushes the phone's data to the PC.
        with device(APP_DB), patch.object(peersync, "soon", lambda *a: None):
            st = peersync.set_sync(True, "phone")
            self.assertTrue(st["sync"])
            self.assertEqual(peersync.peer()["take"], "phone")
        sync()
        self.assertEqual(row(PC_DB, "stream:9:1"), (True, 0, 1400, "2026-11-11 20:00:00"))
        self.assertEqual(row(PC_DB, "stream:5:1"), (False, 0, 1420, None))
        self.assertIsNone(row(APP_DB, "stream:5:1"))

    def test_watch_skips_when_sync_is_off(self):
        calls = []
        wake = patch.dict(peersync._watch, {"away": False, "wake": type("W", (), {
            "wait": lambda self_, t=None: (_ for _ in ()).throw(Watch.Stop()),
            "clear": lambda self_: None, "set": lambda self_: None})()})
        with patch.object(peersync, "_call", lambda *a: calls.append(a)), \
                patch.object(peersync, "peer", lambda: {"address": "http://pc:1", "token": "t", "sync": False}), wake:
            with self.assertRaises(Watch.Stop):
                peersync.watch()
        self.assertEqual(calls, [])


class HomeShowsWhatCameOver(unittest.TestCase):
    """An episode played on the other device, of a show this one has neither
    on disk nor linked online, is on Home and in History (Decision 91)."""

    def setUp(self):
        fresh()

    def library(self):
        with device(APP_DB), patch.object(library, "scan_library", lambda: []), \
                patch.object(streaming.anicli, "anicli_path", lambda: "/bin/ani-cli"):
            return library.full_library()

    def test_played_elsewhere_is_on_home(self):
        ep(APP_DB, "stream:777:3", 0, 400, 1400, "2026-11-12 09:00:00")
        ep(APP_DB, "stream:888:1", 1, 0, 0, None)  # a mark, never played: not a show
        with device(APP_DB):
            database.cache_put("release:v1:777", {"media": {
                "id": 777, "title": {"english": "Dandadan"}, "status": "FINISHED", "episodes": 12, "format": "TV",
                "coverImage": {"extraLarge": "https://s4.anilist.co/c.jpg"}}})
        d = self.library()
        show = next(s for s in d["streams"] if s["id"] == "aid:777")
        self.assertTrue(show["stream"]["provisional"])
        self.assertEqual(len(show["seasons"][0]["episodes"]), 12)
        self.assertEqual([e["id"] for e in d["continue"]], ["stream:777:3"])
        self.assertEqual([e["show"] for e in d["history"]], ["Dandadan"])
        self.assertFalse(any(s["id"] == "aid:888" for s in d["streams"]))

    def test_without_anilist_info_it_is_fetched_once(self):
        ep(APP_DB, "stream:999:1", 0, 400, 1400, "2026-11-12 09:00:00")
        asked = []
        with patch.object(streaming, "_fetch_meta_later", asked.append):
            d = self.library()
        self.assertEqual(asked, [999])
        self.assertFalse(any(s["id"] == "aid:999" for s in d["streams"]))

    def test_active_rewatch_without_last_played_is_on_home(self):
        # SPY x FAMILY Cour 2 synced as an active rewatch: all episodes watched=1, last_played=NULL.
        for n in range(1, 14):
            ep(APP_DB, f"stream:142838:{n}", 1, 0, 1440, None)
        with device(APP_DB):
            progress.rewatch_start("aid:142838")
            # An ended rewatch with no last_played must not become a provisional show.
            with database.db() as c:
                c.execute("INSERT INTO rewatches(ref, started_at, done, updated_at)"
                          " VALUES('aid:158927', NULL, '[]', '2026-11-20 10:00:00')")
            database.cache_put("release:v1:142838", {"media": {
                "id": 142838, "title": {"english": "SPY x FAMILY Cour 2"}, "status": "FINISHED", "episodes": 13,
                "format": "TV", "coverImage": {"extraLarge": "https://s4.anilist.co/c2.jpg"}}})
        d = self.library()
        show = next(s for s in d["streams"] if s["id"] == "aid:142838")
        self.assertTrue(show["stream"]["provisional"])
        self.assertEqual(len(show["seasons"][0]["episodes"]), 13)
        self.assertTrue(all(e["watched"] for e in show["seasons"][0]["episodes"]))
        self.assertIn("aid:142838", d["rewatches"])
        self.assertFalse(any(s["id"] == "aid:158927" for s in d["streams"]))

    def test_active_rewatch_without_cached_meta_fetches_once(self):
        with device(APP_DB):
            progress.rewatch_start("aid:142838")
        asked = []
        with patch.object(streaming, "_fetch_meta_later", asked.append):
            d = self.library()
        self.assertEqual(asked, [142838])
        self.assertFalse(any(s["id"] == "aid:142838" for s in d["streams"]))

    def test_link_in_progress_includes_active_rewatches_and_paused_watched_episodes(self):
        resolved = []
        for_me = {
            "10:1": [False, 300.0, 1440.0, "2026-11-20 10:00:00"],  # unwatched in-progress -> link
            "11:2": [True, 600.0, 1440.0, "2026-11-21 10:00:00"],   # watched paused halfway -> link
            "12:3": [True, 1440.0, 1440.0, "2026-11-22 10:00:00"],  # cleanly finished -> skip
            "13:1": [True, 10.0, 1440.0, "2026-11-22 10:00:00"],    # < 1% -> skip
            "14:1": [True, 0.0, 1440.0, "2026-11-22 10:00:00"],     # pos 0 -> skip
            "15:1": [True, 600.0, 1440.0, "2026-11-23 10:00:00"],   # on disk -> skip
        }
        rw_me = {
            "aid:142838": {"started_at": "2026-11-24 10:00:00", "done": [], "updated_at": "2026-11-24 10:00:00"},
            "aid:158927": {"started_at": None, "done": [], "updated_at": "2026-11-24 11:00:00"},  # ended -> skip
            "aid:15": {"started_at": "2026-11-24 12:00:00", "done": [], "updated_at": "2026-11-24 12:00:00"},  # on disk -> skip
        }
        slots = {"15:1": ["disk-file-1"]}
        with device(APP_DB), \
                patch.object(streaming.anicli, "anicli_path", lambda: "/bin/ani-cli"), \
                patch.object(streaming, "stream_resolve_async", resolved.append):
            peersync._link_in_progress(for_me, slots, rw_me)
        self.assertEqual(resolved, [142838, 11, 10])

    def test_use_the_pcs_sync_auto_links_pc_active_rewatch_and_paused_watched(self):
        paired()
        with device(APP_DB), database.db() as c:
            c.execute("UPDATE sync_peer SET take='pc'")
        ep(PC_DB, "stream:142838:1", 1, 0, 1440, None)
        ep(PC_DB, "stream:55:2", 1, 600, 1440, "2026-11-23 20:00:00")
        with device(PC_DB):
            progress.rewatch_start("aid:142838")
        resolved = []
        with patch.object(streaming.anicli, "anicli_path", lambda: "/bin/ani-cli"), \
                patch.object(streaming, "stream_resolve_async", resolved.append):
            sync()
        self.assertEqual(set(resolved), {142838, 55})


class RemoveFromHome(unittest.TestCase):
    """"Remove from Home" travels by AniList id (Decision 99): an online show
    is "aid:<id>" on both, a folder of files holds its entries."""

    def setUp(self):
        fresh()
        paired()

    def hidden(self, path):
        with device(path), database.db() as c:
            return dict(c.execute("SELECT show_id, at FROM continue_hidden").fetchall())

    def hide(self, path, sid, hide=True):
        with device(path):
            library.hide_continue(sid, hide)

    def test_a_removal_on_the_pc_reaches_the_phone_and_back(self):
        self.hide(PC_DB, "aid:5")
        sync()
        self.assertEqual(self.hidden(APP_DB), self.hidden(PC_DB))
        self.hide(APP_DB, "aid:9")
        sync()
        self.assertIn("aid:9", self.hidden(PC_DB))
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})

    def test_an_undo_reaches_the_other_side(self):
        self.hide(APP_DB, "aid:5")
        sync()
        self.hide(APP_DB, "aid:5", False)
        sync()
        self.assertNotIn("aid:5", self.hidden(PC_DB))
        self.hide(PC_DB, "aid:5")  # removed again later: that wins
        with device(PC_DB), database.db() as c:
            c.execute("UPDATE continue_hidden SET at='2099-01-01 00:00:00'")
        sync()
        self.assertIn("aid:5", self.hidden(APP_DB))

    def test_a_folder_on_the_pc_speaks_for_its_entries(self):
        folders = lambda: {"folder-1": {5, 6}} if config.DB == PC_DB else {}
        with patch.object(peersync, "_show_mids", folders):
            self.hide(PC_DB, "folder-1")
            sync()
            self.assertEqual(set(self.hidden(APP_DB)), {"aid:5", "aid:6"})
            self.hide(APP_DB, "aid:5", False)
            self.hide(APP_DB, "aid:6", False)
            sync()
            self.assertEqual(self.hidden(PC_DB), {})
            self.hide(APP_DB, "aid:6")
            with device(APP_DB), database.db() as c:  # later than the Undo
                c.execute("UPDATE continue_hidden SET at='2099-01-01 00:00:00'")
            sync()
            self.assertEqual(set(self.hidden(PC_DB)), {"aid:6", "folder-1"})

    def test_use_the_pcs_replaces_phones_hidden_and_sends_nothing(self):
        with device(APP_DB), database.db() as c:
            c.execute("UPDATE sync_peer SET take='pc'")
        self.hide(APP_DB, "aid:9")
        self.hide(APP_DB, "aid:14")
        with device(APP_DB), database.db() as c:  # hidden BEFORE pairing: still unhidden by "Use the PC's"
            c.execute("UPDATE continue_hidden SET at='2026-11-10 10:00:00' WHERE show_id='aid:14'")
        self.hide(APP_DB, "aid:5", False)  # phone had a newer Undo on aid:5: PC's hide still wins
        self.hide(PC_DB, "aid:5")
        with device(PC_DB), database.db() as c:
            c.execute("UPDATE continue_hidden SET at='2026-11-10 10:00:00' WHERE show_id='aid:5'")
        res = sync()
        self.assertEqual(res["pushed"], 0)
        self.assertEqual(self.hidden(APP_DB), {"aid:5": "2026-11-10 10:00:00"})
        self.assertEqual(self.hidden(PC_DB), {"aid:5": "2026-11-10 10:00:00"})
        # Next ordinary sync sees both sides agree and sends nothing.
        self.assertEqual(sync(), {"pulled": 0, "pushed": 0})
        self.assertEqual(self.hidden(APP_DB), {"aid:5": "2026-11-10 10:00:00"})
        self.assertEqual(self.hidden(PC_DB), {"aid:5": "2026-11-10 10:00:00"})

    def test_an_older_pc_gets_nothing_it_cant_read(self):
        real = peersync.facts_payload
        def old():
            f = real()
            f.pop("home_hidden")
            return f
        self.hide(APP_DB, "aid:9")
        with patch.object(peersync, "facts_payload", old):
            sync()
        self.assertEqual(self.hidden(PC_DB), {})

    def test_a_tie_goes_to_the_undo_and_the_shape_is_checked(self):
        mine = {"hidden": {"5": "2026-11-14 10:00:00"}, "shown": {}}
        theirs = {"hidden": {}, "shown": {"5": "2026-11-14 10:00:00"}}
        self.assertEqual(peersync.merge_hidden(mine, theirs),
                         ({"hidden": {}, "shown": {"5": "2026-11-14 10:00:00"}}, {"hidden": {}, "shown": {}}))
        for bad in ({"hidden": {"aid:5": "x"}}, {"shown": {"5": 3}}, {"hidden": []}, []):
            self.assertIsNotNone(peersync.check_apply({"home_hidden": bad}), bad)
        self.assertIsNone(peersync.check_apply({"home_hidden": {"hidden": {"5": "x"}}}))


class ANewPc(unittest.TestCase):
    """TODO 248: a phone synced with a test copy, then paired with the real
    PC. Its deletes and Remove from Home from before this pairing stay on the
    phone; they never remove anything on the PC."""

    def setUp(self):
        fresh()
        paired()  # paired 2026-11-12 10:00:00
        with device(PC_DB):
            self.pid = playlists.create("Interested", {"ref": "aid:1", "title": "Frieren"})
        sync()
        with device(APP_DB):  # what the old pairing left on the phone
            playlists.delete(playlists.all_playlists()[0]["id"])
            library.hide_continue("aid:5", True)
            with database.db() as c:
                c.execute("UPDATE sync_gone SET ts='2026-11-14 23:41:26'")
                c.execute("UPDATE continue_hidden SET at='2026-11-14 23:39:37'")
                c.execute("UPDATE sync_peer SET paired='2026-11-15 01:15:41', snapshot=NULL")

    def hidden(self, path):
        with device(path), database.db() as c:
            return [r[0] for r in c.execute("SELECT show_id FROM continue_hidden")]

    def test_old_marks_stay_on_the_phone(self):
        for take, expect_app in ((None, ["aid:5"]), ("pc", [])):
            with self.subTest(take=take):
                with device(APP_DB), database.db() as c:
                    c.execute("INSERT OR REPLACE INTO continue_hidden(show_id, at) VALUES('aid:5', '2026-11-14 23:39:37')")
                    c.execute("UPDATE sync_peer SET take=?, snapshot=NULL", (take,))
                sync()
                sync()  # the second, ordinary sync sends nothing old either
                with device(PC_DB):
                    self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Interested"])
                with device(APP_DB):  # the PC's list comes back
                    self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Interested"])
                self.assertEqual(self.hidden(PC_DB), [])
                self.assertEqual(self.hidden(APP_DB), expect_app)

    def test_an_old_delete_on_the_pc_never_takes_the_list_off_the_phone(self):
        """TODO 276: an older app sent the phone's old delete to the PC; the
        list came back after it. The PC's old delete flipped the phone's copy
        off and on, one sync each."""
        with device(PC_DB), database.db() as c:
            c.execute("INSERT INTO sync_gone(kind, key, ts) VALUES('playlist', ?, '2026-11-14 23:41:26')",
                      (c.execute("SELECT uid FROM playlists").fetchone()[0],))
        for _ in range(3):
            sync()
            for path in (PC_DB, APP_DB):
                with device(path):
                    self.assertEqual([p["name"] for p in playlists.all_playlists()], ["Interested"], path.name)

    def test_an_older_pc_removal_never_re_hides_a_show_put_back_here(self):
        """P6-2: the phone's Undo predates this pairing so it doesn't travel,
        but the PC's older removal must not re-hide the show on the phone."""
        with device(PC_DB), database.db() as c:
            c.execute("INSERT INTO continue_hidden(show_id, at) VALUES('aid:77', '2026-11-12 09:00:00')")
        with device(APP_DB), database.db() as c:
            c.execute("INSERT INTO sync_gone(kind, key, ts) VALUES('continue', 'aid:77', '2026-11-14 09:30:00')")
        for _ in range(2):
            sync()
            self.assertNotIn("aid:77", self.hidden(APP_DB))
            self.assertIn("aid:77", self.hidden(PC_DB))

    def test_marks_made_since_pairing_still_travel(self):
        sync()
        with device(APP_DB):
            playlists.delete(playlists.all_playlists()[0]["id"])
            library.hide_continue("aid:9", True)
        sync()
        with device(PC_DB):
            self.assertEqual(playlists.all_playlists(), [])
        self.assertEqual(self.hidden(PC_DB), ["aid:9"])


class Watch(unittest.TestCase):
    """The app's wait on the PC (Decision 99): a new mark syncs at once."""

    class Stop(BaseException):
        pass

    def run_watch(self, answers, paired_=True, away=False):
        calls, soons = [], []

        def call(address, path, token=None, body=None):
            calls.append(path)
            if not answers:
                raise self.Stop()
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return {"mark": a}, None

        wake = patch.dict(peersync._watch, {"away": away, "wake": type("W", (), {
            "wait": lambda self_, t=None: (_ for _ in ()).throw(Watch.Stop()) if away else None,
            "clear": lambda self_: None, "set": lambda self_: None})()})
        with patch.object(peersync, "_call", call), patch.object(peersync, "soon", lambda d=None: soons.append(d)), \
                patch.object(peersync, "peer", lambda: {"address": "http://pc:1", "token": "t"} if paired_ else None), wake:
            with self.assertRaises(self.Stop):
                peersync.watch()
        return calls, soons

    def test_a_new_mark_syncs_and_the_first_one_does_not(self):
        calls, soons = self.run_watch(["b-1", "b-1", "b-2"])
        self.assertEqual(calls, ["/api/sync/wait?since=", "/api/sync/wait?since=b-1", "/api/sync/wait?since=b-1",
                                 "/api/sync/wait?since=b-2"])
        self.assertEqual(soons, [0])

    def test_unreachable_starts_over(self):
        calls, soons = self.run_watch(["b-1", peersync.SyncError("Can't reach the PC."), "b-2"])
        self.assertEqual(calls[2], "/api/sync/wait?since=")  # the next answer is a fresh start
        self.assertEqual(soons, [])

    def test_away_asks_nothing(self):
        calls, _ = self.run_watch(["b-1"], away=True)
        self.assertEqual(calls, [])


class PastTheVpn(unittest.TestCase):
    """In the Android app, sync goes straight over Wi-Fi first (Lan.java), so a
    VPN on the phone doesn't stop it; when the VPN won't allow that, the
    normal way, and a clear reason when that fails too (Decision 91)."""

    def call(self, home, plain, vpn):
        with patch.object(peersync.system, "ANDROID", True), patch.object(peersync, "_home_network", home), \
                patch.object(peersync, "_plain", plain), patch.object(peersync, "_vpn_up", lambda: vpn):
            return peersync._call("http://pc:8788", "/api/sync/facts", "tok")

    def test_over_wifi_first(self):
        seen = []
        got = self.call(lambda url, data, h, timeout: seen.append((h["Cookie"], timeout)) or (200, b'{"version": 1}', ["a=b"]),
                        lambda *a: self.fail("not needed"), True)
        self.assertEqual(got, ({"version": 1}, ["a=b"]))
        self.assertEqual(seen, [("animehub_remote=tok", peersync.TIMEOUT)])

    def test_vpn_refuses_then_the_normal_way(self):
        def refused(*a):
            raise OSError("EPERM")
        self.assertEqual(self.call(refused, lambda *a: (200, b"{}", []), True), ({}, []))

    def test_nothing_gets_through_with_a_vpn_says_so(self):
        def refused(*a):
            raise OSError("EPERM")
        with self.assertRaises(peersync.SyncError) as e:
            self.call(refused, refused, True)
        self.assertEqual(str(e.exception), peersync.VPN_BLOCKS)
        with self.assertRaises(peersync.SyncError) as e:
            self.call(refused, refused, False)
        self.assertIn("Can't reach the PC", str(e.exception))

    def test_errors_read_the_same_both_ways(self):
        with self.assertRaises(peersync.SyncError) as e:
            self.call(lambda *a: (401, b"{}", []), None, False)
        self.assertIn("Pair again", str(e.exception))


class Pairing(unittest.TestCase):
    """Through the phone remote's real Wi-Fi listener (same database here)."""

    def setUp(self):
        database.init_db()
        with database.db() as c:
            c.execute("DELETE FROM sync_peer")
            c.execute("DELETE FROM remote_devices")
            # Another module's playlists and their delete marks would count
            # as pulled on the first "Use the PC's" sync (order-dependent).
            for table in ("sync_gone", "playlist_items", "playlists"):
                c.execute("DELETE FROM " + table)
        with patch.object(config, "REMOTE_PORT", 0):
            self.assertTrue(remote.start(server.RemoteHandler))
        self.addCleanup(remote.stop)
        self.addr = "127.0.0.1:%d" % remote._listener["server"].server_address[1]
        p = patch.object(peersync, "urlopen", urllib.request.urlopen)  # support blocks the network
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.unpair)

    @staticmethod
    def forget_media():
        with database.db() as c:
            c.execute("DELETE FROM media WHERE id=21")

    @staticmethod
    def unpair():
        with database.db() as c:
            c.execute("DELETE FROM sync_peer")

    def test_pair_then_sync(self):
        code = remote.new_code()
        with patch.object(peersync, "soon", lambda *a: None):
            st = peersync.pair(self.addr, " " + code[:3] + "-" + code[3:] + "\n", "pc")
        self.assertTrue(st["paired"])
        self.assertEqual(peersync.peer()["take"], "pc")
        self.assertNotIn("token", st)
        self.assertEqual([d["name"] for d in remote.devices()], ["Android app"])
        self.assertEqual(peersync.sync_once(), {"pulled": 0, "pushed": 0})
        self.assertIsNotNone(peersync.status()["last_ok"])
        self.assertIsNone(peersync.peer()["take"])
        # The app's own pairing route is not for a paired phone to use.
        with self.assertRaises(peersync.SyncError) as e:
            peersync._call("http://" + self.addr, "/api/peer", peersync.peer()["token"], {"op": "forget"})
        self.assertIn("can't change", str(e.exception))

    def test_pair_keep_separate_still_controls_pc(self):
        code = remote.new_code()
        soons = []
        with patch.object(peersync, "soon", soons.append):
            st = peersync.pair(self.addr, code, "none")
        self.assertTrue(st["paired"])
        self.assertFalse(st["sync"])
        self.assertTrue(st["pc"])  # hostname returned by /api/remote/pair even without syncing
        self.assertEqual(soons, [])  # no sync scheduled
        self.assertEqual(peersync.pc_now()["paired"], True)
        with self.assertRaises(peersync.SyncError):
            peersync.sync_once()

    def test_wrong_code_and_a_forgotten_phone(self):
        remote.new_code()
        with self.assertRaises(peersync.SyncError) as e:
            peersync.pair(self.addr, "000000" if remote.code_info()["code"] != "000000" else "111111")
        self.assertIn("Wrong or expired code", str(e.exception))
        with database.db() as c:
            c.execute("INSERT INTO sync_peer(id, address, token) VALUES(1, ?, 'nope')", ("http://" + self.addr,))
        with self.assertRaises(peersync.SyncError) as e:
            peersync.sync_once()
        self.assertIn("Pair again", str(e.exception))
        self.assertIn("Pair again", peersync.status()["error"])

    def test_no_code_never_reaches_the_pc(self):
        for bad in ("", "12345", "1234567", None, "abcdef"):
            with self.assertRaises(peersync.SyncError) as e:
                peersync.pair(self.addr, bad)
            self.assertIn("6-digit code", str(e.exception))

    def test_the_wait_answers_when_the_pc_changes(self):
        """GET /api/sync/wait through the real listener (Decision 99)."""
        code = remote.new_code()
        with patch.object(peersync, "soon", lambda *a: None):
            peersync.pair(self.addr, code)
        tok = peersync.peer()["token"]
        mark = peersync._call("http://" + self.addr, "/api/sync/wait", tok)[0]["mark"]
        threading.Timer(0.3, peersync.touched).start()
        t = time.time()
        got = peersync._call("http://" + self.addr, "/api/sync/wait?since=" + mark, tok)[0]["mark"]
        self.assertNotEqual(got, mark)
        self.assertLess(time.time() - t, 5)  # at once, not after the full wait
        with patch.object(peersync, "WAIT", 0.2):
            self.assertEqual(peersync.wait_payload(got, 0.2), {"mark": got})  # nothing new: the same mark

    def test_the_app_sees_and_steers_what_plays_on_the_pc(self):
        """TODO 263: the app's "playing on the PC" bar, through the real listener."""
        self.assertEqual(peersync.pc_now(), {"now": None, "paired": False})
        self.assertEqual(peersync.pc_control("toggle"), {"error": "Not paired with a PC."})
        self.assertEqual(peersync.pc_play("stream:21:3"), {"error": "Not paired with a PC."})
        code = remote.new_code()
        with patch.object(peersync, "soon", lambda *a: None):
            peersync.pair(self.addr, code)
        with player._active_lock:
            player._active.clear()
        self.addCleanup(player._active.clear)
        peersync._pc["at"] = 0.0
        self.assertEqual(peersync.pc_now(), {"now": None, "paired": True})  # nothing plays
        with database.db() as c:  # the PC knows the show: AniList's pictures go along
            c.execute("INSERT OR REPLACE INTO media(id, data, ts) VALUES(21, ?, 0)", (json.dumps(
                {"id": 21, "coverImage": {"extraLarge": "https://s4.anilist.co/c/21.jpg"}, "bannerImage": "javascript:x"}),))
        self.addCleanup(self.forget_media)
        player._active["stream:21:3"] = {"proc": None, "ep_id": "stream:21:3", "show_title": "One Piece", "label": "E3",
                                         "percent": 40, "sock": "/nowhere", "position": 600.0, "duration": 1440.0}
        peersync._pc["at"] = 0.0
        now = peersync.pc_now()["now"]
        self.assertEqual((now["show"], now["label"], now["slot"], now["position"]), ("One Piece", "E3", "21:3", 600.0))
        self.assertEqual(now["cover"], "https://s4.anilist.co/c/21.jpg")
        self.assertNotIn("banner", now)  # only https links
        self.assertNotIn("vpn", now)  # only what the remote shows
        self.assertEqual(peersync.pc_control("stop_after", True), {"ok": True, "stop_after": True})
        self.assertTrue(player._active["stream:21:3"]["stop_after"])
        self.assertIn("must be true or false", peersync.pc_control("stop_after", "x")["error"])
        # Play on the PC: the phone's episode, found on the PC by its slot.
        started = []
        with patch.object(settings, "site_ok", lambda: True), patch.object(player, "start_play", lambda eid, version=0, from_start=False: started.append((eid, from_start)) or {"ok": True}):
            self.assertEqual(peersync.pc_play("stream:21:4", True), {"ok": True})
            self.assertIn("isn't matched to AniList", peersync.pc_play("12345")["error"])
        self.assertEqual(started, [("stream:21:4", True)])  # nothing of it on the PC: it plays online
        # Play dubbed / subbed from the app's menu: online in that language, file or not.
        streamed = []
        with patch.object(settings, "site_ok", lambda: True), \
                patch.object(streaming, "start_stream", lambda eid, mode=None, from_start=False: streamed.append((eid, mode)) or {"ok": True}):
            self.assertEqual(peersync.pc_play("stream:21:5", False, "dub"), {"ok": True})
        self.assertEqual(streamed, [("stream:21:5", "dub")])
        with database.db() as c:  # the PC went away: nothing plays, quickly
            c.execute("UPDATE sync_peer SET address='http://127.0.0.1:9'")
        peersync._pc["at"] = 0.0
        self.assertEqual(peersync.pc_now(), {"now": None, "paired": True})
        self.assertIn("Can't reach the PC", peersync.pc_control("toggle")["error"])

    def test_play_on_the_pc_asks_about_the_pcs_vpn(self):
        """TODO 274: the app's Play on the PC went online there without a VPN
        and without asking. The PC now asks its own questions first."""
        code = remote.new_code()
        with patch.object(peersync, "soon", lambda *a: None):
            peersync.pair(self.addr, code)
        off = {"active": False, "iface": None, "known": True}
        self.addCleanup(settings.set_automation, "aniskip", False)
        started = []
        with patch.object(settings, "vpn_status", lambda: off), \
                patch.object(peersync, "slot_map", lambda: {"21:3": ["stream:21:3", "f9"]}), \
                patch.object(player, "start_play", lambda eid, version=0, from_start=False: started.append(eid) or {"ok": True}):
            r = peersync.pc_play("stream:21:4")
            self.assertEqual((r["ask"], r["aniskip"], r["vpn"]), ("vpn", False, off))
            self.assertIn("No VPN on the PC", r["error"])  # an app from before the dialog says why
            self.assertEqual(started, [])  # nothing reached the site
            self.assertEqual(peersync.pc_play("stream:21:4", vpn_ok=True), {"ok": True})  # Continue anyway
            self.assertEqual(peersync.pc_play("stream:21:3"), {"ok": True})  # the PC's file needs no VPN
            self.assertEqual(started, ["stream:21:4", "f9"])
            # AniSkip on: one dialog asks both, then each answer travels.
            settings.set_automation("aniskip", True)
            self.assertEqual(peersync.pc_play("stream:21:4")["aniskip"], True)
            self.assertEqual(peersync.pc_play("stream:21:3")["ask"], "aniskip")  # a file asks AniSkip only
            self.assertEqual(peersync.pc_play("stream:21:4", vpn_ok=True, aniskip=False), {"ok": True})
            self.assertFalse(player.aniskip_allowed("stream:21:4"))
            self.assertEqual(peersync.pc_play("stream:21:3", aniskip=True), {"ok": True})
            self.assertTrue(player.aniskip_allowed("f9"))
        self.assertEqual(started, ["stream:21:4", "f9", "stream:21:4", "f9"])

    def test_download_on_the_pc_asks_about_the_pcs_vpn_and_queues(self):
        """TODO 250: paired Android app queues downloads on the PC, respects
        the PC's VPN check, sees PC download progress in /api/peer/now, and
        can cancel/clear PC downloads."""
        self.assertEqual(peersync.pc_download(21, ["1"]), {"error": "Not paired with a PC."})
        self.assertEqual(peersync.pc_download_cancel(1), {"error": "Not paired with a PC."})
        self.assertEqual(peersync.pc_download_clear(), {"error": "Not paired with a PC."})
        code = remote.new_code()
        with patch.object(peersync, "soon", lambda *a: None):
            peersync.pair(self.addr, code)
        off = {"active": False, "iface": None, "known": True}
        on = {"active": True, "iface": "wg0", "known": True}
        queued = []

        def fake_enqueue(mid, eps):
            queued.append((mid, list(eps)))
            return {"ok": True, "queued": len(eps), "dest": "/tmp/fake"}

        with patch.object(settings, "vpn_status", lambda: off), \
                patch.object(downloader, "download_enqueue", fake_enqueue):
            r = peersync.pc_download(21, ["1", "2"])
            self.assertEqual((r["ask"], r["vpn"]), ("vpn", off))
            self.assertIn("No VPN on the PC", r["error"])
            self.assertEqual(queued, [])  # nothing touched the streaming site
            self.assertEqual(peersync.pc_download(21, ["1", "2"], vpn_ok=True),
                             {"ok": True, "queued": 2, "dest": "/tmp/fake"})
            self.assertEqual(queued, [(21, ["1", "2"])])

        with patch.object(settings, "vpn_status", lambda: on), \
                patch.object(downloader, "download_enqueue", fake_enqueue):
            r = peersync.pc_download(21, ["3"])
            self.assertNotIn("ask", r)
            self.assertEqual(r["queued"], 1)
            self.assertEqual(queued[-1], (21, ["3"]))

        # Elias, 2026-12-02: his PC ran master, whose /api/download ignores vpn_ok,
        # and the app downloaded without asking. The app's hub asks the PC's VPN itself.
        real_call = peersync._call

        def older_pc(address, path, token=None, body=None, timeout=peersync.TIMEOUT):
            if path == "/api/download" and body:
                body = {k: v for k, v in body.items() if k != "vpn_ok"}
            return real_call(address, path, token, body, timeout)

        with patch.object(peersync, "_call", older_pc), patch.object(settings, "vpn_status", lambda: off), \
                patch.object(downloader, "download_enqueue", fake_enqueue):
            del queued[:]
            r = peersync.pc_download(21, ["5"])
            self.assertEqual((r.get("ask"), r.get("vpn")), ("vpn", off))
            self.assertEqual(queued, [])
            self.assertEqual(peersync.pc_download(21, ["5"], vpn_ok=True)["queued"], 1)
            real_on = settings.automation_enabled
            with patch.object(settings, "automation_enabled", lambda k: False if k == "vpn_warn" else real_on(k)):
                self.assertEqual(peersync.pc_download(21, ["6"])["queued"], 1)  # the PC's warning is off
            self.assertEqual(queued, [(21, ["5"]), (21, ["6"])])
        with patch.object(peersync, "_call", older_pc), patch.object(downloader, "download_enqueue", fake_enqueue), \
                patch.object(settings, "vpn_status", lambda: {"active": False, "iface": None, "known": False}):
            self.assertEqual(peersync.pc_download(21, ["7"])["queued"], 1)  # a PC that can't tell isn't stopped

        # Active downloads on the PC flow through /api/peer/now (without leaking PC paths),
        # and cancel/clear forward cleanly.
        with downloader._dl_cv:
            downloader._downloads[:] = [
                {"id": 7, "media_id": 21, "token": "3", "mode": "sub", "show": "One Piece",
                 "show_id": "aid:21", "dest": "/secret/pc/path", "status": "queued",
                 "percent": 0, "error": None},
            ]
        self.addCleanup(lambda: downloader._downloads.clear())
        peersync._pc["at"] = 0.0
        snap = peersync.pc_now()
        self.assertEqual(len(snap["downloads"]), 1)
        self.assertEqual((snap["downloads"][0]["id"], snap["downloads"][0]["token"], snap["downloads"][0]["status"]),
                         (7, "3", "queued"))
        self.assertNotIn("dest", snap["downloads"][0])

        self.assertEqual(peersync.pc_download_cancel(7), {"ok": True})
        self.assertEqual(downloader._downloads[0]["status"], "cancelled")
        self.assertEqual(peersync.pc_download_clear(), {"ok": True})
        self.assertEqual(downloader._downloads, [])
        peersync._pc["at"] = 0.0
        self.assertEqual(peersync.pc_now(), {"now": None, "paired": True})

        with database.db() as c:
            c.execute("UPDATE sync_peer SET address='http://127.0.0.1:9'")
        self.assertIn("Can't reach the PC", peersync.pc_download(21, ["4"])["error"])
        peersync.forget()
        self.assertEqual(peersync.pc_now(), {"now": None, "paired": False})

    def test_the_pc_picks_its_file_before_its_online_episode(self):
        with patch.object(peersync, "slot_map", lambda: {"21:3": ["stream:21:3", "f9"], "21:4": ["stream:21:4"]}):
            self.assertEqual(peersync.episode_for_slot("21:3"), "f9")
            self.assertEqual(peersync.episode_for_slot("21:3", online=True), "stream:21:3")  # a Sub/Dub pick
            self.assertEqual(peersync.episode_for_slot("21:4"), "stream:21:4")
            self.assertEqual(peersync.episode_for_slot("21:5"), "stream:21:5")
            for bad in ("21", "0:1", "a:1", None, "21:3:1"):
                self.assertIsNone(peersync.episode_for_slot(bad))

    def test_pc_not_there(self):
        with database.db() as c:
            c.execute("INSERT INTO sync_peer(id, address, token) VALUES(1, 'http://127.0.0.1:9', 'x')")
        with self.assertRaises(peersync.SyncError) as e:
            peersync.sync_once()
        self.assertIn("Can't reach the PC", str(e.exception))

    def test_plain_refuses_redirects_and_caps_response_size(self):
        from http.server import BaseHTTPRequestHandler
        from animehub import system
        captured_cookies = []

        class Target(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                captured_cookies.append(self.headers.get("Cookie"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        target_srv = system.http_server_class()(("127.0.0.1", 0), Target)
        threading.Thread(target=target_srv.serve_forever, daemon=True).start()
        self.addCleanup(target_srv.server_close)
        self.addCleanup(target_srv.shutdown)
        target_url = f"http://127.0.0.1:{target_srv.server_address[1]}/steal"

        class Redirector(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("Location", target_url)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/huge":
                    body = b"x" * 2048
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

        redir_srv = system.http_server_class()(("127.0.0.1", 0), Redirector)
        threading.Thread(target=redir_srv.serve_forever, daemon=True).start()
        self.addCleanup(redir_srv.server_close)
        self.addCleanup(redir_srv.shutdown)
        base = f"http://127.0.0.1:{redir_srv.server_address[1]}"

        with self.assertRaises(OSError):
            peersync._plain(base + "/redir", None, {"Cookie": "animehub_remote=secret-token"})
        self.assertEqual(captured_cookies, [])

        with patch.object(peersync, "MAX_SYNC_BYTES", 512):
            with self.assertRaises(OSError):
                peersync._plain(base + "/huge", None, {})


class SyncValidationAndRaces(unittest.TestCase):
    def setUp(self):
        fresh()
        paired()

    def test_rogue_facts_payload_is_rejected(self):
        base = {"version": peersync.VERSION, "name": "pc", "episodes": {}, "every_slot": True,
                "playlists": {"lists": {}, "gone": {}}, "curation": {}}
        bad_payloads = [
            {**base, "episodes": {"bad-slot": [True, 0.0, 100.0, None]}},
            {**base, "episodes": {"5:1": [True, -5.0, 100.0, None]}},
            {**base, "playlists": {"lists": {"not-a-uid": {"name": "x", "changed": "", "items": []}}, "gone": {}}},
            {**base, "playlists": {"lists": {"0123456789abcdef": {"name": "x", "changed": "2026-11-12 10:00:00",
                                                                   "items": [{"ref": "sid:local", "title": "x"}]}}, "gone": {}}},
            {**base, "curation": {"sid:local": {"updated_at": "2026-11-12 10:00:00", "status": "CURRENT"}}},
        ]
        for payload in bad_payloads:
            with device(APP_DB), patch.object(peersync, "_call", lambda *a, _p=payload: (_p, [])):
                with self.assertRaises(peersync.SyncError):
                    peersync.sync_once()
        with device(APP_DB), database.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM curation").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM playlists").fetchone()[0], 0)

    def test_forget_during_inflight_sync_aborts_local_writes(self):
        ep(PC_DB, "stream:5:1", 1, 0, 1420, "2026-11-10 20:00:00")

        def racing_call(address, path, token=None, body=None):
            res = fake_call(address, path, token, body)
            if path == "/api/sync/facts":
                with device(APP_DB):
                    peersync.forget()
            return res

        with device(APP_DB), patch.object(peersync, "_call", racing_call):
            out = peersync.sync_once()
        self.assertEqual(out, {"pulled": 0, "pushed": 0})
        self.assertIsNone(row(APP_DB, "stream:5:1"))
        with device(APP_DB):
            self.assertIsNone(peersync.peer())

    def test_set_sync_off_during_inflight_apply_aborts_local_writes(self):
        ep(PC_DB, "stream:5:1", 1, 0, 1420, "2026-11-10 20:00:00")
        ep(APP_DB, "stream:9:1", 1, 0, 1400, "2026-11-11 08:00:00")

        def racing_call(address, path, token=None, body=None):
            res = fake_call(address, path, token, body)
            if path == "/api/sync/apply":
                with device(APP_DB):
                    peersync.set_sync(False)
            return res

        with device(APP_DB), patch.object(peersync, "_call", racing_call):
            out = peersync.sync_once()
        self.assertEqual(out, {"pulled": 0, "pushed": 0})
        self.assertIsNone(row(APP_DB, "stream:5:1"))
        with device(APP_DB):
            self.assertFalse(peersync.peer()["sync"])
            self.assertIsNone(peersync.peer()["snapshot"])


class ReviewFixes(unittest.TestCase):
    """L15: strict keys, the slot cache, the PC poll's lock, the watch's wakes."""

    class Stop(BaseException):
        pass

    def test_keys_with_a_trailing_newline_are_refused(self):
        for rx, good in ((peersync.AID_RE, "aid:5"), (peersync.SLOT_RE, "5:1"), (peersync.UID_RE, "0123456789abcdef")):
            self.assertTrue(rx.match(good))
            self.assertIsNone(rx.match(good + "\n"), rx.pattern)
        self.assertTrue(peersync.check_hidden({"hidden": {"5\n": "2026-01-01"}, "shown": {}}))
        self.assertFalse(peersync.check_hidden({"hidden": {"5": "2026-01-01"}, "shown": {}}))
        self.assertIsNotNone(peersync.check_apply({"episodes": {"5:1\n": [peersync.EMPTY, peersync.EMPTY]}}))
        self.assertIsNotNone(peersync.check_apply({"drop_curation": ["aid:5\n"]}))

    def test_slots_are_asked_again_after_a_while(self):
        peersync.forget_slots()
        self.addCleanup(peersync.forget_slots)
        with patch.object(peersync, "_stream_slot", side_effect=["5:1", "6:1"]) as ask:
            self.assertEqual(peersync.slot_of("stream:5:1"), "5:1")
            self.assertEqual(peersync.slot_of("stream:5:1"), "5:1")  # remembered
            self.assertEqual(ask.call_count, 1)
            with patch.object(peersync.time, "time", return_value=time.time() + peersync.SLOT_TTL + 1):
                self.assertEqual(peersync.slot_of("stream:5:1"), "6:1")  # a new match
        self.assertEqual(ask.call_count, 2)

    def test_the_pc_poll_holds_no_lock_while_it_asks(self):
        held = []

        def call(address, path, token=None, body=None, timeout=None):
            held.append(peersync._pc_lock.locked())
            return {"playing": False}, None
        with patch.object(peersync, "peer", return_value={"address": "http://pc:1", "token": "t"}), \
                patch.object(peersync, "_call", call):
            peersync._pc_stale()
            self.assertEqual(peersync.pc_now(), {"now": None, "paired": True})
            peersync.pc_now()  # within the second: the same answer, not asked again
        self.assertEqual(held, [False])

    def test_a_button_during_the_poll_keeps_the_answer_stale(self):
        def call(address, path, token=None, body=None, timeout=None):
            peersync._pc_stale()  # pc_control, while the PC is being asked
            return {"playing": False}, None
        with patch.object(peersync, "peer", return_value={"address": "http://pc:1", "token": "t"}), \
                patch.object(peersync, "_call", call):
            peersync._pc_stale()
            peersync.pc_now()
        self.assertEqual(peersync._pc["at"], 0.0)

    def test_going_away_during_a_wait_syncs_nothing(self):
        soons = []
        answers = ["b-1", "b-2"]

        def call(address, path, token=None, body=None):
            if not answers:
                raise self.Stop()
            a = answers.pop(0)
            if a == "b-2":
                peersync._watch["away"] = True  # the page went to the back meanwhile
            return {"mark": a}, None

        class Wake:
            def wait(self, t=None):
                raise ReviewFixes.Stop()

            def clear(self):
                pass

            def set(self):
                pass
        with patch.dict(peersync._watch, {"away": False, "wake": Wake()}), \
                patch.object(peersync, "_call", call), patch.object(peersync, "soon", lambda d=None: soons.append(d)), \
                patch.object(peersync, "peer", lambda: {"address": "http://pc:1", "token": "t"}):
            with self.assertRaises(self.Stop):
                peersync.watch()
        self.assertEqual(soons, [])

    def test_a_wake_that_comes_after_a_timeout_is_kept(self):
        ev = threading.Event()
        peersync._nap(ev, 0.01)  # timed out
        ev.set()
        peersync._nap(ev, 0.01)  # fired: consumed
        self.assertFalse(ev.is_set())
        with patch.object(ev, "wait", side_effect=lambda t: ev.set() or False):
            peersync._nap(ev, 0.01)  # set just as the wait timed out
        self.assertTrue(ev.is_set(), "the set() is not lost")

    def test_a_playlist_deleted_during_sync_is_not_resurrected(self):
        """Audit catch on P6-5: newer_only must respect a local sync_gone tombstone."""
        fresh()
        with device(PC_DB):
            pid = playlists.create("Tmp", {"ref": "aid:1", "title": "Frieren"})
            with database.db() as c:
                uid = c.execute("SELECT uid FROM playlists WHERE id=?", (pid,)).fetchone()[0]
            playlists.delete(pid)
            with database.db() as c:
                c.execute("UPDATE sync_gone SET ts='2026-12-20 12:00:00' WHERE kind='playlist' AND key=?", (uid,))
            peersync.apply_playlists(
                {uid: {"name": "Tmp", "color": None, "icon": None, "note": None, "pos": 0, "pinned": 0,
                       "changed": "2026-12-20 11:00:00", "items": [{"ref": "aid:1", "title": "Frieren"}]}},
                {},
                newer_only=True,
            )
            self.assertEqual(playlists.all_playlists(), [])


if __name__ == "__main__":
    unittest.main()
