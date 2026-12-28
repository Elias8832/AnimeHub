"""Native notifications (Linux, Windows, Android): airing schedule alerts,
download batching, update pings, per-show overrides, VPN-safe actions, and
HTTP routes. All platform senders are mocked so tests never touch the desktop."""
import json
import os
import re
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tests import support
from animehub import anilist, database, downloader, notify, remote, schedule, server, settings, system
from animehub.config import config


def _entries(*items):
    return {"entries": list(items)}


class NotifyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sent = []
        self.patches = [
            patch.object(config, "DATA", self.root / "data"),
            patch.object(config, "CACHE", self.root / "cache"),
            patch.object(config, "DB", self.root / "data" / "hub.db"),
            patch.object(config, "LIBRARY", None),
            patch.object(notify, "send", side_effect=self._capture),
            patch.object(notify, "_can_download_action", return_value=True),
        ]
        for p in self.patches:
            p.start()
        database.init_db()
        with notify._lock:
            notify._dl_batches.clear()
            notify._actions.clear()
        notify._last_prune = 0.0

    def tearDown(self):
        with notify._lock:
            notify._dl_batches.clear()
            notify._actions.clear()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _capture(self, **kw):
        self.sent.append(kw)
        return True

    def _enable(self, at=1_700_000_000):
        settings.set_automation("notify_enabled", True)
        settings.set_setting("notify_enabled_at", str(int(at)))

    def _seed_schedule(self, entries, items, account_id=42):
        schedule._write({"key": "k", "ts": time.time(), "account_id": account_id, "items": items})
        p1 = patch.object(anilist, "account_name", return_value="Elias")
        p2 = patch.object(anilist, "account_id", return_value=account_id)
        p3 = patch.object(anilist, "anilist_cache_stale", return_value=_entries(*entries))
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)


class SwitchedOffInWindows(NotifyBase):
    def test_the_test_button_and_settings_say_so(self):
        """Windows takes a toast it won't show without an error: "sent" was a lie."""
        why = "Notifications are off in Windows."
        with patch.object(system, "WINDOWS", True), patch.object(system, "ANDROID", False), \
                patch.object(notify.shutil, "which", return_value="powershell.exe"):
            with patch.object(notify, "_windows_off", return_value=why):
                self.assertEqual(notify.send_test(), {"error": why})
                self.assertTrue(notify.status_payload()["blocked"])
            self.assertEqual(self.sent, [])
            with patch.object(notify, "_windows_off", return_value=""):
                self.assertEqual(notify.send_test(), {"ok": True})
                self.assertFalse(notify.status_payload()["blocked"])


