"""Decision 88: the Android app runs ani-cli in the user's Termux. A fake
Termux runs each job with the local bash, and a fake ani-cli calls the
hub's menu helper and player the way the real one does, so the whole trip
is checked: the hub's scripts go in, ani-cli's files come back."""

import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401
from animehub import android, anicli, downloader, phoneplay, prepare, settings, streaming, system, update

FAKE_ANICLI = r"""#!/bin/sh
# fake ani-cli for the tests: the settings and menus the hub checks for
# ANI_CLI_MENU ANI_CLI_PLAYER_FLAGS ANI_CLI_PLAYER ANI_CLI_MODE ANI_CLI_QUALITY
version_number="5.2.0"
printf '%s\n' "$*" >"$TMPDIR/args-seen"
env >"$TMPDIR/env-seen"
printf '1 Sousou no Frieren\n2 Sousou no Frieren Movie\n' | "$ANI_CLI_MENU" "Select anime: " >/dev/null \
  || { printf '\033[1;31mInvalid anime selection\033[0m\n' >&2; exit 1; }
printf '1\n2\n3\n' | "$ANI_CLI_MENU" "Select episode: " >/dev/null
case "$ANI_CLI_PLAYER" in
  debug) printf 'All links:\nhttps://video.invalid/1080/index.m3u8\n' ;;
  *mpv*) "$ANI_CLI_PLAYER" --referrer=https://ref.invalid/ --sub-file=https://video.invalid/en.vtt \
            --force-media-title="Frieren Episode 1" https://video.invalid/1080/index.m3u8 ;;
  *) echo "player picked by name: $ANI_CLI_PLAYER" >&2; exit 3 ;;
esac
"""


