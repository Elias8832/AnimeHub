"""Windows sets itself up (Decision 87): one click installs the missing
tools through Scoop, and a zip copy puts itself in the Start menu once.
Scoop and PowerShell are stand-ins here; nothing is installed."""

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  (isolated config/data first)
from animehub import database, remote, settings, system, tools


def setUpModule():
    database.init_db()


def wait_done(limit=5):
    end = time.time() + limit
    while time.time() < end and tools._job["state"] == "working":
        time.sleep(0.02)


class Plan(unittest.TestCase):
    def have(self, present):
        return mock.patch.object(tools, "have", side_effect=lambda step: step in present)

    def test_a_bare_pc_gets_everything_in_order(self):
        with self.have(set()):
            self.assertEqual(tools.plan(), ["scoop", "git", "extras", "mpv", "ani-cli", "yt-dlp"])

    def test_only_what_is_missing(self):
        with self.have({"scoop", "git", "extras", "mpv", "ani-cli"}):
            self.assertEqual(tools.plan(), ["yt-dlp"])

    def test_nothing_missing_needs_no_scoop(self):
        with self.have({"git", "mpv", "ani-cli", "yt-dlp"}):
            self.assertEqual(tools.plan(), [])

    def test_only_playback_skips_ani_cli_git_and_yt_dlp(self):
        with self.have(set()):
            self.assertEqual(tools.plan(["play"]), ["scoop", "extras", "mpv"])
            self.assertEqual(tools.plan(["play", "online"]), ["scoop", "git", "extras", "mpv", "ani-cli"])
            self.assertEqual(tools.plan(["download"]), ["scoop", "git", "extras", "ani-cli", "yt-dlp"])  # downloads run through ani-cli

    def test_groups_show_only_what_is_missing(self):
        with self.have({"mpv"}), mock.patch.object(tools, "can", return_value=True):
            self.assertEqual([g["id"] for g in tools.payload()["groups"]], ["online", "download"])

    def test_extras_only_for_what_lives_there(self):
        with self.have({"scoop", "mpv", "ani-cli"}):
            self.assertEqual(tools.plan(), ["git", "yt-dlp"])