class AiringTests(NotifyBase):
    def test_defaults_opt_in_off(self):
        self.assertFalse(settings.automation_enabled("notify_enabled"))
        self.assertTrue(settings.automation_enabled("notify_airing"))
        self.assertTrue(settings.automation_enabled("notify_downloads"))
        self.assertTrue(settings.automation_enabled("notify_updates"))
        self.assertEqual(settings.notify_airing_lists(), "watching")
        self.assertEqual(settings.notify_airing_delay(), "0")

    def test_first_enable_seeds_baseline_and_does_not_spam_backlog(self):
        t0 = 1_700_000_000
        self._seed_schedule(
            [{"id": 101, "title": "Frieren", "status": "CURRENT", "progress": 10}],
            [{"id": 101, "ep": 11, "at": t0 - 600}],
        )
        settings.set_automation("notify_enabled", True)
        notify.on_settings_changed(["notify_enabled"], prev_enabled=False, now=t0)
        self.assertEqual(notify.check_airing(now=t0 + 10), 0)
        self.assertEqual(self.sent, [])

    def test_single_airing_fires_once_with_actions_and_poster(self):
        t0 = 1_700_000_000
        self._enable(at=t0 - 3600)
        poster = config.DATA / "posters" / "frieren.jpg"
        poster.parent.mkdir(parents=True, exist_ok=True)
        poster.write_bytes(b"jpg")
        with database.db() as c:
            c.execute(
                "INSERT INTO shows_meta(show_id, anilist_id, title, poster) VALUES(?,?,?,?)",
                ("s1", 101, "Frieren", str(poster)),
            )
        self._seed_schedule(
            [{"id": 101, "title": "Frieren", "status": "CURRENT", "progress": 10}],
            [{"id": 101, "ep": 11, "at": t0 - 120}],
        )
        self.assertEqual(notify.check_airing(now=t0), 1)
        self.assertEqual(len(self.sent), 1)
        n = self.sent[0]
        self.assertEqual(n["title"], "Frieren")
        self.assertEqual(n["body"], "Episode 11 is out")
        self.assertEqual(n["route"], "franchise/101")
        self.assertEqual(n["icon"], str(poster))
        self.assertEqual(n["actions"], [("play", "Play"), ("download", "Download")])
        # Deduplicated on second check.
        self.assertEqual(notify.check_airing(now=t0 + 60), 0)
        self.assertEqual(len(self.sent), 1)

    def test_delay_holds_notification_until_window_passes(self):
        t0 = 1_700_000_000
        self._enable(at=t0 - 3600)
        settings.set_setting("notify_airing_delay", "30")
        self._seed_schedule(
            [{"id": 101, "title": "Blue Box", "status": "CURRENT", "progress": 5}],
            [{"id": 101, "ep": 6, "at": t0}],
        )
        self.assertEqual(notify.check_airing(now=t0 + 15 * 60), 0)
        self.assertEqual(notify.check_airing(now=t0 + 30 * 60), 1)
        self.assertEqual(self.sent[0]["body"], "Episode 6 is out")

    def test_list_scope_and_per_show_overrides(self):
        t0 = 1_700_000_000
        self._enable(at=t0 - 3600)
        self._seed_schedule(
            [
                {"id": 101, "title": "Watching Show", "status": "CURRENT", "progress": 0},
                {"id": 102, "title": "Planning Show", "status": "PLANNING", "progress": 0},
                {"id": 103, "title": "Muted Show", "status": "CURRENT", "progress": 0},
            ],
            [
                {"id": 101, "ep": 1, "at": t0 - 60},
                {"id": 102, "ep": 1, "at": t0 - 50},
                {"id": 103, "ep": 1, "at": t0 - 40},
            ],
        )
        notify.set_pref(102, "on", now=t0 - 3600)
        notify.set_pref(103, "mute")
        self.assertEqual(notify.check_airing(now=t0), 2)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["title"], "2 new episodes aired")
        self.assertEqual(self.sent[0]["route"], "week")
        self.assertIn("Planning Show E1", self.sent[0]["body"])
        self.assertIn("Watching Show E1", self.sent[0]["body"])
        self.assertNotIn("Muted Show", self.sent[0]["body"])

    def test_skips_already_watched_remote_and_local(self):
        t0 = 1_700_000_000
        self._enable(at=t0 - 3600)
        with database.db() as c:
            c.execute("INSERT INTO episodes(id, watched) VALUES('stream:202:4', 1)")
        self._seed_schedule(
            [
                {"id": 201, "title": "Remote Done", "status": "CURRENT", "progress": 5},
                {"id": 202, "title": "Local Done", "status": "CURRENT", "progress": 3},
            ],
            [
                {"id": 201, "ep": 5, "at": t0 - 60},
                {"id": 202, "ep": 4, "at": t0 - 60},
            ],
        )
        self.assertEqual(notify.check_airing(now=t0), 0)
        self.assertEqual(self.sent, [])

    def test_start_date_premiere_fires_today(self):
        t0 = 1_700_000_000
        today = datetime.fromtimestamp(t0).strftime("%Y-%m-%d")
        self._enable(at=t0 - 3600)
        settings.set_setting("notify_airing_lists", "watching_planning")
        self._seed_schedule(
            [{"id": 301, "title": "New Premiere", "status": "PLANNING", "progress": 0}],
            [{"id": 301, "date": today}],
        )
        self.assertEqual(notify.check_airing(now=t0), 1)
        self.assertEqual(self.sent[0]["title"], "New Premiere")
        self.assertEqual(self.sent[0]["body"], "Starts today")

    def test_upcoming_airings_for_android_schedule(self):
        t0 = 1_700_000_000
        self._enable(at=t0 - 3600)
        settings.set_setting("notify_airing_delay", "15")
        self._seed_schedule(
            [
                {"id": 101, "title": "Show A", "status": "CURRENT", "progress": 1},
                {"id": 102, "title": "Show B", "status": "PLANNING", "progress": 0},
            ],
            [
                {"id": 101, "ep": 2, "at": t0 + 3600},
                {"id": 101, "ep": 3, "at": t0 + 10 * 86400},  # beyond 7-day horizon
                {"id": 102, "ep": 1, "at": t0 + 1800},        # PLANNING excluded
            ],
        )
        up = notify.upcoming_airings(now=t0)
        self.assertEqual(len(up), 1)
        self.assertEqual(up[0]["media_id"], 101)
        self.assertEqual(up[0]["ep"], 2)
        self.assertEqual(up[0]["fire_at_ms"], int((t0 + 3600 + 15 * 60) * 1000))
        # Turning off clears upcoming alarms.
        settings.set_automation("notify_enabled", False)
        self.assertEqual(notify.upcoming_airings(now=t0), [])


    def test_following_a_show_starts_with_its_next_episode(self):
        t0 = 1_700_000_000
        self._enable(at=t0 - 86400)
        self._seed_schedule(
            [{"id": 102, "title": "Planning Show", "status": "PLANNING", "progress": 0}],
            [{"id": 102, "ep": 1, "at": t0 - 3600}, {"id": 102, "ep": 2, "at": t0 + 3600}],
        )
        notify.set_pref(102, "on", now=t0)
        self.assertEqual(notify.check_airing(now=t0), 0)
        self.assertEqual(notify.check_airing(now=t0 + 3600), 1)
        self.assertEqual(self.sent[0]["body"], "Episode 2 is out")

    def test_more_lists_do_not_ping_what_already_aired(self):
        t0 = 1_700_000_000
        self._enable(at=t0 - 86400)
        self._seed_schedule(
            [{"id": 102, "title": "Planning Show", "status": "PLANNING", "progress": 0}],
            [{"id": 102, "ep": 1, "at": t0 - 3600}],
        )
        settings.set_setting("notify_airing_lists", "all")
        notify.on_settings_changed(["notify_airing_lists"], prev_enabled=True, now=t0)
        self.assertEqual(notify.check_airing(now=t0), 0)

    def test_android_alarm_and_open_app_ping_once(self):
        """The alarm posts an episode by itself, also with the app closed; the
        app's own check then stays quiet, and claims what the alarm hasn't shown."""
        t0 = 1_700_000_000
        self._enable(at=t0 - 86400)
        entries = [{"id": 101, "title": "A", "status": "CURRENT", "progress": 0},
                   {"id": 102, "title": "B", "status": "CURRENT", "progress": 0}]
        self._seed_schedule(entries, [{"id": 101, "ep": 1, "at": t0 + 60}, {"id": 102, "ep": 1, "at": t0 + 60}])
        shown = {i["id"] for i in notify.upcoming_airings(now=t0) if i["media_id"] == 101}

        class Notifier:
            @staticmethod
            def claimAiring(i):
                new = i not in shown
                shown.add(i)
                return new
        java = types.ModuleType("java")
        java.jclass = lambda name: Notifier
        with patch.object(system, "ANDROID", True), patch.dict("sys.modules", {"java": java}):
            self.assertEqual(notify.check_airing(now=t0 + 120), 1)
            self.assertEqual(notify.check_airing(now=t0 + 180), 0)
        self.assertEqual([n["title"] for n in self.sent], ["B"])


