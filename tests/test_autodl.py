"""New episodes that download themselves (autodl.py, Decision 133). ani-cli,
AniList and the download itself are stand-ins: only the decisions are real."""

import datetime
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tests import support
from animehub import anicli, autodl, database, downloader, notify, server, settings, streaming, system
from animehub.config import apply_config, config, CONFIG
from tests.test_real_tools import STAND_IN, wait_for

MID = 900010
T0 = 1_700_000_000.0
HOUR = 3600


class Base(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.mkdtemp(dir=support.TMP))
        self.lib = base / "library"
        self.lib.mkdir()
        self.addCleanup(apply_config, dict(CONFIG))
        apply_config(dict(CONFIG, library_root=self.lib, data_dir=base / "data"))
        for d in (config.DATA, config.CACHE, config.POSTERS, config.EPIMGS):
            d.mkdir(parents=True, exist_ok=True)
        database.init_db()
        self.media = {"id": MID, "status": "RELEASING", "episodes": 24, "title": {"english": "Test Show"},
                      "nextAiringEpisode": {"episode": 12, "airingAt": T0 + 1e9}}
        self.listed = [str(n) for n in range(1, 12)]
        self.mode, self.vpn, self.progress = "sub", True, 11
        self.asked, self.queued, self.linked = 0, [], True
        for p in (patch.object(streaming, "release_meta", side_effect=lambda mid, max_age=0: self.media),
                  patch.object(streaming, "stream_autolink", side_effect=self.autolink),
                  patch.object(streaming, "stream_link_get", side_effect=lambda mid: self.link() if self.linked else None),
                  patch.object(streaming, "stream_refresh", side_effect=self.refresh),
                  patch.object(settings, "site_ok", side_effect=lambda: self.vpn),
                  patch.object(anicli, "anicli_path", return_value="/usr/bin/ani-cli"),
                  patch.object(autodl, "_entry_progress", side_effect=lambda mid: self.progress),
                  patch.object(autodl, "_free_space", side_effect=lambda: self.free),
                  patch.object(system, "ANDROID", False)):
            p.start()
            self.addCleanup(p.stop)
        self.free = 100 * 1024 ** 3
        self.clear()
        self.addCleanup(self.clear)

    def clear(self):
        autodl._state.clear()
        autodl._again.clear()
        with downloader._dl_cv:
            downloader._downloads.clear()

    def link(self):
        return {"media_id": MID, "query": "test", "title": "Test Show", "idx": 1, "mode": self.mode,
                "episodes": list(self.known), "meta": {"title": "Test Show"}}

    known = ()

    def autolink(self, mid, rematch=False):
        self.linked = True
        return self.link()

    def refresh(self, mid):
        self.asked += 1
        self.known = list(self.listed)
        return {"ok": True}

    def air(self, n):
        self.media["nextAiringEpisode"]["episode"] = n + 1

    def check(self, now, worker=False):
        """One pass; the queue's worker thread stays off unless asked for."""
        real = downloader._dl_state["worker"]
        downloader._dl_state["worker"] = real or object()
        try:
            autodl.check(now)
        finally:
            downloader._dl_state["worker"] = real

    def jobs(self):
        return [(j["token"], j["status"]) for j in downloader._downloads]

    def end(self, status, **more):
        """The running download ends the way the downloader reports it."""
        with downloader._dl_cv:
            job = downloader._downloads[-1]
            job.update(status=status, **more)
            snap = dict(job)
        with patch.object(autodl.time, "time", return_value=self.now):
            if status == "cancelled":
                downloader._settled(snap, "cancelled")
            else:
                downloader._notify_download(snap, status == "done", 0)

    def on(self, **kw):
        return autodl.switch(MID, True)

    def state(self):
        return autodl.payload()[str(MID)]["state"]


