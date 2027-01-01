"""The phone remote (Decision 43): the QR code, pairing (one use, wrong
tries void the code, only a hash stored), the Wi-Fi listener letting only
paired phones in and keeping them off the PC's own settings, and the
remote's buttons reaching mpv."""
import http.client
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import support
from animehub import database, player, qr, remote, server
from animehub.config import config


def setUpModule():
    support.use_library(support.case("aot"))


def forget():
    remote.stop()
    remote.new_code()
    remote._code.update(code=None, until=0.0, tries=0)
    remote.settings.set_setting("phone_remote", "0")
    with database.db() as c:
        c.execute("DELETE FROM remote_devices")


# What a paired phone may use (test_every_route_is_sorted).
OPEN_TO_PHONES = """
/api/about /api/anilist /api/anilist/refresh /api/auth/status /api/autodl /api/bulk-watched /api/catalog
/api/completion-seen /api/continue-hide /api/control /api/download /api/download/cancel /api/download/clear
/api/downloads /api/entry /api/entry-remove /api/entry-watched /api/episode-numbers /api/fonts /api/franchise /api/journal
/api/keep-local /api/library /api/match /api/match-candidates /api/next-prompt/dismiss /api/now /api/outbox
/api/outbox/flush /api/phone/episodes /api/phone/filesub /api/phone/play /api/phone/progress
/api/phone/relay/ /api/phone/skips /api/phone/sub/ /api/phone/video /api/play /api/playlists /api/prepare
/api/recap /api/recommendations /api/refresh /api/remote/pair /api/reset /api/rewatch /api/schedule
/api/season-match /api/settings /api/stream/ /api/stream/link /api/stream/mode /api/stream/refresh
/api/storage /api/stream/search /api/stream/source /api/subtitles /api/subtitles/ /api/subtitles/update /api/sync/apply
/api/sync/facts /api/sync/wait /api/termux-check /api/termux-dl-check /api/termux-dl-install /api/title-search
/api/watched /api/year-in-review
"""


class QrCode(unittest.TestCase):
    def test_sizes_and_finder_patterns(self):
        self.assertEqual(len(qr.matrix("hi")), 21)
        m = qr.matrix("http://192.168.178.23:8789/pair?c=482913")
        self.assertEqual(len(m), 29)  # version 3
        for x, y in ((0, 0), (len(m) - 7, 0), (0, len(m) - 7)):
            self.assertTrue(all(m[y][x + i] for i in range(7)))  # finder edge
            self.assertFalse(m[y + 1][x + 1])
        self.assertIn("<svg", qr.svg("hi"))
        with self.assertRaises(ValueError):
            qr.matrix("x" * 300)

    @unittest.skipUnless(shutil.which("zbarimg"), "zbarimg not installed")
    def test_a_scanner_reads_it(self):
        with tempfile.TemporaryDirectory() as d:
            for text in ("http://10.0.0.5:8788/pair?c=000123", "https://example.com/" + "x" * 150):
                m, s, b = qr.matrix(text), 6, 4
                n = (len(m) + 2 * b) * s
                rows = []
                for y in range(-b, len(m) + b):
                    row = " ".join("1" if 0 <= y < len(m) and 0 <= x < len(m) and m[y][x] else "0"
                                   for x in range(-b, len(m) + b) for _ in range(s))
                    rows += [row] * s
                f = Path(d) / "q.pbm"
                f.write_text(f"P1\n{n} {n}\n" + "\n".join(rows))
                out = subprocess.run(["zbarimg", "-q", "--raw", str(f)], capture_output=True, text=True)
                self.assertEqual(out.stdout.strip(), text)