class DownloadAndUpdateTests(NotifyBase):
    def test_download_batching_single_and_season(self):
        self._enable()
        # Single episode done.
        notify.on_download_event({"media_id": 55, "show": "Dandadan", "token": "3"}, True, remaining_for_show=0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["body"], "Episode 3 downloaded")
        self.assertEqual(self.sent[0]["actions"], [("play", "Play")])

        # 3-episode batch: holds until remaining_for_show == 0.
        self.sent.clear()
        notify.on_download_event({"media_id": 56, "show": "Frieren", "token": "1"}, True, remaining_for_show=2)
        notify.on_download_event({"media_id": 56, "show": "Frieren", "token": "2"}, True, remaining_for_show=1)
        self.assertEqual(self.sent, [])
        notify.on_download_event({"media_id": 56, "show": "Frieren", "token": "3", "error": "timeout"}, False, remaining_for_show=0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["body"], "2 downloaded · 1 failed")

    def test_cancelling_the_rest_still_reports_what_finished(self):
        self._enable()
        notify.on_download_event({"media_id": 56, "show": "Frieren", "token": "1"}, True, remaining_for_show=2)
        jobs = [{"id": n, "media_id": 56, "show": "Frieren", "token": str(n), "status": "queued"} for n in (2, 3)]
        with patch.object(downloader, "_downloads", jobs):
            downloader.download_cancel(2)
            self.assertEqual(self.sent, [])
            downloader.download_cancel_many([3])
        self.assertEqual([n["body"] for n in self.sent], ["Episode 1 downloaded"])
        self.assertEqual(notify._dl_batches, {})
        # Nothing finished: nothing to say.
        jobs = [{"id": 4, "media_id": 57, "show": "Dandadan", "token": "1", "status": "queued"}]
        with patch.object(downloader, "_downloads", jobs):
            downloader.download_cancel(4)
        self.assertEqual(len(self.sent), 1)

    def test_single_download_failure_offers_retry(self):
        self._enable()
        notify.on_download_event(
            {"media_id": 77, "show": "Blue Box", "token": "4", "error": "No space left"},
            False,
            remaining_for_show=0,
        )
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Episode 4 download failed", self.sent[0]["body"])
        self.assertEqual(self.sent[0]["actions"], [("retry_download", "Retry")])

    def test_update_notifications_dedupe(self):
        self._enable()
        self.assertTrue(notify.on_update_found("app", "v0.7"))
        self.assertFalse(notify.on_update_found("app", "v0.7"))
        self.assertTrue(notify.on_update_found("anicli", "5.3"))
        self.assertFalse(notify.on_update_found("anicli", "5.3"))
        self.assertEqual([n["title"] for n in self.sent], ["Anime Hub v0.7 is out", "ani-cli 5.3 is out"])
        self.assertEqual([n["route"] for n in self.sent], ["settings/data", "settings/online"])