class SwitchingOn(Base):
    def test_caught_up_starts_with_the_next_episode(self):
        self.assertEqual(self.on(), {"ok": True, "on": True, "now": [], "next": 12})
        self.check(T0)
        self.assertEqual((self.jobs(), self.asked), ([], 0))

    def test_a_little_behind_gets_what_is_out(self):
        self.progress = 9
        self.assertEqual(self.on()["now"], [10, 11])
        self.check(T0)
        self.assertEqual(self.jobs(), [("10", "queued"), ("11", "queued")])

    def test_far_behind_only_gets_new_ones(self):
        self.progress = 2
        self.assertEqual(self.on()["now"], [])
        self.check(T0)
        self.assertEqual(self.jobs(), [])
        self.air(12)
        self.listed.append("12")
        self.check(T0 + HOUR)
        self.assertEqual(self.jobs(), [("12", "queued")])

    def test_a_show_not_out_yet_starts_with_episode_1(self):
        self.progress = 0
        self.media.update(status="NOT_YET_RELEASED")
        self.assertEqual(self.on()["next"], 1)

    def test_no_vpn_is_said_at_once(self):
        """The page said "Downloads new episodes" until the next check and
        the next reload: nothing told Elias why it didn't start."""
        self.vpn, self.progress = False, 10
        self.on()
        self.assertEqual(autodl.payload()[str(MID)], {"title": "Test Show", "state": "vpn", "ep": 11, "msg": ""})

    def test_a_vpn_coming_up_ends_the_wait(self):
        self.vpn, self.progress = False, 10
        self.on()
        autodl._wake.clear()
        with patch.object(autodl, "CHECK_EVERY", 1.2):
            threading.Timer(0.25, lambda: setattr(self, "vpn", True)).start()
            t = time.monotonic()
            autodl._rest()
            self.assertLess(time.monotonic() - t, 0.9)

    def test_a_finished_show_is_turned_away(self):
        self.media["status"] = "FINISHED"
        self.assertEqual(self.on()["error"], autodl.ALL_OUT)
        self.assertEqual(autodl.payload(), {})

    def finish(self, days_ago, episodes=12):
        d = datetime.date.today() - datetime.timedelta(days_ago)
        self.media.update(status="FINISHED", episodes=episodes, nextAiringEpisode=None,
                          endDate={"year": d.year, "month": d.month, "day": d.day})

    def test_the_finale_of_a_season_that_just_ended(self):
        """AniList says finished the hour the last episode airs; the site
        lists it later, a dub weeks later."""
        self.finish(0)
        self.mode = "dub"
        self.assertEqual(self.on(), {"ok": True, "on": True, "now": [12], "next": None, "over": True})
        self.check(T0)
        self.assertEqual((self.jobs(), self.state()), ([], "wait"))
        self.listed.append("12")
        self.check(T0 + 30 * 86400)
        self.assertEqual(self.jobs(), [("12", "queued")])
        self.now = T0 + 30 * 86400
        self.end("done")
        self.check(T0 + 31 * 86400)
        self.assertEqual(autodl.payload(), {})  # done: off by itself

    def test_a_finished_season_you_were_not_following(self):
        for days, seen in ((autodl.DUB_DAYS + 1, 11), (1, 12), (1, 8), (1, 0)):  # long over, all watched, far behind, never started
            with self.subTest(days=days, seen=seen):
                self.finish(days, episodes=12 if seen else 1)
                self.progress = seen
                self.assertEqual(self.on()["error"], autodl.ALL_OUT)
                self.assertEqual(autodl.payload(), {})

    def test_a_copy_without_an_end_date_is_asked_for_again(self):
        self.finish(1)
        old = {k: v for k, v in self.media.items() if k != "endDate"}
        with patch.object(streaming, "release_meta", side_effect=lambda mid, max_age=1: self.media if max_age == 0 else old):
            self.assertEqual(self.on()["now"], [12])

    def test_not_on_the_phone(self):
        with patch.object(system, "ANDROID", True):
            self.assertIn("error", self.on())
            autodl.check(T0)

    def test_off_forgets_everything(self):
        self.on()
        self.air(12)
        self.check(T0)
        autodl.switch(MID, False)
        with database.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM auto_download_eps").fetchone()[0], 0)
        self.assertEqual(autodl.payload(), {})