class Pairing(unittest.TestCase):
    def setUp(self):
        forget()
        self.addCleanup(forget)

    def test_a_code_pairs_one_phone_once(self):
        code = remote.new_code()
        self.assertRegex(code, r"^\d{6}$")
        token = remote.pair(code, "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)")
        self.assertTrue(token)
        self.assertIsNone(remote.pair(code, "x"))  # used up
        [dev] = remote.devices()
        self.assertEqual(dev["name"], "iPhone")
        self.assertEqual(remote.device_of(f"a=b; {remote.COOKIE}={token}"), dev["id"])
        self.assertIsNone(remote.device_of(f"{remote.COOKIE}=nope"))
        with database.db() as c:
            stored = c.execute("SELECT token_hash FROM remote_devices").fetchone()[0]
        self.assertNotEqual(stored, token)  # only the hash is kept
        self.assertTrue(remote.remove(dev["id"]))
        self.assertIsNone(remote.device_of(f"{remote.COOKIE}={token}"))

    def test_wrong_tries_void_the_code(self):
        code = remote.new_code()
        wrong = "%06d" % ((int(code) + 1) % 10 ** 6)
        for _ in range(remote.CODE_TRIES):
            self.assertIsNone(remote.pair(wrong, ""))
        self.assertIsNone(remote.pair(code, ""))
        self.assertIsNone(remote.code_info())

    def test_codes_run_out(self):
        code = remote.new_code()
        remote._code["until"] = 0
        self.assertIsNone(remote.pair(code, ""))

    def test_what_a_phone_may_use(self):
        self.assertTrue(remote.allowed("/pair", None))
        self.assertTrue(remote.allowed("/fonts/x.woff2", None))
        self.assertFalse(remote.allowed("/api/now", None))
        self.assertFalse(remote.allowed("/", None))
        self.assertTrue(remote.allowed("/api/now", 1))
        self.assertTrue(remote.allowed("/api/control", 1))
        # X3-1: viewing waiting changes and "Sync now" work on a paired Wi-Fi phone; cancelling stays on PC.
        self.assertTrue(remote.allowed("/api/outbox", 1))
        self.assertTrue(remote.allowed("/api/outbox/flush", 1))
        for r in ("/api/browse", "/api/library-root", "/api/auth/logout", "/api/remote", "/api/open-folder",
                  "/api/subtitles/profile", "/api/player/profile", "/api/reconcile", "/api/reconcile/apply",
                  "/api/outbox/cancel"):
            self.assertFalse(remote.allowed(r, 1), r)

    def test_every_route_is_sorted(self):
        """remote.BLOCKED names what a phone may not use, so a new route is
        open to paired phones by itself. This makes that a choice: put it in
        BLOCKED, or here when a phone may use it."""
        source = (support.ROOT / "animehub" / "server.py").read_text(encoding="utf-8")
        routes = set(re.findall(r'"(/(?:api|auth|notify-action)/[a-z0-9/-]*)"', source)) - {"/api/"}
        self.assertGreater(len(routes), 100)
        self.assertEqual({r for r in routes if remote.allowed(r.rstrip("/"), 1)}, set(OPEN_TO_PHONES.split()))

    def test_home_address_beats_vpn_and_tailscale(self):
        for found, want in ((["10.8.0.5", "100.101.102.103", "192.168.1.50"], "192.168.1.50"),
                            (["127.0.0.1", "169.254.3.3", "10.0.0.8"], "10.0.0.8"),
                            (["100.70.0.1", "8.8.8.8"], None)):
            with patch.object(remote, "_candidates", return_value=found):
                self.assertEqual(remote.lan_ip(), want, found)

    def test_payload(self):
        self.assertFalse(remote.payload()["on"])
        with patch.object(remote, "start", return_value=True), patch.object(remote, "lan_ip", return_value="192.168.1.20"):
            remote.set_enabled(True, server.RemoteHandler)
            p = remote.payload()
        self.assertTrue(p["on"])
        self.assertEqual(p["address"], f"http://192.168.1.20:{config.REMOTE_PORT}")
        self.assertTrue(p["code"]["link"].startswith(p["address"] + "/pair?c="))
        self.assertIn("<svg", p["code"]["qr"])