class Install(unittest.TestCase):
    def setUp(self):
        tools._job.update(state="idle", steps=[], error=None)

    def test_only_windows_with_powershell(self):
        with mock.patch.object(system, "WINDOWS", False):
            self.assertIn("error", tools.install())
            self.assertFalse(tools.payload()["can"])
        with mock.patch.object(system, "WINDOWS", True), mock.patch.object(system, "powershell", return_value=None):
            self.assertIn("error", tools.install())

    def test_nothing_picked_is_refused(self):
        with mock.patch.object(tools, "can", return_value=True):
            self.assertIn("error", tools.install([]))
            self.assertIn("error", tools.install(["nonsense"]))

    def test_phones_cannot_ask(self):
        self.assertIn("/api/tools-install", remote.BLOCKED)

    def test_steps_run_in_order_and_count_only_what_is_there(self):
        there, ran = set(), []

        def run(argv):
            ran.append(argv[-1])
            there.add({"git": "git", "extras": "extras", "extras/mpv": "mpv", "ani-cli": "ani-cli", "yt-dlp": "yt-dlp"}[argv[-1]])
            return ""

        with mock.patch.object(tools, "can", return_value=True), \
             mock.patch.object(tools, "have", side_effect=lambda s: s == "scoop" or s in there), \
             mock.patch.object(system, "scoop_script", return_value="scoop.ps1"), \
             mock.patch.object(system, "powershell", return_value="powershell.exe"), \
             mock.patch.object(system, "refresh_path"), mock.patch.object(tools, "_run", side_effect=run):
            self.assertEqual(tools.install(), {"ok": True})
            wait_done()
        self.assertEqual(ran, ["git", "extras", "extras/mpv", "ani-cli", "yt-dlp"])
        self.assertEqual(tools._job["state"], "done")
        self.assertTrue(all(s["state"] == "ok" for s in tools._job["steps"]))

    def test_a_step_that_leaves_nothing_stops_and_says_so(self):
        with mock.patch.object(tools, "can", return_value=True), \
             mock.patch.object(tools, "have", side_effect=lambda s: s in ("scoop", "extras")), \
             mock.patch.object(system, "scoop_script", return_value="scoop.ps1"), \
             mock.patch.object(system, "powershell", return_value="powershell.exe"), \
             mock.patch.object(system, "refresh_path"), \
             mock.patch.object(tools, "_run", return_value="Last output: ERROR no space") as run:
            tools.install()
            wait_done()
        self.assertEqual(run.call_count, 1)  # Git failed, nothing after it ran
        self.assertEqual(tools._job["state"], "failed")
        self.assertIn("Git for Windows didn't install", tools._job["error"])
        self.assertIn("no space", tools._job["error"])
        self.assertEqual([s["state"] for s in tools._job["steps"]], ["failed", "wait", "wait", "wait"])

    def test_an_unexpected_error_never_leaves_it_working(self):
        with mock.patch.object(tools, "can", return_value=True), \
             mock.patch.object(tools, "have", side_effect=lambda s: s in ("scoop", "extras")), \
             mock.patch.object(system, "scoop_script", return_value="scoop.ps1"), \
             mock.patch.object(system, "powershell", return_value="powershell.exe"), \
             mock.patch.object(system, "refresh_path", side_effect=KeyError("odd")):
            with mock.patch.object(tools, "_run", return_value=""):
                tools.install()
                wait_done()
        self.assertEqual(tools._job["state"], "failed")
        self.assertIn("Git for Windows didn't install", tools._job["error"])
        self.assertEqual(tools._job["steps"][0]["state"], "failed")

    def test_a_step_past_its_time_ends_everything_it_started(self):
        # P7-sys-3: Scoop's children (7z, aria2c) hold the output pipe, so
        # the time limit must end the whole job, not PowerShell alone.
        import io
        class Proc:
            pid = 42
            def __init__(self): self.stdout = io.BytesIO(b"")
            kill = mock.Mock()
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def wait(self): return 0

        class Now:  # the time limit, run at once
            def __init__(self, _secs, fn, args): self.fn, self.args = fn, args
            def start(self): self.fn(*self.args)
            def cancel(self): pass

        proc = Proc()
        with mock.patch.object(system, "WINDOWS", True), \
             mock.patch.object(tools.subprocess, "Popen", return_value=proc) as popen, \
             mock.patch.object(system, "job_start", return_value=7), \
             mock.patch.object(system, "job_end") as end, mock.patch.object(system, "job_close") as close, \
             mock.patch.object(tools.threading, "Timer", Now):
            tools._run(["powershell.exe", "-c", "scoop install git"])
        self.assertTrue(popen.call_args.kwargs["creationflags"] & system.SUSPENDED)
        end.assert_called_once_with(7)
        close.assert_called_once_with(7)

    def test_scoops_installer_is_looked_at_before_it_runs(self):
        class Reply:
            def __init__(self, body): self.body = body
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n): return self.body[:n]

        with mock.patch.object(system, "powershell", return_value="powershell.exe"):
            with mock.patch.object(tools, "urlopen", return_value=Reply(b"<html>blocked</html>")):
                self.assertRaises(ValueError, tools._command, "scoop")
            with mock.patch.object(tools, "urlopen", side_effect=OSError("cert verify failed")):
                tools.log_path().parent.mkdir(parents=True, exist_ok=True)
                tools.log_path().write_text("", encoding="utf-8")
                self.assertRaises(ValueError, tools._command, "scoop")
                self.assertIn("cert verify failed", tools.log_path().read_text(encoding="utf-8"))
            from http.client import IncompleteRead
            with mock.patch.object(tools, "urlopen", side_effect=IncompleteRead(b"")):
                self.assertRaises(ValueError, tools._command, "scoop")
            with mock.patch.object(tools, "urlopen", return_value=Reply(b"# Scoop installer\nWrite-Host hi")), \
                 mock.patch.object(system, "is_admin", return_value=True):
                argv = tools._command("scoop")
        self.assertTrue(Path(argv[-2]).is_file())
        self.assertEqual(argv[-1], "-RunAsAdmin")

    def test_settings_carry_it(self):
        self.assertEqual(set(settings.settings_payload()["tools_install"]), {"can", "missing", "groups", "job"})

    def test_parse_progress_reads_scoop_installer_and_git_lines(self):
        self.assertEqual(tools._parse_progress("Initializing...", "scoop")["phase"], "Initializing")
        dl = tools._parse_progress(
            "Downloading https://github.com/git-for-windows/git/releases/download/v2.47.1.windows.1/PortableGit-2.47.1-64-bit.7z.exe (66.5 MB)...",
            "git",
        )
        self.assertEqual(dl["phase"], "Downloading")
        self.assertEqual(dl["detail"], "PortableGit-2.47.1-64-bit.7z.exe (66.5 MB)")
        frag = tools._parse_progress("Downloading https://example.com/mpv-x86_64.7z#/dl.7z (48.2 MB)...", "mpv")
        self.assertEqual(frag["detail"], "mpv-x86_64.7z (48.2 MB)")
        self.assertEqual(
            tools._parse_progress(tools._clean("\x1b[32mExtracting PortableGit.7z.exe ... \x1b[0m"), "git"),
            {"phase": "Extracting", "detail": "PortableGit.7z.exe", "percent": None},
        )
        self.assertEqual(
            tools._parse_progress("Checking hash of PortableGit.7z.exe ...", "git"),
            {"phase": "Checking hash", "detail": "PortableGit.7z.exe", "percent": None},
        )
        dep = tools._parse_progress("Installing '7zip' (24.08) [64bit] from 'main' bucket", "git")
        self.assertEqual(dep["detail"], "7zip (24.08)")
        self.assertNotIn("version", dep)
        main = tools._parse_progress("Installing 'git' (2.47.1.windows.1) [64bit] from 'main' bucket", "git")
        self.assertEqual(main["version"], "2.47.1.windows.1")
        git_pct = tools._parse_progress("Receiving objects:  45% (123/274), 4.20 MiB | 2.10 MiB/s", "extras")
        self.assertEqual((git_pct["phase"], git_pct["percent"]), ("Downloading", 45))
        self.assertEqual(
            tools._parse_progress(r"Linking C:\Users\u\scoop\apps\git\current => C:\Users\u\scoop\apps\git\2.47.1.windows.1", "git")["detail"],
            "git (2.47.1.windows.1)",
        )
        self.assertEqual(tools._parse_progress("Creating shim for 'git'.", "git")["phase"], "Creating shims")
        self.assertEqual(tools._parse_progress(r"Adding ~\scoop\shims to your path.", "scoop")["phase"], "Updating PATH")
        self.assertEqual(tools._parse_progress("done.", "git"), {})
        self.assertEqual(tools._parse_progress("ok.", "git"), {})

    def test_run_streams_partial_lines_and_carriage_returns_live(self):
        gate = Path(tempfile.mkdtemp(dir=support.TMP)) / "go"
        script = (
            "import sys, time, pathlib\n"
            f"gate = pathlib.Path({str(gate)!r})\n"
            "sys.stdout.write('\\x1b[36mExtracting PortableGit.7z.exe ... \\x1b[0m'); sys.stdout.flush()\n"
            "for _ in range(200):\n"
            "    if gate.exists(): break\n"
            "    time.sleep(0.02)\n"
            "sys.stdout.write('done.\\r\\r\\n'); sys.stdout.flush()\n"
            "sys.stdout.write('Receiving objects:  62% (62/100)\\r'); sys.stdout.flush()\n"
            "sys.stdout.write('Receiving objects: 100% (100/100), done.\\r\\n'); sys.stdout.flush()\n"
        )
        tools._job.update(
            state="working",
            error=None,
            steps=[tools._new_step("git")],
            log=[],
            _partial="",
            _t0=time.monotonic(),
            _t1=None,
        )
        tools._mark("git", "working", phase="Installing", detail="")
        done = threading.Event()

        def worker():
            tools._run([sys.executable, "-u", "-c", script])
            done.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        seen_extract = False
        end = time.time() + 5
        while time.time() < end:
            st = tools.payload()["job"]["steps"][0]
            if st.get("phase") == "Extracting" and st.get("detail") == "PortableGit.7z.exe":
                seen_extract = True
                self.assertTrue(any("Extracting PortableGit.7z.exe" in l for l in tools.payload()["job"]["log"]))
                break
            time.sleep(0.02)
        gate.write_text("1", encoding="utf-8")
        self.assertTrue(done.wait(5))
        t.join(1)
        self.assertTrue(seen_extract)
        job = tools.payload()["job"]
        self.assertIn("Extracting PortableGit.7z.exe ... done.", job["log"])
        self.assertFalse(any("62%" in l for l in job["log"]))  # \r update replaced, not spammed
        self.assertIn("Receiving objects: 100% (100/100), done.", job["log"])
        self.assertEqual(job["steps"][0]["percent"], 100)
        self.assertGreaterEqual(job["elapsed"], 0)

    def test_already_installed_step_marks_already_installed(self):
        there = {"scoop", "extras"}

        def run(argv):
            # Installing git also satisfies mpv in this test.
            there.update({"git", "mpv"})
            return ""

        with mock.patch.object(tools, "can", return_value=True), \
             mock.patch.object(tools, "have", side_effect=lambda s: s in there), \
             mock.patch.object(system, "scoop_script", return_value="scoop.ps1"), \
             mock.patch.object(system, "powershell", return_value="powershell.exe"), \
             mock.patch.object(system, "refresh_path"), \
             mock.patch.object(tools, "_run", side_effect=run) as mocked:
            tools.install(["play", "online"])
            wait_done()
        # Only git and ani-cli needed _run; mpv was already present when reached.
        self.assertEqual([s["id"] for s in tools._job["steps"]], ["git", "mpv", "ani-cli"])
        mpv_step = next(s for s in tools.payload()["job"]["steps"] if s["id"] == "mpv")
        self.assertEqual(mpv_step["state"], "ok")
        self.assertEqual(mpv_step["phase"], "Already installed")
        self.assertEqual(mocked.call_count, 2)