class FakeTermux:
    """Runs a job the way Termux would: bash, its own PATH and TMPDIR, none of
    the app's environment. `refuse` answers like Termux turning a job away."""

    def __init__(self, root, anicli=True):
        self.root = Path(root)
        self.bin = self.root / "usr" / "bin"
        self.tmp = self.root / "tmp"
        self.bin.mkdir(parents=True)
        self.tmp.mkdir()
        # Termux's own tools, not this machine's PATH (which may hold a real ani-cli)
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for tool in ("sh", "bash", "base64", "mktemp", "cat", "rm", "chmod", "mv", "env", "awk", "grep", "sed"):
            found = shutil.which(tool)
            if found:
                (self.tools / tool).symlink_to(found)
        if anicli:
            p = self.bin / "ani-cli"
            p.write_text(FAKE_ANICLI)
            p.chmod(0o755)
        self.refuse = None
        self.jobs = []

    def __call__(self, script, timeout):
        self.jobs.append(script)
        if self.refuse:
            return -1, "", "", self.refuse
        env = {"PATH": f"{self.bin}:{self.tools}", "TMPDIR": str(self.tmp), "HOME": str(self.root)}
        r = subprocess.run([str(self.tools / "bash"), "-c", script], env=env, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr, ""


def setUpModule():
    support.use_library(support.case("aot"))  # a database for the settings ani-cli runs read


LINK = {"query": "frieren", "title": "Sousou no Frieren", "mode": "sub"}


@unittest.skipIf(system.WINDOWS, "the phone runs Linux code; the fake Termux needs bash and POSIX paths")
class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp(prefix="termux-")
        self.addCleanup(shutil.rmtree, d, True)
        self.termux = FakeTermux(d)
        for target, attr, value in ((system, "ANDROID", True), (android, "transport", self.termux),
                                    (android, "TERMUX_SH", "/bin/sh")):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        android.anicli_copy().unlink(missing_ok=True)
        self.addCleanup(android.anicli_copy().unlink, True)
        android._last.update(ts=float("-inf"), problem="")
        anicli._anicli_checks.clear()


class TermuxAniCli(Base):
    def test_the_script_is_read_from_termux(self):
        self.assertTrue(android.fetch_anicli(force=True))
        self.assertEqual(anicli.anicli_path(), str(android.anicli_copy()))
        self.assertEqual(anicli.anicli_version(), "5.2.0")
        self.assertTrue(anicli.anicli_check()["ok"])
        st = anicli.anicli_status()
        self.assertFalse(st["can_get"])  # no "Get ani-cli" button: Termux updates it
        self.assertEqual(st["needs"], [])  # curl and friends come with Termux's package

    def test_menus_go_through_the_hubs_helper(self):
        found = anicli.anicli_search("frieren")
        self.assertEqual([r["title"] for r in found["results"]], ["Sousou no Frieren", "Sousou no Frieren Movie"])
        self.assertTrue(any('"$T/"' in job for job in self.termux.jobs))  # the helper went across

    def test_the_phone_player_gets_link_referrer_and_subtitles(self):
        got, msg = phoneplay._run_capture(LINK, "1", "sub")
        self.assertIsNone(msg)
        self.assertEqual(got, {"url": "https://video.invalid/1080/index.m3u8", "referrer": "https://ref.invalid/",
                               "subs": ["https://video.invalid/en.vtt"]})
        # ani-cli picks its player by name (*mpv*): the copy kept it
        self.assertIn("anicli-mpv-phone.sh", (self.termux.tmp / "env-seen").read_text())

    def test_only_ani_clis_settings_cross_over(self):
        with mock.patch.dict("os.environ", {"SECRET_APP_THING": "x", "PATH": "/app/bin"}):
            anicli.anicli_search("frieren")
        seen = (self.termux.tmp / "env-seen").read_text()
        self.assertNotIn("SECRET_APP_THING", seen)
        self.assertNotIn("/app/bin", seen)
        self.assertIn("ANI_CLI_MODE=", seen)

    def test_odd_titles_reach_ani_cli_as_one_argument(self):
        anicli.anicli_search("frieren's \"journey\" $(rm -rf ~)")
        self.assertEqual((self.termux.tmp / "args-seen").read_text().strip(), "frieren's \"journey\" $(rm -rf ~)")

    def test_nothing_is_left_in_termux(self):
        anicli.anicli_search("frieren")
        self.assertEqual(sorted(p.name for p in self.termux.tmp.iterdir()), ["args-seen", "env-seen"])

    def test_ani_clis_own_error_reaches_the_page(self):
        with self.assertRaises(anicli.AniCliError) as e:
            anicli.anicli_episodes({"query": "frieren", "title": "Not a real title"})
        self.assertIn("no longer finds", str(e.exception))

    def test_readonly_scripts_are_not_sent_back_or_overwritten(self):
        menu = Path(anicli.anicli_menu_helper())
        player = Path(prepare.player_script("anicli-mpv-phone.sh", phoneplay.CAPTURE_SH))
        out = Path(self.termux.tmp) / "capture.txt"
        menu_before = menu.read_bytes()
        player_before = player.read_bytes()
        script, files = android.job_script(
            ["-q", "1080", "frieren"],
            {"ANI_CLI_MENU": str(menu), "ANI_CLI_PLAYER": str(player), "HUB_ANICLI_PHONE_OUT": str(out)},
            want_stdout=False,
        )
        self.assertEqual([local for local, _ in files], [str(out)])
        self.assertNotIn("@@FILE 1-anicli-menu.sh", script)
        self.assertNotIn("@@FILE 2-anicli-mpv-phone.sh", script)
        # Even a full run leaves both local scripts untouched.
        got, msg = phoneplay._run_capture(LINK, "1", "sub")
        self.assertIsNone(msg)
        self.assertIsNotNone(got)
        self.assertEqual(menu.read_bytes(), menu_before)
        self.assertEqual(player.read_bytes(), player_before)

    def test_invalid_env_keys_skipped_and_file_markers_quoted(self):
        odd_out = Path(self.termux.tmp) / "$(touch pwned)"
        script, _ = android.job_script(
            ["frieren"],
            {
                "ANI_CLI_OK": "1",
                "HUB_ANICLI_BAD;id": "x",
                "ANI_CLI_BAD=1": "y",
                "HUB_ANICLI_OUT": str(odd_out),
            },
            want_stdout=False,
        )
        self.assertIn("export ANI_CLI_OK=1", script)
        self.assertNotIn("HUB_ANICLI_BAD", script)
        self.assertNotIn("ANI_CLI_BAD", script)
        self.assertIn("echo '@@FILE 1-$(touch pwned)'", script)

    def test_parse_job_handles_corrupt_base64(self):
        code, files, missing = android.parse_job(
            "@@RC 0\n@@FILE ok\naGVsbG8=\n@@FILE odd\nabc\n@@FILE empty\n\n"
        )
        self.assertEqual(code, 0)
        self.assertFalse(missing)
        self.assertEqual(files, {"ok": b"hello", "empty": b""})

    def test_finish_uses_unique_temp_file_and_cleans_up_on_error(self):
        out = Path(self.termux.tmp) / "out.txt"
        run = object.__new__(android.TermuxRun)
        run._files = [(str(out), "1-out.txt")]
        run._out = run._err = b""
        run._code = 1
        seen_tmps = []
        real_replace = android.os.replace

        def spy_replace(src, dst):
            seen_tmps.append(src)
            return real_replace(src, dst)

        with mock.patch.object(android.os, "replace", side_effect=spy_replace):
            run._finish(0, "@@RC 0\n@@FILE 1-out.txt\naGVsbG8=\n", "", "")
        self.assertEqual(out.read_bytes(), b"hello")
        self.assertEqual(len(seen_tmps), 1)
        self.assertNotEqual(seen_tmps[0], str(out) + ".termux")
        self.assertTrue(seen_tmps[0].endswith(".tmp"))
        self.assertFalse(Path(seen_tmps[0]).exists())

        with mock.patch.object(android.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                run._finish(0, "@@RC 0\n@@FILE 1-out.txt\naGVsbG8=\n", "", "")
        self.assertEqual(list(self.termux.tmp.glob("out.txt.*.tmp")), [])

    def test_java_transport_drops_timed_out_request(self):
        import sys
        import types

        class FakeBridge:
            dropped = []

            @classmethod
            def run(cls, script):
                return 42

            @classmethod
            def result(cls, rid):
                return None

            @classmethod
            def drop(cls, rid):
                cls.dropped.append(rid)

        fake_java = types.ModuleType("java")
        fake_java.jclass = lambda name: FakeBridge
        with mock.patch.dict(sys.modules, {"java": fake_java}):
            rc, out, err, msg = android._java_transport("echo hi", 0.05)
        self.assertEqual(rc, -1)
        self.assertIn("did not answer", msg)
        self.assertEqual(FakeBridge.dropped, [42])


class TermuxSetup(Base):
    def test_termux_refusing_other_apps_names_the_fix(self):
        android.fetch_anicli(force=True)
        self.termux.refuse = ("Error: RunCommandService requires `allow-external-apps` property to be set "
                              "to `true` in `~/.termux/termux.properties` file.")
        got, msg = phoneplay._run_capture(LINK, "1", "sub")
        self.assertIsNone(got)
        self.assertEqual(msg, android.NOT_ALLOWED)
        self.assertEqual(streaming.friendly_stream_error(msg, "E1"), android.NOT_ALLOWED)

    def test_no_permission_yet(self):
        android.fetch_anicli(force=True)
        self.termux.refuse = "no-permission"
        with self.assertRaises(anicli.AniCliError) as e:
            anicli.anicli_search("frieren")
        self.assertIn(android.NO_PERMISSION, str(e.exception))

    def test_android_refusing_to_start_termux(self):
        self.termux.refuse = ("java.lang.IllegalStateException: Not allowed to start service Intent "
                              "{ act=com.termux.RUN_COMMAND }: app is in background")
        with self.assertRaises(anicli.AniCliError) as e:
            anicli.anicli_search("frieren")
        self.assertEqual(str(e.exception), android.NOT_STARTED)

    def test_no_termux_at_all(self):
        self.termux.refuse = "no-termux"
        with self.assertRaises(anicli.AniCliError) as e:
            anicli.anicli_search("frieren")
        self.assertEqual(str(e.exception), android.NO_TERMUX)

    def test_termux_without_ani_cli(self):
        (self.termux.bin / "ani-cli").unlink()
        self.assertFalse(android.fetch_anicli(force=True))
        self.assertEqual(android.problem(), android.NO_ANICLI)
        with self.assertRaises(anicli.AniCliError) as e:
            anicli.anicli_search("frieren")
        self.assertEqual(str(e.exception), android.NO_ANICLI)

    def test_ani_cli_removed_after_the_copy_was_made(self):
        android.fetch_anicli(force=True)
        (self.termux.bin / "ani-cli").unlink()
        got, msg = phoneplay._run_capture(LINK, "1", "sub")
        self.assertIsNone(got)
        self.assertEqual(msg, android.NO_ANICLI)

    def test_a_late_termux_is_found_without_a_restart(self):
        self.termux.refuse = "no-permission"  # first start: the permission prompt is still open
        self.assertIsNone(anicli.anicli_path())
        self.termux.refuse = None
        android._last["ts"] = time.monotonic() - 21  # 20 s later
        self.assertEqual(anicli.anicli_path(), str(android.anicli_copy()))

    def test_termux_is_not_asked_over_and_over(self):
        self.termux.refuse = "no-termux"
        for _ in range(5):
            anicli.anicli_path()
        self.assertEqual(len(self.termux.jobs), 1)

    def test_a_failed_fetch_keeps_the_old_copy(self):
        android.fetch_anicli(force=True)
        self.termux.refuse = "no-termux"
        self.assertTrue(android.fetch_anicli(force=True))
        self.assertEqual(anicli.anicli_version(), "5.2.0")

    def test_termux_upgrade_lifts_outdated_without_restart(self):
        p = self.termux.bin / "ani-cli"
        p.write_text(FAKE_ANICLI.replace('version_number="5.2.0"', 'version_number="5.1.0"'))
        android.fetch_anicli(force=True)
        self.assertTrue(anicli.anicli_outdated())
        # User upgrades ani-cli in Termux while the app stays open.
        p.write_text(FAKE_ANICLI)
        android._last["ts"] = time.monotonic() - 21
        found = anicli.anicli_search("frieren")
        self.assertEqual(anicli.anicli_version(), "5.2.0")
        self.assertEqual(found["results"][0]["title"], "Sousou no Frieren")


class AndroidRules(Base):
    def test_no_mpv_to_prepare(self):
        with mock.patch.object(prepare.threading, "Timer") as timer:
            prepare.request("k", LINK, "1", "sub", None, {})
        timer.assert_not_called()

    def test_no_downloads_yet(self):
        self.assertIn("error", downloader.download_enqueue(1, ["1"]))

    def test_get_ani_cli_points_to_termux(self):
        self.assertIn("Termux", anicli.fetch_anicli()["error"])


class AndroidVpn(Base):
    def test_no_vpn_means_the_warning_shows(self):
        with mock.patch.object(android, "vpn_probe", return_value=""):
            self.assertEqual(settings.vpn_status(), {"active": False, "iface": None, "known": True})
            self.assertFalse(settings.site_ok())  # nothing reaches the site before a click

    def test_a_vpn_is_seen(self):
        with mock.patch.object(android, "vpn_probe", return_value="tun0"):
            self.assertEqual(settings.vpn_status(), {"active": True, "iface": "tun0", "known": True})

    def test_a_failed_check_says_it_cannot_tell(self):
        with mock.patch.object(android, "vpn_probe", side_effect=RuntimeError("no context")):
            self.assertFalse(settings.vpn_status()["known"])

    def test_cloudflare_plain_curl_in_termux_reports_vpn_block_not_settings(self):
        """Termux runs ani-cli with plain curl, so Cloudflare blocks always
        print 'Try installing curl-impersonate'. Android must check the phone's
        VPN status and never send the user to a nonexistent Settings option."""
        p = self.termux.bin / "ani-cli"
        p.write_text(
            '#!/bin/sh\n'
            '# ANI_CLI_MENU ANI_CLI_PLAYER_FLAGS ANI_CLI_PLAYER ANI_CLI_MODE ANI_CLI_QUALITY\n'
            '# Select anime Select episode\n'
            'version_number="5.2.0"\n'
            'printf \'\\033[1;31mBlocked by cloudflare. Try installing curl-impersonate\\033[0m\\n\' >&2\n'
            'exit 1\n'
        )
        p.chmod(0o755)
        android.fetch_anicli(force=True)
        got, msg = phoneplay._run_capture(LINK, "1", "sub")
        self.assertIsNone(got)
        with mock.patch.object(android, "vpn_probe", return_value="tun0"):
            self.assertEqual(streaming.friendly_stream_error(msg, "E1"), streaming.VPN_BLOCKED)
            with self.assertRaises(anicli.AniCliError) as e:
                anicli.anicli_search("frieren")
            self.assertEqual(streaming.reach_error(str(e.exception)), streaming.VPN_BLOCKED)
        with mock.patch.object(android, "vpn_probe", return_value=""):
            plain = streaming.friendly_stream_error(msg, "E1")
            self.assertEqual(plain, "The streaming site is blocking requests right now — try again later.")
            self.assertNotIn("curl-impersonate", plain)
            self.assertNotIn("Settings", plain)


class AndroidFiles(Base):
    def test_the_picker_opens_on_the_phones_storage(self):
        self.assertEqual(system.browse_start(), system.ANDROID_STORAGE)
        with mock.patch.object(system.Path, "iterdir", return_value=iter([])), \
             mock.patch.object(system.Path, "is_dir", return_value=True):
            self.assertEqual(system.browse_places()[0], ("Phone", system.ANDROID_STORAGE))

    def test_file_access_comes_from_android(self):
        with mock.patch.object(android, "files_probe", return_value=False):
            self.assertFalse(settings.settings_payload()["files_ok"])
        with mock.patch.object(android, "files_probe", return_value=True):
            self.assertTrue(settings.settings_payload()["files_ok"])
        with mock.patch.object(android, "files_probe", side_effect=RuntimeError("no context")):
            self.assertFalse(android.files_ok())


class AndroidUpdates(Base):
    APK = {"name": "AnimeHub-android.apk", "digest": "sha256:" + "ab" * 32,
           "browser_download_url": update.DOWNLOADS + "unstable/AnimeHub-android.apk"}

    def releases(self):
        return [{"tag_name": "unstable", "body": "notes\n<!-- build 900 0123456789abcdef0123456789abcdef01234567 2026-11-12T10:00:00Z -->",
                 "html_url": "https://github.com/Elias8832/AnimeHub/releases/tag/unstable", "assets": [self.APK]},
                {"tag_name": "v0.4", "published_at": "2026-10-31T00:00:00Z", "assets": []}]

    def test_the_app_updates_with_its_apk(self):
        self.assertEqual(update.kind(), "android")
        found = update.pick_unstable(self.releases(), "0.4", {"number": 800, "commit": "x"}, "android")
        self.assertEqual(found["download"], self.APK["browser_download_url"])
        self.assertEqual(found["sha256"], "ab" * 32)
        self.assertTrue(update.installable(found, "android"))

    def test_a_release_without_an_apk_is_not_offered(self):
        rel = self.releases()
        rel[0]["assets"] = []
        self.assertIsNone(update.pick_unstable(rel, "0.4", {"number": 800, "commit": "x"}, "android"))

    def run_apk(self, head):
        handed = []

        def fetch(found, path, share=99):
            Path(path).write_bytes(head + b"rest")
            return head

        with mock.patch.object(update, "_fetch", fetch), mock.patch.object(update, "apk_installer", handed.append):
            update._apk({"download": "x", "sha256": "y"})
        return handed, dict(update._job)

    def test_a_checked_apk_goes_to_androids_installer(self):
        handed, job = self.run_apk(b"PK\x03\x04")
        self.assertEqual(handed, [update.apk_path()])
        self.assertEqual(job["state"], "done")
        self.assertFalse(update.apk_path().exists())

    def test_anything_else_is_refused(self):
        handed, job = self.run_apk(b"<html")
        self.assertEqual(handed, [])
        self.assertEqual(job["state"], "failed")
        self.assertFalse(update.apk_path().exists())


class OnlyTheAppsPage(Base):
    """Any app on the phone can reach 127.0.0.1: the hub answers only the
    app's own page, which carries this start's secret as a cookie."""

    def setUp(self):
        super().setUp()
        import threading
        from animehub import server
        from animehub.config import config
        self.srv = system.http_server_class()(("127.0.0.1", 0), server.Handler)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.host = f"127.0.0.1:{config.PORT}"
        p = mock.patch.dict("os.environ", {"ANIMEHUB_APP_KEY": "k" * 64})
        p.start()
        self.addCleanup(p.stop)

    def get(self, cookie=None):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_address[1]}/api/now", headers={"Host": self.host})
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_the_apps_page_gets_in(self):
        self.assertEqual(self.get("animehub_app=" + "k" * 64), 200)

    def test_other_apps_do_not(self):
        self.assertEqual(self.get(), 403)
        self.assertEqual(self.get("animehub_app=guess"), 403)
        self.assertEqual(self.get("animehub_app=" + "k" * 63), 403)
        self.assertEqual(self.get('animehub_app="unclosed'), 403)

    def test_the_pc_needs_no_cookie(self):
        with mock.patch.object(system, "ANDROID", False):
            self.assertEqual(self.get(), 200)


class NotAndroid(unittest.TestCase):
    def test_the_pc_never_asks_termux(self):
        self.assertFalse(system.ANDROID)
        with mock.patch.object(android, "transport", side_effect=AssertionError("Termux on the PC")):
            anicli.anicli_status()
            anicli.anicli_version()


class VersionCode(unittest.TestCase):
    """A test APK built on the PC installs over the official one, and the
    official build after its merge installs over the test APK: both count
    commits. The run number lagged the commit count (508 vs 590), so Android
    called the official app a downgrade and wanted it uninstalled first."""

    def test_commit_count_comes_before_the_run_number(self):
        gradle = (support.ROOT / "android" / "app" / "build.gradle").read_text(encoding="utf-8")
        self.assertLess(gradle.index('"rev-list", "--count", "HEAD"'), gradle.index("GITHUB_RUN_NUMBER"))

    def test_ci_checks_out_the_whole_history(self):
        ci = (support.ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        job = ci[ci.index("\n  android:"):]
        job = job[:job.index("assembleRelease")]
        self.assertIn("fetch-depth: 0", job)


class AppJava(unittest.TestCase):
    """The app's Java side (TODO 313): no Android SDK in the test run, so the
    source is read for the parts that keep these bugs away."""

    def java(self, name):
        return (support.ROOT / "android" / "app" / "src" / "main" / "java" / "io" / "github" / "elias8832"
                / "animehub" / (name + ".java")).read_text(encoding="utf-8")

    def body(self, src, start):
        """`src` from `start` to the end of that method or block."""
        i = src.index(start)
        depth, j = 0, src.index("{", i)
        while True:
            depth += {"{": 1, "}": -1}.get(src[j], 0)
            if depth == 0:
                return src[i:j + 1]
            j += 1

    def test_a_dead_processs_termux_answer_is_not_taken(self):
        # Ids start again in every process: an answer intent carries this
        # process's mark, and the receiver drops any other.
        bridge = self.java("TermuxBridge")
        self.assertIn("UUID.randomUUID()", bridge)
        self.assertIn('.setData(Uri.parse("animehub-termux://" + RUN', self.body(bridge, "public static int run("))
        self.assertIn("TermuxBridge.ours(intent)", self.java("TermuxResult"))

    def test_a_hub_that_died_starting_is_started_again(self):
        start = self.body(self.java("MainActivity"), "void startHub()")
        died = start[start.index("!hubAlive()"):]
        self.assertIn("hub = null", died[:died.index("return;")])

    def test_back_out_of_a_sign_in_ends_it(self):
        started = self.body(self.java("MainActivity"), "public void onPageStarted(")
        self.assertIn("signingIn = false", started)

    def test_the_update_prompt_waits_for_the_app(self):
        updater = self.java("Updater")
        result = self.body(updater, "public void onReceive(")
        self.assertIn("hold(ask)", result)
        self.assertIn("report(status", result)
        self.assertIn('"android_install_result"', updater)
        self.assertIn("Updater.takeWaiting()", self.body(self.java("MainActivity"), "protected void onResume()"))

    def test_the_installers_answer_after_the_prompt_arrives(self):
        # S8-4: Android sends the status intent twice (asks the user, then the
        # outcome). A one-shot intent is spent by the first, so a refusal after
        # the tap never reached Result and the job stayed "done".
        updater = self.java("Updater")
        install = self.body(updater, "public static void install(")
        status = install[install.index("PendingIntent.getBroadcast("):]
        status = status[:status.index(";")]
        self.assertIn("PendingIntent.FLAG_UPDATE_CURRENT", status)
        self.assertIn("PendingIntent.FLAG_MUTABLE", status)
        self.assertIn("ctx, id, back", status)  # the session id keeps each install's intent apart
        self.assertNotIn("FLAG_ONE_SHOT", updater)

    def test_a_dead_page_renderer_keeps_the_app_and_its_hub(self):
        # S8-1: without onRenderProcessGone returning true, Android kills the
        # app (and the hub inside it) when the WebView's renderer goes.
        main = self.java("MainActivity")
        gone = self.body(main, "public boolean onRenderProcessGone(")
        self.assertIn("renewWeb()", gone)
        self.assertIn("v.destroy()", gone)
        self.assertNotIn("return false", gone)
        self.assertIn("return true", gone)
        self.assertIn("onRenderProcessGone", self.body(main, "class Links extends WebViewClient"))
        renew = self.body(main, "void renewWeb()")
        for step in ("root.removeView(old)", "old.destroy()", "web = newWeb()", "root.addView(web)",
                     "web.loadUrl(h)", "root.requestApplyInsets()", 'lastCutout = ""'):
            self.assertIn(step, renew)
        self.assertLess(renew.index("old.destroy()"), renew.index("web = newWeb()"))

    def test_a_new_page_webview_is_set_up_like_the_first(self):
        main = self.java("MainActivity")
        self.assertEqual(main.count("new WebView("), 1)  # only newWeb() makes one
        made = self.body(main, "WebView newWeb()")
        for setting in ("setJavaScriptEnabled(true)", "setDomStorageEnabled(true)",
                        "setMediaPlaybackRequiresUserGesture(false)", "setAllowFileAccess(false)",
                        "setAllowContentAccess(false)", "setWebViewClient(new Links())",
                        'addJavascriptInterface(new Page(), "AnimeHubApp")', "setBackgroundColor(0xff101114)"):
            self.assertIn(setting, made)
        self.assertIn("web = newWeb()", self.body(main, "protected void onCreate("))

    def test_background_sync_is_judged_on_the_real_wifi(self):
        # S8-2: JobScheduler judges UNMETERED on the default network, the VPN
        # when one is up, which Android counts as metered: the job never ran.
        job = self.java("SyncJobService")
        self.assertNotIn("setRequiredNetworkType(JobInfo.NETWORK_TYPE_UNMETERED)", job)
        self.assertEqual(job.count("setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)"), 2)
        # an older install's UNMETERED job is replaced, not kept
        schedule = self.body(job, "public static void schedule(")
        self.assertIn("networkType(old) == JobInfo.NETWORK_TYPE_ANY", schedule)
        start = self.body(job, "public boolean onStartJob(")
        self.assertIn("if (!Lan.unmeteredHome()) return false;", start)
        self.assertLess(start.index("NetCheck.ctx = app"), start.index("Lan.unmeteredHome()"))
        self.assertLess(start.index("Lan.unmeteredHome()"), start.index("Python.start("))
        lan = self.java("Lan")
        home = self.body(lan, "public static boolean unmeteredHome()")
        for part in ("TRANSPORT_VPN", "TRANSPORT_WIFI", "TRANSPORT_ETHERNET", "NET_CAPABILITY_NOT_METERED"):
            self.assertIn(part, home)
        self.assertNotIn("NOT_METERED", self.body(lan, "static Network home()"))  # the foreground path as before

    def test_install_permission_can_be_asked_before_the_download(self):
        # S8-3: update.install() asks Updater.canInstall() before downloading.
        updater = self.java("Updater")
        can = self.body(updater, "public static boolean canInstall()")
        self.assertIn("canRequestPackageInstalls()", can)
        self.assertIn("SDK_INT < 26) return true", can)
        self.assertIn("ACTION_MANAGE_UNKNOWN_APP_SOURCES", self.body(updater, "public static void askInstall()"))
        install = self.body(updater, "public static void install(")
        self.assertIn("if (!canInstall())", install)
        self.assertIn("askInstall();", install)


class NoCopyToANewPhone(unittest.TestCase):
    """S8-5: on Android 12+, allowBackup="false" stops only the cloud backup;
    a phone-to-phone transfer copied the tokens and the PC pairing."""

    MAIN = support.ROOT / "android" / "app" / "src" / "main"

    def test_the_manifest_names_the_rules_and_keeps_allow_backup_off(self):
        manifest = (self.MAIN / "AndroidManifest.xml").read_text(encoding="utf-8")
        app = manifest[manifest.index("<application"):]
        app = app[:app.index(">")]
        self.assertIn('android:allowBackup="false"', app)  # Android 11 and older
        self.assertIn('android:dataExtractionRules="@xml/data_extraction_rules"', app)

    def test_nothing_leaves_by_backup_or_transfer(self):
        import xml.etree.ElementTree as ET
        rules = ET.parse(str(self.MAIN / "res" / "xml" / "data_extraction_rules.xml")).getroot()
        self.assertEqual(rules.tag, "data-extraction-rules")
        for section in ("cloud-backup", "device-transfer"):
            part = rules.find(section)
            self.assertIsNotNone(part, section)
            self.assertEqual(part.findall("include"), [], section)
            out = {(e.get("domain"), e.get("path")) for e in part.findall("exclude")}
            for domain in ("root", "file", "database", "sharedpref"):
                self.assertIn((domain, "."), out, section)


class BackgroundSyncNetwork(unittest.TestCase):
    """S8-2: the job runs on any network; animehub_start.sync_once itself
    stops unless Android has an unmetered Wi-Fi/Ethernet under any VPN."""

    def start_module(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "animehub_start_s82", support.ROOT / "android" / "app" / "src" / "main" / "python" / "animehub_start.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._env_ready = True  # keep the test's XDG paths
        return mod

    def fake_java(self, lan):
        import sys
        import types
        java = types.ModuleType("java")
        java.jclass = lambda name: lan if name.endswith(".Lan") else None
        return mock.patch.dict(sys.modules, {"java": java})

    def test_no_unmetered_wifi_means_no_sync_at_all(self):
        from animehub import peersync
        mod = self.start_module()
        with mock.patch.object(mod, "unmetered_home", return_value=False), \
                mock.patch.object(mod, "_setup_env") as env, \
                mock.patch.object(peersync, "sync_once") as so:
            self.assertFalse(mod.sync_once("/nowhere", "/nowhere"))
        env.assert_not_called()
        so.assert_not_called()

    def test_it_asks_lan_for_the_real_wifi(self):
        mod = self.start_module()

        class Lan:
            answer = True

            @classmethod
            def unmeteredHome(cls):
                if isinstance(cls.answer, Exception):
                    raise cls.answer
                return cls.answer

        with self.fake_java(Lan):
            self.assertTrue(mod.unmetered_home())
            Lan.answer = False
            self.assertFalse(mod.unmetered_home())
            Lan.answer = RuntimeError("no ConnectivityManager")
            self.assertFalse(mod.unmetered_home())  # can't tell: the next run tries again



class Workflow(unittest.TestCase):
    """The CI file itself (TODO 313). Read as text: the runners have no YAML module."""

    def setUp(self):
        self.ci = (support.ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")

    def test_master_runs_are_never_cancelled_half_way(self):
        # A cancel while `unstable` uploads leaves the release half replaced.
        head = self.ci[self.ci.index("\nconcurrency:"):self.ci.index("\njobs:")]
        self.assertIn("cancel-in-progress: ${{ github.ref != 'refs/heads/master' }}", head)

    def test_the_lua_and_mpv_tests_run_somewhere(self):
        # Without luajit and mpv, test_player_thumb, test_player_autohide and
        # test_easy_read skip on every runner.
        job = self.ci[self.ci.index("\n  linux:"):]
        job = job[:job.index("python -m unittest")]
        self.assertIn("apt-get install", job)
        for tool in ("luajit", "mpv", "ffmpeg"):
            self.assertIn(" " + tool, job)

    def test_every_action_is_pinned_to_a_commit(self):
        # A tag can be moved to other code; a commit SHA can't (X3-6). The
        # comment names the release, so a bump shows what it moves to.
        uses = re.findall(r"^\s*(?:-\s+)?uses:\s*(.*)$", self.ci, re.M)
        self.assertTrue(uses)
        for line in uses:
            with self.subTest(line=line):
                self.assertRegex(line, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+(\.\d+)*$")

    def test_the_desktop_wrapper_tests_run(self):
        # desktop/src/main.rs has unit tests (snap browser pick, N1-1):
        # cargo test builds and runs them, cargo check would only compile.
        job = self.ci[self.ci.index("\n  linux:"):self.ci.index("\n  linux-oldest-python:")]
        self.assertIn("cargo test --manifest-path desktop/Cargo.toml", job)

if __name__ == "__main__":
    unittest.main()