class Listener(unittest.TestCase):
    """The Wi-Fi listener over a real socket (port picked by the OS)."""

    def setUp(self):
        forget()
        self.addCleanup(forget)
        with patch.object(config, "REMOTE_PORT", 0):
            self.assertTrue(remote.start(server.RemoteHandler))
        self.port = remote._listener["server"].server_address[1]

    def req(self, method, path, body=None, cookie=None, host="192.168.1.20:8788", ua=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Host": host}
        if ua:
            h["User-Agent"] = ua
        if cookie:
            h["Cookie"] = cookie
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = (r.status, dict(r.getheaders()), r.read())
        c.close()
        return out

    def test_unpaired_phones_only_see_the_pairing_page(self):
        st, h, _ = self.req("GET", "/")
        self.assertEqual((st, h.get("Location")), (302, "/pair"))
        self.assertEqual(self.req("GET", "/api/library")[0], 401)
        self.assertEqual(self.req("POST", "/api/play", {"id": "x"})[0], 401)
        st, _, body = self.req("GET", "/pair")
        self.assertEqual(st, 200)
        self.assertIn(b"Pair this phone", body)
        self.assertEqual(self.req("GET", "/pair?c=123")[0], 200)  # a bad link: the page again

    def test_qr_link_pairs_and_the_cookie_opens_the_app(self):
        code = remote.new_code()
        st, h, _ = self.req("GET", f"/pair?c={code}")
        self.assertEqual((st, h["Location"]), (302, "/"))
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", h["Set-Cookie"])
        self.assertIn("SameSite=Strict", h["Set-Cookie"])
        self.assertEqual(self.req("GET", "/", cookie=cookie)[0], 200)
        st, _, body = self.req("GET", "/api/now", cookie=cookie)
        self.assertEqual(st, 200)
        self.assertIn("playing", json.loads(body))
        settings = json.loads(self.req("GET", "/api/settings", cookie=cookie)[2])
        self.assertTrue(settings["phone"])
        # Decision 51: turning these off could stop the server under the phone.
        for key in ("keep_running", "start_at_login"):
            self.assertEqual(self.req("POST", "/api/settings", {key: True}, cookie=cookie)[0], 400)
        # Things that change the PC stay on the PC.
        self.assertEqual(self.req("GET", "/api/browse", cookie=cookie)[0], 403)
        self.assertEqual(self.req("POST", "/api/browse/mkdir", {"parent": "/tmp", "name": "x"}, cookie=cookie)[0], 403)
        self.assertEqual(self.req("GET", "/api/remote", cookie=cookie)[0], 403)
        self.assertEqual(self.req("POST", "/api/remote", {"on": False}, cookie=cookie)[0], 403)
        self.assertEqual(self.req("POST", "/api/auth/logout", {}, cookie=cookie)[0], 403)
        self.assertEqual(self.req("GET", "/api/outbox", cookie=cookie)[0], 200)
        for route in ("/api/subtitles/profile", "/api/player/profile", "/api/reconcile", "/api/reconcile/apply",
                      "/api/outbox/cancel"):
            self.assertEqual(self.req("POST", route, {}, cookie=cookie)[0], 403, route)

    def test_remote_settings_block_pc_keys_and_redact_paths(self):
        code = remote.new_code()
        _, h, _ = self.req("GET", f"/pair?c={code}")
        cookie = h["Set-Cookie"].split(";")[0]

        # GET /api/settings redacts PC-local filesystem paths.
        st, _, body = self.req("GET", "/api/settings", cookie=cookie)
        self.assertEqual(st, 200)
        got = json.loads(body)
        self.assertIsNone(got["library_root"])
        self.assertIsNone(got["data_dir"])
        self.assertIsNone(got["config_path"])
        for extra in got["library_extra"]:
            self.assertIsNone(extra["path"])
        for k, v in got["tools"].items():
            if v is not None:
                self.assertEqual(v, k)
                self.assertNotIn("/", v)
                self.assertNotIn("\\", v)
        self.assertIsInstance(got["upscale"]["found"], bool)
        self.assertIsNone(got["lengths"]["tool"])

        # PC-only settings are rejected with 400.
        for bad in (
            {"keep_running": True},
            {"start_at_login": True},
            {"upscale_banners": True},
            {"upscale_style": "anime"},
            {"update_check": True},
            {"update_vpn_only": False},
            {"update_channel": "unstable"},
            {"vpn_warn": False},
            {"aniskip_vpn_warn": False},
            {"measure_lengths": False},
            {"mpv_keys": {}},
            {"mpv_keys2": {}},
            {"mpv_cache": "unlimited"},
            {"mpv_thumb": "off"},
            {"mpv_design": "off"},
            {"mpv_look": "minimal"},
        ):
            self.assertEqual(self.req("POST", "/api/settings", bad, cookie=cookie)[0], 400, bad)

        # Phone-safe settings still work and their response stays redacted.
        for ok in (
            {"hide_spoilers": True},
            {"hide_spoilers": False},
            {"phone_play_both": False},
            {"mpv_sub_easy_read": "on"},
            {"mpv_sub_easy_read": "off"},
            {"mpv_sub_er_anchors": "bigger"},
            {"tour_done": True},
            {"play_tip_done": True},
        ):
            st, _, raw = self.req("POST", "/api/settings", ok, cookie=cookie)
            self.assertEqual(st, 200, ok)
            resp = json.loads(raw)
            self.assertIsNone(resp["data_dir"])
            self.assertIsNone(resp["config_path"])
            self.assertIsNone(resp["library_root"])

    def test_remote_subtitles_update_allows_delay_but_blocks_label(self):
        from animehub import subtitles
        sub = subtitles.add_subtitle(subtitles.aid_slot(4242, 1), "ep1.srt",
                                     b"1\n00:00:01,000 --> 00:00:02,000\nHi\n")
        self.addCleanup(subtitles.remove_ids, [sub["id"]])
        code = remote.new_code()
        _, h, _ = self.req("GET", f"/pair?c={code}")
        cookie = h["Set-Cookie"].split(";")[0]

        st, _, _ = self.req("POST", "/api/subtitles/update", {"id": sub["id"], "label": "Hacked"}, cookie=cookie)
        self.assertEqual(st, 403)
        self.assertEqual(subtitles.get(sub["id"])["label"], sub["label"])

        st, _, raw = self.req("POST", "/api/subtitles/update", {"id": sub["id"], "delay": 1.25}, cookie=cookie)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["subtitle"]["delay"], 1.25)

    def test_android_qr_link_offers_the_app_first(self):
        """One QR for both: an Android browser gets "Open in the app" or
        "Use in this browser", and the code stays unused until one pairs."""
        android = "Mozilla/5.0 (Linux; Android 15; SM-S921B) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"
        code = remote.new_code()
        st, h, body = self.req("GET", f"/pair?c={code}", ua=android)
        self.assertEqual(st, 200)
        self.assertNotIn("Set-Cookie", h)
        page = body.decode()
        self.assertIn("Open in the app", page)
        self.assertIn("Use in this browser", page)
        self.assertIn("Android version", page)
        self.assertIn(f"intent://pair?a=192.168.1.20%3A8788&amp;c={code}#Intent;scheme=animehub;"
                      f"package={remote.APP_PACKAGE};", page)
        self.assertIsNotNone(remote.code_info())  # not used up
        # The browser button pairs with the same code.
        st, h, body = self.req("POST", "/api/remote/pair", {"code": code}, ua=android)
        got = json.loads(body)
        self.assertEqual((st, got.get("ok")), (200, True))
        self.assertTrue(isinstance(got.get("name"), str) and got["name"])
        self.assertEqual(remote.devices()[-1]["name"], "Android phone")
        # Used now: the link only says so.
        st, _, body = self.req("GET", f"/pair?c={code}", ua=android)
        self.assertIn(b"run out", body)

    def test_android_link_wrong_codes_count(self):
        code = remote.new_code()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(remote.CODE_TRIES):
            self.assertIn(b"run out", self.req("GET", f"/pair?c={wrong}", ua="Linux; Android 14")[2])
        self.assertIsNone(remote.code_info())

    def test_the_app_and_other_phones_pair_at_once(self):
        for ua in ("AnimeHub-App/0.5 (sync) Android", "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"):
            code = remote.new_code()
            st, h, _ = self.req("GET", f"/pair?c={code}", ua=ua)
            self.assertEqual((st, h.get("Location")), (302, "/"), ua)

    def test_app_link_keeps_the_host_clean(self):
        link = remote.app_link('192.168.1.20:8788"><script>', "123456")
        self.assertTrue(link.startswith("intent://pair?a=&c=123456#Intent;"))
        self.assertTrue(remote.app_link("[fd00::5]:8789", "1").startswith("intent://pair?a=%5Bfd00%3A%3A5%5D%3A8789&"))

    def test_typed_code_pairs(self):
        code = remote.new_code()
        st, _, body = self.req("POST", "/api/remote/pair", {"code": "000000" if code != "000000" else "111111"})
        self.assertEqual(st, 400)
        st, h, body = self.req("POST", "/api/remote/pair", {"code": code})
        got = json.loads(body)
        self.assertEqual((st, got.get("ok")), (200, True))
        self.assertTrue(isinstance(got.get("name"), str) and got["name"])
        self.assertTrue(h["Set-Cookie"].startswith(remote.COOKIE + "="))

    def test_main_server_has_no_pairing_back_door(self):
        """The 127.0.0.1 server never sets phone cookies or reports a phone."""
        self.assertIsNone(server.Handler.remote_device)