class ActionAndHttpTests(NotifyBase):
    def test_play_and_download_actions_respect_vpn_warning(self):
        settings.set_automation("vpn_warn", True)
        with patch.object(settings, "vpn_status", return_value={"active": False}), \
             patch.object(notify, "_open_route", return_value={"ok": True, "route": "franchise/101"}) as opened, \
             patch("animehub.library.scan_library", return_value=[]), \
             patch("animehub.streaming.entry_files", return_value=([], None)), \
             patch("animehub.streaming.start_stream") as stream_mock, \
             patch("animehub.downloader.download_enqueue") as dl_mock:
            notify.handle_action("play", {"media_id": 101, "ep": 5, "route": "franchise/101"})
            notify.handle_action("download", {"media_id": 101, "ep": 5, "route": "franchise/101"})
            stream_mock.assert_not_called()
            dl_mock.assert_not_called()
            self.assertEqual(opened.call_count, 2)

    def test_play_that_fails_opens_the_show_page(self):
        settings.set_automation("vpn_warn", False)
        with patch.object(notify, "_open_route", return_value={"ok": True}) as opened, \
             patch("animehub.library.scan_library", return_value=[]), \
             patch("animehub.streaming.entry_files", return_value=([], None)), \
             patch("animehub.streaming.start_stream", return_value={"error": "no sources"}):
            notify.handle_action("play", {"media_id": 101, "ep": 5, "route": "franchise/101"})
        opened.assert_called_once_with("franchise/101")

    def test_windows_toast_xml_escapes_special_characters(self):
        xml = notify._build_windows_toast_xml(
            'Fate/stay <night> & "Heaven\'s Feel"',
            "Episode 1 <out> & ready",
            "http://127.0.0.1:8787/notify-action/abc",
            "",
            [("Play & Watch", "http://127.0.0.1:8787/notify-action/def")],
        )
        self.assertIn("Fate/stay &lt;night&gt; &amp;", xml)
        self.assertIn("Episode 1 &lt;out&gt; &amp; ready", xml)
        self.assertIn('content="Play &amp; Watch"', xml)

    def toast_links(self, registered, launched_with, wrapper="C:\\AnimeHub.exe"):
        """The links of one toast with a Play button, and how the hub sees the registry."""
        class Key:
            __enter__ = lambda s: s
            __exit__ = lambda s, *a: None

        def query(key, name):
            if registered is None:
                raise FileNotFoundError(name)
            return registered, 1

        winreg = types.SimpleNamespace(HKEY_CURRENT_USER=0, OpenKey=lambda *a: Key(), QueryValueEx=query)
        env = {"ANIME_HUB_LINKS": launched_with} if launched_with else {}
        with patch.dict(sys.modules, {"winreg": winreg}), patch.dict(os.environ, env), \
                patch.object(notify.background, "launcher", return_value=wrapper), \
                patch.object(notify.shutil, "which", return_value="powershell.exe"), \
                patch.object(notify, "_show_windows_toast", return_value="") as shown:
            if not launched_with:
                os.environ.pop("ANIME_HUB_LINKS", None)
            notify._send_windows("A", "b", "airing", "franchise/101", "", [("play", "Play")], {"media_id": 101, "ep": 5})
            for t in threading.enumerate():
                if t.name == "notify-win":
                    t.join(5)
        return re.findall(r'(?:launch|arguments)="([^"]+)"', shown.call_args[0][1])

    def test_windows_toasts_open_the_app_by_its_own_links(self):
        cmd = '"C:\\AnimeHub.exe" --link "%1"'
        launch, play = self.toast_links(cmd, cmd)
        self.assertEqual(launch, "animehub:open/franchise/101")
        tok = re.fullmatch(r"animehub:act/([0-9a-f]{48})/franchise/101", play)[1]
        self.assertEqual(notify.lookup_action(tok)["action"], "play")

    def test_windows_toasts_keep_the_browser_links_without_the_app(self):
        """From source, an older exe after an update, or another copy's exe registered since."""
        cmd = '"C:\\AnimeHub.exe" --link "%1"'
        for case in ((cmd, None), (None, cmd), ('"D:\\AnimeHub.exe" --link "%1"', cmd), (cmd, cmd, None)):
            with self.subTest(case=case):
                for link in self.toast_links(*case):
                    tok = re.fullmatch(r"http://127\.0\.0\.1:%d/notify-action/([0-9a-f]{48})" % config.PORT, link)[1]
                    self.assertTrue(notify.lookup_action(tok))

    def test_the_open_window_is_told_where_to_go(self):
        self.addCleanup(setattr, notify, "_go", None)
        self.assertIsNone(notify.pending_route())
        self.assertEqual(notify.show_route("franchise/7"), {"ok": True, "route": "franchise/7"})
        self.assertEqual(notify.pending_route()["route"], "franchise/7")
        for hostile in ("http://evil.example", "week?x=1", "a\nb", "javascript:alert(1)", "x" * 99):
            self.assertEqual(notify.show_route(hostile)["route"], "home")
        with patch.object(notify.time, "time", return_value=time.time() + notify.GO_TTL + 1):
            self.assertIsNone(notify.pending_route())

    def test_http_routes_and_remote_blocking(self):
        self.assertIn("/api/notify", remote.BLOCKED)
        self.assertIn("/notify-action", remote.BLOCKED)
        for k in ("notify_enabled", "notify_airing", "notify_airing_lists", "notify_airing_delay", "notify_downloads", "notify_updates"):
            self.assertIn(k, server.REMOTE_BLOCKED_SETTINGS)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        p_port = patch.object(config, "PORT", port)
        p_port.start()
        self.addCleanup(p_port.stop)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        def req(path, body=None, follow=True):
            data = json.dumps(body).encode() if body is not None else None
            r = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=data,
                headers={"Content-Type": "application/json"} if data is not None else {},
                method="POST" if data is not None else "GET",
            )
            if not follow:
                class NoRedirect(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, *a, **kw):
                        return None
                opener = urllib.request.build_opener(NoRedirect)
                try:
                    with opener.open(r) as resp:
                        return resp.status, dict(resp.headers), resp.read().decode()
                except urllib.error.HTTPError as e:
                    return e.code, dict(e.headers), e.read().decode()
            with urllib.request.urlopen(r) as resp:
                return resp.status, json.loads(resp.read().decode())

        # Settings read/write.
        code, st = req("/api/settings")
        self.assertEqual(code, 200)
        self.assertFalse(st["notify_enabled"])
        self.assertEqual(st["notify"]["airing_lists"], "watching")

        code, st = req("/api/settings", {"notify_enabled": True, "notify_airing_delay": "30"})
        self.assertEqual(code, 200)
        self.assertTrue(st["notify_enabled"])
        self.assertEqual(st["notify"]["airing_delay"], "30")

        # The open window's next place: AnimeHub.exe posts it, the page's poll gets it.
        self.addCleanup(setattr, notify, "_go", None)
        self.assertNotIn("go", req("/api/now")[1])
        self.assertEqual(req("/api/notify/open", {"route": "settings/notify"})[0], 200)
        self.assertEqual(req("/api/now")[1]["go"]["route"], "settings/notify")
        self.assertEqual(req("/api/notify/open", {"route": 5}, follow=False)[0], 400)
        self.assertTrue(any("/api/notify/open".startswith(b + "/") for b in remote.BLOCKED))

        # Per-show pref route.
        code, pr = req("/api/notify/pref", {"media_id": 101, "mode": "on"})
        self.assertEqual(code, 200)
        self.assertEqual(pr["mode"], "on")
        self.assertEqual(pr["prefs"], {"101": "on"})
        code, pr = req("/api/notify/pref", {"media_id": 101, "mode": "default"})
        self.assertEqual(code, 200)
        self.assertIsNone(pr["mode"])
        self.assertEqual(pr["prefs"], {})

        # Test notification endpoint (mocked sender).
        with patch.object(notify, "status_payload", return_value={"supported": True, "permission": None, "reason": ""}):
            code, tr = req("/api/notify/test", {})
        self.assertEqual(code, 200)
        self.assertTrue(tr["ok"])
        self.assertEqual(self.sent[-1]["title"], "Anime Hub")

        # GET /notify-action/<tok> for open redirects without calling _open_route.
        tok_open = notify._register_action("default", "franchise/101", {"media_id": 101})
        with patch.object(notify, "_open_route") as opener_mock:
            code, hdrs, _ = req(f"/notify-action/{tok_open}", follow=False)
            self.assertEqual(code, 302)
            self.assertEqual(hdrs.get("Location"), "/#franchise/101")
            opener_mock.assert_not_called()

        # GET /notify-action/<tok> for play returns side-effect-free HTML handoff; POST executes once.
        tok_play = notify._register_action("play", "franchise/101", {"media_id": 101, "ep": 3})
        with patch.object(notify, "handle_action", return_value={"ok": True}) as hm:
            code, _, body = req(f"/notify-action/{tok_play}", follow=False)
            self.assertEqual(code, 200)
            self.assertIn("/api/notify/action", body)
            hm.assert_not_called()
            code, ar = req("/api/notify/action", {"token": tok_play})
            self.assertEqual(code, 200)
            self.assertTrue(ar["ok"])
            hm.assert_called_once()


if __name__ == "__main__":
    unittest.main()