class NewEpisode(Base):
    def setUp(self):
        super().setUp()
        self.known = list(self.listed)
        self.on()
        self.air(12)
        self.now = T0

    def test_waits_for_the_site_and_looks_less_often_with_time(self):
        self.check(T0)
        self.assertEqual((self.asked, self.state(), self.jobs()), (1, "wait", []))
        self.check(T0 + 60)
        self.assertEqual(self.asked, 1)
        self.check(T0 + 15 * 60)
        self.assertEqual(self.asked, 2)
        self.check(T0 + 7 * HOUR)
        self.check(T0 + 7 * HOUR + 20 * 60)
        self.assertEqual(self.asked, 3)
        self.listed.append("12")
        self.check(T0 + 8 * HOUR + 60)
        self.assertEqual(self.jobs(), [("12", "queued")])
        self.assertTrue(downloader.downloads_payload()[0]["auto"])

    def test_an_episode_that_never_comes_is_given_up(self):
        self.check(T0)
        self.check(T0 + 15 * 86400)
        self.check(T0 + 15 * 86400 + 60)
        self.assertEqual(self.state(), "failed")
        asked = self.asked
        self.check(T0 + 30 * 86400)
        self.assertEqual(self.asked, asked)

    def test_a_dub_gets_two_months(self):
        self.mode = "dub"
        self.check(T0)
        self.check(T0 + 30 * 86400)
        self.assertEqual(self.state(), "wait")
        self.listed.append("12")
        self.check(T0 + 32 * 86400)
        self.assertEqual(self.jobs(), [("12", "queued")])

    def test_without_a_vpn_nothing_is_asked(self):
        self.vpn = False
        self.listed.append("12")
        self.check(T0)
        self.assertEqual((self.asked, self.jobs(), self.state()), (0, [], "vpn"))
        self.vpn = True
        self.check(T0 + 60)
        self.assertEqual(self.jobs(), [("12", "queued")])

    def test_a_full_disk_waits(self):
        self.free = 1024
        self.listed.append("12")
        self.check(T0)
        self.assertEqual((self.jobs(), self.state()), ([], "space"))

    def test_watched_or_on_disk_is_left_alone(self):
        self.listed.append("12")
        self.progress = 12
        self.check(T0)
        self.assertEqual((self.asked, self.jobs()), (0, []))
        # and it stays that way when the progress is set back
        self.progress = 11
        self.check(T0 + 60)
        self.assertEqual(self.jobs(), [])

    def test_a_deleted_download_does_not_come_back(self):
        self.listed.append("12")
        self.check(T0)
        self.end("done")
        self.check(T0 + 86400)
        self.assertEqual((self.jobs(), self.state()), ([("12", "done")], "idle"))

    def test_cancelled_stays_cancelled(self):
        self.listed.append("12")
        self.check(T0)
        downloader.download_cancel(downloader._downloads[0]["id"])
        self.check(T0 + 86400)
        self.assertEqual(self.jobs(), [("12", "cancelled")])

    def test_cancel_all_counts_too(self):
        self.listed.append("12")
        self.check(T0)
        downloader.download_cancel_many([downloader._downloads[0]["id"]])
        self.check(T0 + 86400)
        self.assertEqual(self.jobs(), [("12", "cancelled")])

    def test_a_failure_is_tried_again_then_given_up(self):
        self.listed.append("12")
        self.check(T0)
        for wait in autodl.RETRY:
            self.end("failed", error="E12 can't be downloaded right now.")
            self.assertEqual(self.state(), "retry")
            self.assertIn("Trying again later", downloader._downloads[-1]["error"])
            self.check(self.now + wait - 60)
            self.assertEqual(self.jobs(), [("12", "failed")])
            self.now += wait
            self.check(self.now)
            self.assertEqual(self.jobs(), [("12", "queued")])  # the failed row made room
        self.end("failed", error="No.")
        self.assertEqual((self.state(), downloader._downloads[-1]["error"]), ("failed", "No."))
        self.check(self.now + 30 * 86400)
        self.assertEqual(self.jobs(), [("12", "failed")])
        autodl.switch(MID, True)  # "Try again"
        self.check(self.now + 30 * 86400 + 60)
        self.assertEqual(self.jobs(), [("12", "queued")])

    def test_only_the_last_failure_is_told(self):
        settings.set_automation("notify_enabled", True)
        self.listed.append("12")
        self.check(T0)
        with patch.object(notify, "send") as send:
            for wait in autodl.RETRY:
                self.end("failed", error="No.")
                self.now += wait
                self.check(self.now)
            send.assert_not_called()
            self.end("failed", error="No.")
            send.assert_called_once()

    def test_a_restart_in_the_middle_tries_again(self):
        self.listed.append("12")
        self.check(T0)
        self.clear()  # the queue lives in memory only
        self.check(T0 + 60)
        self.assertEqual(self.jobs(), [])
        self.check(T0 + autodl.RETRY[0])
        self.assertEqual(self.jobs(), [("12", "queued")])

    def test_a_broken_site_is_left_alone_for_a_while(self):
        with patch.object(streaming, "stream_refresh", side_effect=anicli.AniCliError("Connection error")) as r:
            self.check(T0)
            self.check(T0 + 60)
            self.assertEqual((r.call_count, self.state()), (1, "site"))

    def test_a_first_episode_not_listed_yet_is_looked_for_again(self):
        """ani-cli finding no show at all is kept for a day (stream_misses):
        a premiere would have been a day late."""
        self.linked = False
        streaming._stream_miss(MID, True)
        with patch.object(streaming, "stream_autolink", side_effect=anicli.AniCliError(streaming.STREAM_UNAVAILABLE)):
            self.check(T0)
        self.assertEqual(self.state(), "wait")
        self.assertNotIn(MID, streaming.stream_missed_ids())

    def test_the_season_ends_and_the_switch_goes(self):
        self.listed.append("12")
        self.check(T0)
        self.end("done")
        self.media.update(status="FINISHED", episodes=12, nextAiringEpisode=None)
        self.check(T0 + 86400)
        self.assertEqual(autodl.payload(), {})

    def test_every_episode_of_a_cancelled_batch_stays_cancelled(self):
        """Cancel all tells the notifications once per show, but each episode counts here."""
        self.listed += ["12", "13"]
        self.air(13)
        self.check(T0)
        self.assertEqual(self.jobs(), [("12", "queued"), ("13", "queued")])
        downloader.download_cancel_many([j["id"] for j in downloader._downloads])
        self.assertEqual({n: autodl._eps(MID)[n]["state"] for n in (12, 13)}, {12: "skipped", 13: "skipped"})
        self.check(T0 + 7 * 86400)
        self.assertEqual({s for _, s in self.jobs()}, {"cancelled"})

    def test_your_own_download_is_not_doubled(self):
        self.listed.append("12")
        self.known = list(self.listed)
        real = downloader._dl_state["worker"]
        downloader._dl_state["worker"] = real or object()
        try:
            with patch.object(downloader, "_dl_cv", threading.Condition()):  # a worker left by another suite sleeps on
                downloader.download_enqueue(MID, ["12"])
        finally:
            downloader._dl_state["worker"] = real
        self.check(T0)
        self.assertEqual((self.jobs(), self.state()), ([("12", "queued")], "busy"))


