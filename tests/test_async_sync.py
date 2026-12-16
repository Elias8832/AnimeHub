"""Async PC ↔ phone sync improvements (TODO 321, Decision 121):
1. Immediate AniList/MAL list refresh on start/return/manual click +
   auto-catch-up of newly finished episodes with a per-account high-water mark.
2. Android JobScheduler periodic Wi-Fi background sync (SyncJobService) +
   peer_bg_sync toggle."""

import importlib.util
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests import support
from animehub import (
    android, anicli, anilist, database, library, mapping, peersync, progress,
    server, settings, streaming, sync, system,
)
from animehub.config import config


def _show(sid="s1", aid=11061, n_eps=12, watched=(), title="Test Show"):
    seasons = [{"key": 1, "season": 1, "label": "Season 1",
                "episodes": [{"id": f"{sid}-ep{i}", "number": i, "watched": i in watched}
                             for i in range(1, n_eps + 1)]}]
    s = {"id": sid, "title": title, "collection": None, "kind": "show",
         "meta": {"anilist_id": aid}, "seasons": seasons}
    mapping.attach_releases([s])
    return s


def _entry(mid=11061, status="CURRENT", progress_n=5, eps=12):
    return {"id": mid, "title": f"Show {mid}", "status": status,
            "progress": progress_n, "score": 0, "episodes": eps,
            "popularity": 1000, "format": "TV", "year": 2024,
            "airing": "FINISHED", "updated": 1700000000, "poster": None}


def _remote(entries):
    return {"user": {"name": "Elias"}, "score_format": "POINT_10",
            "entries": entries, "favourites": []}


class AutoCatchUpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(config, "DB", root / "hub.db"),
            mock.patch.object(config, "LIBRARY", root / "lib"),
            mock.patch.object(config, "ANILIST_CACHE", root / "anilist_cache.json"),
            mock.patch.object(anilist, "load_token",
                              lambda: {"access_token": "tok", "expires_at": None,
                                       "user_id": 42, "user_name": "Elias"}),
            mock.patch.object(anicli, "anicli_path", return_value=None),
        ]
        for p in self.patches:
            p.start()
        database.init_db()
        anilist._stamps.clear()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _watched_ids(self):
        with database.db() as c:
            return {r[0] for r in c.execute("SELECT id FROM episodes WHERE watched=1")}

    def _run_catch_up(self, scan, entries):
        with mock.patch.object(library, "scan_library", return_value=scan), \
             mock.patch.object(library, "merge_db", lambda sc: None):
            return sync.auto_catch_up(_remote(entries))

    def test_marks_ahead_episodes_and_clears_position_without_outbox(self):
        with database.db() as c:
            c.execute("INSERT INTO episodes(id, watched, position, duration) VALUES('s1-ep1', 1, 0, 1400)")
            c.execute("INSERT INTO episodes(id, watched, position, duration) VALUES('s1-ep2', 0, 420, 1400)")
        scan = [_show(watched=(1,))]
        n = self._run_catch_up(scan, [_entry(progress_n=4)])
        self.assertEqual(n, 3)
        self.assertEqual(self._watched_ids(), {"s1-ep1", "s1-ep2", "s1-ep3", "s1-ep4"})
        with database.db() as c:
            pos = c.execute("SELECT position FROM episodes WHERE id='s1-ep2'").fetchone()[0]
            outbox_n = c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        self.assertEqual(pos, 0)
        self.assertEqual(outbox_n, 0)

    def test_respects_intentional_local_unwatch_and_future_advances(self):
        scan = [_show(watched=(1,))]
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=5)]), 4)
        # User intentionally un-watches EP 4 locally while AniList still says 5.
        with database.db() as c:
            c.execute("UPDATE episodes SET watched=0 WHERE id='s1-ep4'")
        scan2 = [_show(watched=(1, 2, 3, 5))]
        # Repeated refresh at progress=5 must NOT re-mark EP 4.
        self.assertEqual(self._run_catch_up(scan2, [_entry(progress_n=5)]), 0)
        self.assertNotIn("s1-ep4", self._watched_ids())
        # Finishing EP 6 on another device marks only EP 6, keeping EP 4 unwatched.
        self.assertEqual(self._run_catch_up(scan2, [_entry(progress_n=6)]), 1)
        self.assertIn("s1-ep6", self._watched_ids())
        self.assertNotIn("s1-ep4", self._watched_ids())

    def test_skips_while_reconcile_pending_and_respects_dismiss(self):
        sync.reconcile_mark_pending(42)
        scan = [_show(watched=())]
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=5)]), 0)
        self.assertEqual(self._watched_ids(), set())
        # Dismissing the connect dialog seeds seen=5 so declined old marks stay off.
        with mock.patch.object(library, "scan_library", return_value=scan), \
             mock.patch.object(library, "merge_db", lambda sc: None), \
             mock.patch.object(anilist, "anilist_cache_stale", return_value=_remote([_entry(progress_n=5)])):
            sync.reconcile_clear(seed=True)
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=5)]), 0)
        self.assertEqual(self._watched_ids(), set())
        # Next episode watched on PC (progress 5 -> 6) catches up automatically.
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=6)]), 1)
        self.assertEqual(self._watched_ids(), {"s1-ep6"})

    def test_toggle_off_skips_and_re_enabling_catches_up(self):
        settings.set_automation("auto_catch_up", False)
        scan = [_show(watched=(1,))]
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=4)]), 0)
        self.assertEqual(self._watched_ids(), set())
        settings.set_automation("auto_catch_up", True)
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=4)]), 3)
        self.assertEqual(self._watched_ids(), {"s1-ep2", "s1-ep3", "s1-ep4"})

    def test_active_rewatch_advances_done_when_remote_repeating(self):
        progress.rewatch_start("aid:11061")
        scan = [_show(watched=tuple(range(1, 13)))]
        # Non-REPEATING remote status leaves local rewatch untouched.
        self.assertEqual(self._run_catch_up(scan, [_entry(status="COMPLETED", progress_n=12)]), 0)
        self.assertEqual(progress.rewatch_get("aid:11061")["done"], [])
        # REPEATING at progress=3 marks rewatch done [1, 2, 3].
        self.assertEqual(self._run_catch_up(scan, [_entry(status="REPEATING", progress_n=3)]), 3)
        self.assertEqual(progress.rewatch_get("aid:11061")["done"], [1, 2, 3])
        # Advancing to 4 adds only 4.
        self.assertEqual(self._run_catch_up(scan, [_entry(status="REPEATING", progress_n=4)]), 1)
        self.assertEqual(progress.rewatch_get("aid:11061")["done"], [1, 2, 3, 4])

    def test_max_age_controls_cache_freshness(self):
        # Write a cache stamped 90 seconds ago.
        payload = {**_remote([_entry(progress_n=2)]), "_ts": time.time() - 90, "_account_id": 42}
        config.ANILIST_CACHE.write_text(json.dumps(payload), encoding="utf-8")
        # Default 600s treats it as fresh without calling network.
        with mock.patch.object(anilist, "_anilist_lists", side_effect=AssertionError("should use cache")):
            got = anilist.anilist_user_data()
        self.assertEqual(got["entries"][0]["progress"], 2)
        # max_age=30 refreshes from network and triggers auto_catch_up.
        fresh = _remote([_entry(progress_n=5)])
        with mock.patch.object(anilist, "_anilist_lists", return_value=fresh), \
             mock.patch.object(library, "scan_library", return_value=[_show(watched=(1, 2))]), \
             mock.patch.object(library, "merge_db", lambda sc: None):
            got2 = anilist.anilist_user_data(max_age=30)
        self.assertEqual(got2["entries"][0]["progress"], 5)
        self.assertEqual(self._watched_ids(), {"s1-ep3", "s1-ep4", "s1-ep5"})


class RefreshRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(config, "DB", root / "hub.db"),
            mock.patch.object(config, "LIBRARY", root / "lib"),
            mock.patch.object(config, "ANILIST_CACHE", root / "anilist_cache.json"),
            mock.patch.object(anilist, "load_token",
                              lambda: {"access_token": "tok", "expires_at": None,
                                       "user_id": 42, "user_name": "Elias"}),
            mock.patch.object(anicli, "anicli_path", return_value=None),
        ]
        for p in self.patches:
            p.start()
        database.init_db()
        anilist._stamps.clear()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def post(self, path, body):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Host": f"127.0.0.1:{config.PORT}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_force_refresh_fetches_and_reports_caught_up(self):
        fresh = _remote([_entry(progress_n=4)])
        with mock.patch.object(anilist, "_anilist_lists", return_value=fresh), \
             mock.patch.object(library, "scan_library", return_value=[_show(watched=(1,))]), \
             mock.patch.object(library, "merge_db", lambda sc: None):
            code, res = self.post("/api/anilist/refresh", {"force": True})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["caught_up"], 3)
        self.assertIsNotNone(res["stamp"])

    def test_non_boolean_force_rejected(self):
        code, res = self.post("/api/anilist/refresh", {"force": "yes"})
        self.assertEqual(code, 400)
        self.assertIn("boolean", res["error"])

    def test_disconnected_force_refresh_returns_400(self):
        with mock.patch.object(anilist, "load_token", return_value=None):
            code, res = self.post("/api/anilist/refresh", {"force": True})
            self.assertEqual(code, 400)
            code2, res2 = self.post("/api/anilist/refresh", {"force": False})
            self.assertEqual(code2, 200)
            self.assertTrue(res2.get("skipped"))

    def test_settings_accepts_auto_catch_up_and_peer_bg_sync(self):
        code, res = self.post("/api/settings", {"auto_catch_up": False, "peer_bg_sync": False})
        self.assertEqual(code, 200)
        self.assertFalse(res["auto_catch_up"])
        self.assertFalse(res["peer_bg_sync"])


class AndroidBgSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(config, "DB", root / "hub.db"),
            mock.patch.object(config, "LIBRARY", root / "lib"),
            mock.patch.object(system, "ANDROID", True),
        ]
        for p in self.patches:
            p.start()
        database.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_bg_schedule_follows_pairing_sync_and_toggle(self):
        calls = []
        with mock.patch.object(android, "update_bg_sync", side_effect=lambda on: calls.append(on)):
            peersync.refresh_bg_schedule()
            self.assertEqual(calls[-1], False)

            with database.db() as c:
                c.execute("INSERT INTO sync_peer(id, address, token, pc, paired, sync) VALUES(1, 'http://192.168.1.2:8789', 't', 'PC', '2026-12-16 00:00:00', 1)")
            peersync.refresh_bg_schedule()
            self.assertEqual(calls[-1], True)

            settings.set_automation("peer_bg_sync", False)
            peersync.refresh_bg_schedule()
            self.assertEqual(calls[-1], False)

            settings.set_automation("peer_bg_sync", True)
            peersync.set_sync(False)
            self.assertEqual(calls[-1], False)

            peersync.set_sync(True, "combine")
            self.assertEqual(calls[-1], True)

            peersync.forget()
            self.assertEqual(calls[-1], False)

    def test_background_sync_skips_termux_autolink(self):
        with database.db() as c:
            c.execute("INSERT INTO sync_peer(id, address, token, pc, paired, sync) VALUES(1, 'http://192.168.1.2:8789', 't', 'PC', '2026-12-16 00:00:00', 1)")
        facts = {"version": peersync.VERSION, "name": "PC",
                 "episodes": {"11061:2": [False, 320.0, 1400.0, "2026-12-16 17:00:00"]},
                 "every_slot": True, "playlists": {"lists": {}, "gone": {}},
                 "curation": {}, "home_hidden": {"hidden": {}, "shown": {}}, "rewatches": {}}
        with mock.patch.object(peersync, "_call", side_effect=[(facts, []), ({"applied": []}, [])]), \
             mock.patch.object(peersync, "_link_in_progress") as link:
            res = peersync.sync_once(background=True)
        self.assertEqual(res["pulled"], 1)
        link.assert_not_called()

    def test_android_manifest_and_job_service_contract(self):
        manifest = (support.ROOT / "android/app/src/main/AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertIn("android.permission.RECEIVE_BOOT_COMPLETED", manifest)
        self.assertIn(".SyncJobService", manifest)
        self.assertIn("android.permission.BIND_JOB_SERVICE", manifest)
        job_java = (support.ROOT / "android/app/src/main/java/io/github/elias8832/animehub/SyncJobService.java").read_text(encoding="utf-8")
        self.assertIn("NETWORK_TYPE_UNMETERED", job_java)
        self.assertIn("NetCheck.ctx = app;", job_java)
        self.assertIn('callAttr("sync_once"', job_java)
        self.assertIn("jobFinished(params, false);", job_java)

    def test_ui_wires_refresh_catch_up_bg_sync_and_pc_nudge(self):
        app = (support.ROOT / "web/app.js").read_text(encoding="utf-8")
        self.assertIn("Catch up watched episodes", app)
        self.assertIn("auto_catch_up", app)
        self.assertIn("Refresh lists", app)
        self.assertIn("/api/anilist/refresh", app)
        self.assertIn("Background sync on Wi-Fi", app)
        self.assertIn("peer_bg_sync", app)
        self.assertIn("System settings", app)

    def test_animehub_start_sync_once_entrypoint(self):
        spec = importlib.util.spec_from_file_location(
            "animehub_start_test",
            support.ROOT / "android/app/src/main/python/animehub_start.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._env_ready = True  # keep test XDG paths untouched
        with database.db() as c:
            c.execute("INSERT INTO sync_peer(id, address, token, pc, paired, sync) VALUES(1, 'http://192.168.1.2:8789', 't', 'PC', '2026-12-16 00:00:00', 1)")
        with mock.patch.object(peersync, "sync_once", return_value={"pulled": 0, "pushed": 0}) as so:
            self.assertTrue(mod.sync_once(str(support.ROOT), self.tmp.name))
        so.assert_called_once_with(background=True)


if __name__ == "__main__":
    unittest.main()
