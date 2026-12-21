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

    def test_first_run_only_seeds_baseline_and_marks_nothing(self):
        """D1-delta-1: first catch-up run for an account seeds the high-water
        baseline without marking pre-existing/declined remote progress."""
        scan = [_show(watched=(1,))]
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=5)]), 0)
        self.assertEqual(self._watched_ids(), set())
        # Same progress still marks nothing; future advance (5 -> 6) marks only 6.
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=5)]), 0)
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=6)]), 1)
        self.assertEqual(self._watched_ids(), {"s1-ep6"})

    def test_marks_ahead_episodes_and_clears_position_without_outbox(self):
        with database.db() as c:
            c.execute("INSERT INTO episodes(id, watched, position, duration) VALUES('s1-ep1', 1, 0, 1400)")
            c.execute("INSERT INTO episodes(id, watched, position, duration) VALUES('s1-ep2', 0, 420, 1400)")
        scan = [_show(watched=(1,))]
        # Seed baseline at 1, then advance remotely to 4.
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=1)]), 0)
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
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=1)]), 0)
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
        scan = [_show(watched=(1,))]
        self.assertEqual(self._run_catch_up(scan, [_entry(progress_n=1)]), 0)  # seed baseline
        settings.set_automation("auto_catch_up", False)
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
        # Seed baseline at 2 so the refresh to 5 represents a new watch.
        self.assertEqual(self._run_catch_up([_show(watched=(1, 2))], [_entry(progress_n=2)]), 0)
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

    def test_lists_read_before_an_account_switch_catch_nothing_up(self):
        """D1-delta-5: another login while the read ran; its lists belong
        to the old account, not the one catch-up keys its marks under."""
        tok = {"access_token": "tok", "expires_at": None, "user_id": 42, "user_name": "Elias"}

        def read():
            tok["user_id"] = 99  # reconnected as someone else meanwhile
            return _remote([_entry(progress_n=5)])
        with mock.patch.object(anilist, "load_token", lambda: tok), \
             mock.patch.object(anilist, "_anilist_lists", side_effect=read), \
             mock.patch.object(library, "scan_library", return_value=[_show(watched=(1, 2))]), \
             mock.patch.object(library, "merge_db", lambda sc: None):
            anilist.anilist_user_data(force=True)
        self.assertEqual(self._watched_ids(), set())

    def test_anilist_lists_never_catch_up_under_mal(self):
        """D1-delta-5: AniList's lists, handed over after "Lists from" went
        to MyAnimeList, aren't MAL's progress."""
        with mock.patch.object(anilist, "service", return_value="mal"), \
             mock.patch.object(anilist, "account_id", return_value="mal:7"):
            self.assertEqual(self._run_catch_up([_show(watched=(1, 2))], [_entry(progress_n=5)]), 0)
        self.assertEqual(self._watched_ids(), set())

    def test_own_push_advances_catch_up_mark_so_local_unwatch_stays(self):
        """S2-sync-1: a confirmed save from this device advances catch_up_seen,
        so unwatching right after isn't re-ticked as 'watched elsewhere'."""
        self._run_catch_up([_show(watched=range(1, 10))], [_entry(progress_n=9)])
        # This device pushes progress 12 (confirmed save -> list_cache_apply).
        anilist.list_cache_apply(11061, {"entry": {"status": "CURRENT", "progress": 12}})
        # User notices the mis-click and keeps only 1-9 watched locally.
        with database.db() as c:
            c.executemany("INSERT INTO episodes(id,watched) VALUES(?,1) ON CONFLICT(id) DO UPDATE SET watched=1",
                          [(f"s1-ep{i}",) for i in range(1, 10)])
        n = self._run_catch_up([_show(watched=range(1, 10))], [_entry(progress_n=12)])
        self.assertEqual(n, 0)
        self.assertEqual(self._watched_ids(), {f"s1-ep{i}" for i in range(1, 10)})

    def test_rewatch_finished_elsewhere_closes_local_run(self):
        """S2-sync-4: REPEATING -> COMPLETED on AniList ends the active local rewatch run."""
        allw = range(1, 13)
        self._run_catch_up([_show(watched=allw)], [_entry(status="COMPLETED", progress_n=12)])
        progress.rewatch_start("aid:11061")
        self._run_catch_up([_show(watched=allw)], [_entry(status="REPEATING", progress_n=3)])
        self.assertIsNotNone(progress.rewatch_get("aid:11061"))
        self._run_catch_up([_show(watched=allw)], [_entry(status="COMPLETED", progress_n=12)])
        self.assertIsNone(progress.rewatch_get("aid:11061"))

    def test_auto_track_verifies_against_fresh_list_so_stale_cache_cannot_lower(self):
        """S2-sync-5: _track queues a verify row and flush re-reads a cache >60 s old."""
        stale = {**_remote([_entry(progress_n=5)]), "_ts": time.time() - 720, "_account_id": 42}
        config.ANILIST_CACHE.write_text(json.dumps(stale), encoding="utf-8")
        with mock.patch.object(settings, "automation_enabled", return_value=True):
            progress._track(_show(watched=range(1, 7)), only={"s1-ep6"})
        with database.db() as c:
            rows = [json.loads(p) for (p,) in c.execute("SELECT payload FROM outbox")]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].get("verify"))
        # Another device already raised AniList to 8; flush refreshes and drops 6.
        fresh = _remote([_entry(progress_n=8)])
        saves = []
        with mock.patch.object(anilist, "anilist_user_data", return_value=fresh) as fetch, \
             mock.patch.object(anilist, "anilist_entry_save", side_effect=lambda *a: saves.append(a)):
            sync.outbox_flush()
        fetch.assert_called_once()
        self.assertEqual(saves, [])
        self.assertEqual(sync.outbox_count(), 0)

    def test_public_only_fallback_does_not_overwrite_cache_or_auto_add(self):
        """S2-sync-3: a 401-refused token falling back to public read keeps the
        authenticated cache intact and never auto-adds 'unlisted' private shows."""
        good = {**_remote([_entry(mid=999, status="COMPLETED", progress_n=12)]),
                "_ts": time.time() - 10, "_account_id": 42}
        config.ANILIST_CACHE.write_text(json.dumps(good), encoding="utf-8")
        pub_resp = {"data": {"User": {"name": "Elias", "statistics": {"anime": {
            "episodesWatched": 0, "minutesWatched": 0, "meanScore": 0, "count": 0}},
            "mediaListOptions": {"scoreFormat": "POINT_10"}, "favourites": {"anime": {"nodes": []}}},
            "MediaListCollection": {"lists": []}}}
        def req(payload, token=None):
            if token:
                raise urllib.error.HTTPError("https://graphql.anilist.co", 401, "Unauthorized", {}, None)
            return pub_resp
        with mock.patch.object(anilist, "anilist_request", side_effect=req):
            out = anilist.anilist_user_data(force=True)
        self.assertTrue(out.get("public_only"))
        # Authenticated cache on disk was not replaced by the empty public read.
        self.assertEqual([e["id"] for e in anilist.anilist_cache_read()["entries"]], [999])
        # Even if only a public_only cache exists, _track never auto-adds private entries.
        with mock.patch.object(anilist, "anilist_cache_read", return_value=out), \
             mock.patch.object(settings, "automation_enabled", return_value=True):
            self.assertIsNone(progress._track(_show(aid=999, watched=(1,)), only={"s1-ep1"}))
        self.assertEqual(sync.outbox_count(), 0)

    def test_direct_save_lock_serializes_in_flight_flush(self):
        """S2-sync-2: a direct editor save waits for / beats an in-flight outbox row
        for the same media instead of letting the older queued row land last."""
        sync.outbox_enqueue(11061, patch={"progress": 10}, account=42, wake=False)
        order, entered, release = [], threading.Event(), threading.Event()
        def slow_save(mid, patch):
            order.append(("start", patch["progress"]))
            if patch["progress"] == 10:
                entered.set()
                release.wait(2)
            order.append(("end", patch["progress"]))
            return {"entry": {"status": "CURRENT", "progress": patch["progress"]}}
        with mock.patch.object(anilist, "anilist_entry_save", side_effect=slow_save):
            t = threading.Thread(target=sync.outbox_flush)
            t.start()
            self.assertTrue(entered.wait(2))
            def direct():
                with sync.media_save_lock(11061):
                    anilist.anilist_entry_save(11061, {"progress": 5})
                    sync.outbox_trim_saved(11061, {"progress"}, 42, 5)
            t2 = threading.Thread(target=direct)
            t2.start()
            time.sleep(0.05)
            release.set()
            t.join(2)
            t2.join(2)
        self.assertEqual(order, [("start", 10), ("end", 10), ("start", 5), ("end", 5)])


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
        # Seed baseline at 1 so advancing to 4 catches up episodes 2..4.
        with mock.patch.object(library, "scan_library", return_value=[_show(watched=(1,))]), \
             mock.patch.object(library, "merge_db", lambda sc: None):
            sync.auto_catch_up(_remote([_entry(progress_n=1)]))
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
        self.assertIn("NETWORK_TYPE_ANY", job_java)
        self.assertIn("unmeteredHome()", job_java)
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