class WholeWay(unittest.TestCase):
    def test_an_aired_episode_ends_up_on_disk(self):
        """Nothing between the check and the file is a stand-in but ani-cli
        itself and AniList's answer."""
        base = Path(tempfile.mkdtemp(dir=support.TMP))
        lib = base / "library"
        lib.mkdir()
        self.addCleanup(apply_config, dict(CONFIG))
        apply_config(dict(CONFIG, library_root=lib, data_dir=base / "data"))
        for d in (config.DATA, config.CACHE, config.POSTERS, config.EPIMGS):
            d.mkdir(parents=True, exist_ok=True)
        database.init_db()
        script, clip = base / "ani-cli", base / "clip.mp4"
        script.write_bytes(STAND_IN)
        script.chmod(0o755)
        clip.write_bytes(b"x" * 2000)
        media = {"id": MID, "status": "RELEASING", "title": {"english": "Test Show"},
                 "nextAiringEpisode": {"episode": 2, "airingAt": 4e9}}
        for p in (patch.object(anicli, "anicli_path", return_value=str(script)),
                  patch.dict(os.environ, {"HUB_TEST_FILE": system.shell_path(clip)}),
                  patch.object(downloader, "_dl_adopt"),
                  patch.object(streaming, "release_meta", return_value=media),
                  patch.object(settings, "site_ok", return_value=True),
                  patch.object(autodl, "MIN_FREE", 0)):
            p.start()
            self.addCleanup(p.stop)
        autodl._state.clear()
        autodl._again.clear()
        with downloader._dl_cv:
            downloader._downloads.clear()
        streaming.stream_link_set(MID, "Test Show", "Test Show", 1, None, "Test Show")
        self.assertEqual(autodl.switch(MID, True)["now"], [1])
        autodl.check()
        file = lib / "Test Show" / "Test Show Episode 1.mp4"
        self.assertTrue(wait_for(lambda: autodl._eps(MID).get(1, {}).get("state") == "done", 30), autodl._eps(MID))
        self.assertTrue(file.is_file())
        file.unlink()  # watched and deleted
        autodl.check()
        self.assertEqual([j["status"] for j in downloader.downloads_payload()], ["done"])
        self.assertTrue(wait_for(lambda: not settings.get_setting(downloader.RUNNING_KEY), 5))


class Route(Base):
    def setUp(self):
        super().setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = patch.object(config, "PORT", self.srv.server_port)  # the hub only answers to its own address
        port.start()
        self.addCleanup(port.stop)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def post(self, body):
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}/api/autodl", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_on_and_off(self):
        code, r = self.post({"media_id": MID, "on": True})
        self.assertEqual((code, r["shows"][str(MID)]["title"], r["next"]), (200, "Test Show", 12))
        code, r = self.post({"media_id": MID, "on": False})
        self.assertEqual((code, r["shows"]), (200, {}))

    def test_the_page_poll_carries_the_state(self):
        self.vpn, self.progress = False, 10
        self.post({"media_id": MID, "on": True})
        with urllib.request.urlopen(f"http://127.0.0.1:{self.srv.server_port}/api/now") as r:
            self.assertEqual(json.loads(r.read())["auto_dl"][str(MID)]["state"], "vpn")

    def test_bad_input(self):
        for body in ({"media_id": MID}, {"media_id": MID, "on": "yes"}, {"media_id": 0, "on": True}, {"media_id": "x", "on": True}):
            self.assertEqual(self.post(body)[0], 400, body)


if __name__ == "__main__":
    unittest.main()