class Path_(unittest.TestCase):
    def test_new_folders_join_the_path_once(self):
        d = tempfile.mkdtemp(dir=support.TMP)
        old = os.environ["PATH"]
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        self.assertEqual(system.refresh_path([d, d, str(Path(d) / "missing")]), [d])
        self.assertEqual(system.refresh_path([d]), [])
        self.assertTrue(os.environ["PATH"].endswith(os.pathsep + d))


class StartMenu(unittest.TestCase):
    def setUp(self):
        settings.set_setting("start_menu_exe", "")
        self.folder = Path(tempfile.mkdtemp(dir=support.TMP))
        self.exe = str(self.folder.parent / "AnimeHub" / "AnimeHub.exe")

    def add(self, worked=True):
        def make(exe, folder):
            if worked:
                (Path(folder) / system.SHORTCUT).write_text(exe)
            return worked
        return mock.patch.object(system, "add_start_menu", side_effect=make)

    def test_once_then_kept(self):
        with mock.patch.object(system, "WINDOWS", True), self.add() as add:
            self.assertEqual(tools.start_menu_once(self.exe, self.folder), "added")
            self.assertEqual(tools.start_menu_once(self.exe, self.folder), "kept")
        self.assertEqual(add.call_count, 1)

    def test_a_deleted_shortcut_stays_deleted(self):
        with mock.patch.object(system, "WINDOWS", True), self.add() as add:
            tools.start_menu_once(self.exe, self.folder)
            (self.folder / system.SHORTCUT).unlink()
            self.assertEqual(tools.start_menu_once(self.exe + "x", self.folder), "kept")
        self.assertEqual(add.call_count, 1)

    def test_a_moved_folder_gets_a_new_one(self):
        with mock.patch.object(system, "WINDOWS", True), self.add() as add:
            tools.start_menu_once(self.exe, self.folder)
            self.assertEqual(tools.start_menu_once(self.exe + "x", self.folder), "added")
        self.assertEqual(add.call_count, 2)

    def test_a_failure_tries_again_next_start(self):
        with mock.patch.object(system, "WINDOWS", True), self.add(worked=False):
            self.assertIsNone(tools.start_menu_once(self.exe, self.folder))
        self.assertEqual(settings.get_setting("start_menu_exe"), "")

    def test_not_off_windows_nor_for_a_checkout(self):
        with mock.patch.object(system, "WINDOWS", False), self.add() as add:
            self.assertIsNone(tools.start_menu_once(self.exe, self.folder))
        with mock.patch.object(system, "WINDOWS", True), self.add() as add:
            self.assertIsNone(tools.start_menu_once(None, self.folder))  # this checkout isn't a zip copy
        add.assert_not_called()


if __name__ == "__main__":
    unittest.main()