class Controls(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.marker = Path(tempfile.mkdtemp()) / "sock"

        def ipc(sock, cmd, timeout=2.0):
            self.sent.append(cmd)
            data = {"time-pos": 61.0, "duration": 1440.0, "pause": True, "volume": 80.0,
                    "track-list": [{"id": 1, "type": "audio", "lang": "jpn", "selected": True}]}
            return {"data": data.get(cmd[1])} if cmd[0] == "get_property" else {"error": "success"}

        patcher = patch.object(player, "mpv_ipc", ipc)
        patcher.start()
        self.addCleanup(patcher.stop)
        with player._active_lock:
            player._active.clear()
        self.addCleanup(player._active.clear)

    def play(self):
        player._active["ep"] = {"proc": None, "ep_id": "ep", "sock": str(self.marker)}

    def test_nothing_playing(self):
        self.assertEqual(player.control("toggle"), {"error": "nothing is playing"})

    def test_values_are_checked(self):
        self.play()
        self.assertIn("error", player.control("dance"))
        self.assertIn("error", player.control("seek", "10"))
        self.assertIn("error", player.control("seek", True))
        self.assertIn("error", player.control("sub", "1"))
        self.assertIn("error", player.control("audio", "no"))
        self.assertEqual(self.sent, [])

    def test_buttons_reach_mpv(self):
        self.play()
        r = player.control("toggle")
        self.assertEqual(self.sent[0], ["cycle", "pause"])
        self.assertEqual((r["position"], r["paused"], r["volume"]), (61.0, True, 80.0))
        self.assertEqual(r["tracks"]["audio"][0]["lang"], "jpn")
        player.control("seek", -10)
        player.control("seek_to", -5)
        player.control("volume", 400)
        player.control("sub", "no")
        player.control("audio", 2)
        cmds = [c for c in self.sent if c[0] != "get_property"]
        self.assertEqual(cmds[1:], [["seek", -10, "relative+exact"], ["seek", 0, "absolute"],
                                    ["set_property", "volume", 130], ["set_property", "sid", "no"],
                                    ["set_property", "aid", 2]])
        self.assertEqual(player._active["ep"]["paused"], True)  # /api/now shows it

    def test_speed_timing_and_stop_after(self):
        self.play()
        player.control("speed", 9)
        player.control("sub_delay", -0.44)
        cmds = [c for c in self.sent if c[0] != "get_property"]
        self.assertEqual(cmds, [["set_property", "speed", 4.0], ["set_property", "sub-delay", -0.44]])
        self.assertEqual(player._speed["value"], 4.0)  # later episodes start with it
        player._speed["value"] = 1.0
        self.assertIn("error", player.control("stop_after", "yes"))
        self.assertEqual(player.control("stop_after", True), {"ok": True, "stop_after": True})
        self.assertTrue(player._active["ep"]["stop_after"])

    def test_skip_jumps_past_the_opening(self):
        self.play()
        self.assertIn("error", player.control("skip"))  # no ranges known
        player._active["ep"]["segments"] = [{"kind": "op", "start": 50.0, "end": 140.0}]
        player.control("skip")  # time-pos 61 is inside
        self.assertIn(["seek", 140.0, "absolute"], self.sent)
        player._active["ep"]["segments"] = [{"kind": "ed", "start": 30.0, "end": 1440.0, "finish": True}]
        self.sent.clear()
        self.assertEqual(player.control("skip"), {"ok": True})  # nothing after it: finishes like Enter
        self.assertIn(["quit"], self.sent)
        self.assertTrue(player.system.ipc_marker(str(self.marker)).exists())

    def test_next_finishes_the_episode(self):
        self.play()
        self.assertEqual(player.control("next"), {"ok": True})
        self.assertEqual(self.sent, [["quit"]])
        self.assertTrue(player.system.ipc_marker(str(self.marker)).exists())


if __name__ == "__main__":
    unittest.main()


class ReviewFixes(unittest.TestCase):
    """M4, M5, L16, L17: the Wi-Fi door under load and odd input."""

    def setUp(self):
        forget()
        self.addCleanup(forget)
        with patch.object(config, "REMOTE_PORT", 0):
            self.assertTrue(remote.start(server.RemoteHandler))
        self.port = remote._listener["server"].server_address[1]

    def raw(self, method, path, body=b"", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body or None, headers={"Host": "192.168.1.20:8790", **(headers or {})})
        r = c.getresponse()
        out = (r.status, r.read())
        c.close()
        return out

    def cookie(self):
        token = remote.pair(remote.new_code(), "Android")
        return f"{remote.COOKIE}={token}"

    def test_pairing_with_bad_utf8_is_a_400(self):
        st, body = self.raw("POST", "/api/remote/pair", b'{"code": "\xff\xfe"}',
                            {"Content-Type": "application/json"})
        self.assertEqual(st, 400)
        self.assertIn(b"Wrong or expired code", body)

    def test_a_phone_gets_no_internals_in_a_500(self):
        cookie = self.cookie()
        with patch.object(server.library, "full_library", side_effect=RuntimeError("/home/secret/path")):
            st, body = self.raw("GET", "/api/library", headers={"Cookie": cookie})
        self.assertEqual(st, 500)
        self.assertEqual(json.loads(body), {"error": "Internal server error"})

    def test_too_many_connections_get_a_503(self):
        sem = threading.BoundedSemaphore(1)
        sem.acquire()  # the one slot is taken
        with patch.object(remote._listener["server"], "slots", sem):
            self.assertEqual(self.raw("GET", "/pair")[0], 503)
            sem.release()
            self.assertEqual(self.raw("GET", "/pair")[0], 200)
            # The answer can arrive just before its thread gives the slot back.
            deadline = time.time() + 5
            while not sem.acquire(blocking=False):
                self.assertLess(time.time(), deadline, "the finished request gave its slot back")
                time.sleep(0.01)

    def test_a_trickling_client_cannot_hold_the_listener(self):
        """D1-delta-3: the busy answer's drain runs on the accept loop; a
        client sending a byte now and then must not keep it there."""
        class Trickle:
            def sendall(self, data): pass
            def shutdown(self, how): pass
            def settimeout(self, t): pass
            def close(self): pass
            def recv(self, n):
                time.sleep(0.05)
                return b"x"
        sem = threading.BoundedSemaphore(1)
        sem.acquire()
        with patch.object(remote._listener["server"], "slots", sem):
            t = threading.Thread(target=remote._listener["server"].process_request,
                                 args=(Trickle(), ("192.168.2.50", 5000)), daemon=True)
            t.start()
            t.join(3)
        self.assertFalse(t.is_alive())

    def test_removing_a_phone_forgets_when_it_was_seen(self):
        token = remote.pair(remote.new_code(), "Android")
        dev = remote.device_of(f"{remote.COOKIE}={token}")
        self.assertIn(dev, remote._seen)
        remote.remove(dev)
        self.assertNotIn(dev, remote._seen)

    def test_stop_right_after_start_returns(self):
        remote.stop()
        with patch.object(config, "REMOTE_PORT", 0):
            for _ in range(3):
                self.assertTrue(remote.start(server.RemoteHandler))
                t = threading.Thread(target=remote.stop, daemon=True)
                t.start()
                t.join(5)
                self.assertFalse(t.is_alive())

    def test_removing_phone_or_stopping_remote_cuts_open_sockets(self):
        """S5-1: revoking a device or turning the remote off shuts down live sockets."""
        class FakeSock:
            def __init__(self):
                self.shut = []
            def shutdown(self, how):
                self.shut.append(how)
        s1, s2 = FakeSock(), FakeSock()
        remote.register_conn(s1)
        remote.register_conn(s2)
        try:
            remote.bind_conn(s1, 101)
            remote.bind_conn(s2, 202)
            self.assertTrue(remote.conn_ok(s1))
            remote.remove(101)
            self.assertFalse(remote.conn_ok(s1))
            self.assertTrue(remote.conn_ok(s2))
            self.assertEqual(len(s1.shut), 1)
            self.assertEqual(s2.shut, [])
            remote.stop()
            self.assertFalse(remote.conn_ok(s2))
            self.assertEqual(len(s2.shut), 1)
        finally:
            remote.unregister_conn(s1)
            remote.unregister_conn(s2)

    def test_file_name_refuses_windows_reserved_device_names(self):
        """S5-3: DOS device names like CON / CON.woff2 / NUL must be rejected."""
        for bad in ("CON", "con", "CON.woff2", "nul.jpg", "PRN.png", "AUX", "COM1.woff2",
                    "lpt3.jpg", "CONIN$", "CONOUT$.txt", "poster.jpg.", "poster.jpg "):
            self.assertIsNone(server.file_name(f"/img/{bad}"), bad)
        for good in ("stream-21.jpg", "console.woff2", "nullify.png", "icon-192.png"):
            self.assertEqual(server.file_name(f"/img/{good}"), good)

    def test_main_listener_blocks_cross_site_get_and_sets_corp_on_art(self):
        """S5-2: non-navigation cross-site GETs return 403 on the local listener;
        navigations stay allowed, and art routes carry CORP: same-origin."""
        from http.server import ThreadingHTTPServer
        from animehub import alpics
        config.POSTERS.mkdir(parents=True, exist_ok=True)
        config.EPIMGS.mkdir(parents=True, exist_ok=True)
        (config.POSTERS / "s52.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        (config.EPIMGS / "e52.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        srv.daemon_threads = True
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        def raw_get(path, extra=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            h = {"Host": f"127.0.0.1:{config.PORT}", **(extra or {})}
            c.request("GET", path, headers=h)
            r = c.getresponse()
            body = r.read()
            hdrs = dict(r.getheaders())
            c.close()
            return r.status, hdrs, body
        # Cross-site image / API probe is blocked with 403.
        self.assertEqual(raw_get("/img/s52.jpg", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors"})[0], 403)
        self.assertEqual(raw_get("/api/now", {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors"})[0], 403)
        # Top-level navigation (e.g. clicking a bookmark or OAuth return) stays 200.
        self.assertEqual(raw_get("/", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})[0], 200)
        # Same-origin art routes carry Cross-Origin-Resource-Policy: same-origin (200, 304, 302).
        st, h, _ = raw_get("/img/s52.jpg", {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "no-cors"})
        self.assertEqual(st, 200)
        self.assertEqual(h.get("Cross-Origin-Resource-Policy"), "same-origin")
        st304, h304, _ = raw_get("/img/s52.jpg", {"Sec-Fetch-Site": "same-origin", "If-None-Match": h["ETag"]})
        self.assertEqual(st304, 304)
        self.assertEqual(h304.get("Cross-Origin-Resource-Policy"), "same-origin")
        st_ep, h_ep, _ = raw_get("/epimg/e52.jpg", {"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(st_ep, 200)
        self.assertEqual(h_ep.get("Cross-Origin-Resource-Policy"), "same-origin")
        st_ep304, h_ep304, _ = raw_get("/epimg/e52.jpg", {"Sec-Fetch-Site": "same-origin", "If-None-Match": h_ep["ETag"]})
        self.assertEqual(st_ep304, 304)
        self.assertEqual(h_ep304.get("Cross-Origin-Resource-Policy"), "same-origin")
        with patch.object(alpics, "source", return_value="https://s4.anilist.co/file/anilistcdn/media/x.png"), \
                patch.object(alpics, "copy", return_value=None):
            st_al, h_al, _ = raw_get("/alpic/x.png", {"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(st_al, 302)
        self.assertEqual(h_al.get("Cross-Origin-Resource-Policy"), "same-origin")
