"""The OS seam (TODO 74, Decision 40: the Windows port). Step 0: the hub
imports on Windows at all, and the process helpers take the Windows road
there without touching the POSIX-only calls."""

import errno
import io
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests import support  # noqa: F401  (isolated config/data, no network)
from animehub import anicli, settings, system

# A child Python that looks like Windows before animehub loads: no pty /
# fcntl / termios, no SIGKILL / killpg / getpgrp, sys.platform "win32".
# Stdlib modules are loaded first, as on a real Windows Python — only the
# hub's own code must cope with the fake platform.
FAKE_WINDOWS = textwrap.dedent("""
    import sys, os, signal
    import http.server, json, mimetypes, re, shutil, socket, sqlite3, subprocess
    import tempfile, threading, urllib.request, uuid, webbrowser
    for name in ("pty", "fcntl", "termios", "tty"):
        sys.modules[name] = None
    for name in ("SIGKILL",):
        if hasattr(signal, name):  # already gone on a real Windows
            delattr(signal, name)
    for name in ("killpg", "getpgrp", "setsid"):
        if hasattr(os, name):
            delattr(os, name)
    sys.platform = "win32"
    sys.path.insert(0, sys.argv[1])
    import animehub.server
    from animehub import system
    assert system.WINDOWS and system.SIGKILL == signal.SIGTERM
    assert system.open_pty() == (None, None)
    print("ok")
""")


class WindowsImportTests(unittest.TestCase):
    def test_hub_imports_on_fake_windows(self):
        r = subprocess.run([sys.executable, "-c", FAKE_WINDOWS, str(support.ROOT)],
                           capture_output=True, text=True, env=os.environ, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "ok")


class WindowsProcessTests(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(system, "WINDOWS", True), patch.object(os, "killpg", create=True)):
            p.start()
            self.addCleanup(p.stop)

    def test_stop_uses_taskkill_tree_not_killpg(self):
        proc = MagicMock(pid=4242)
        with patch.object(system.subprocess, "run", return_value=MagicMock(returncode=0)) as run:
            anicli.stop_process_group(proc)
        self.assertEqual(run.call_args.args[0], ["taskkill", "/T", "/F", "/PID", "4242"])
        os.killpg.assert_not_called()
        proc.send_signal.assert_not_called()

    def test_stop_ends_the_runs_job_first(self):
        """taskkill misses what the run's job holds (TODO 158)."""
        proc = MagicMock(pid=4242, hub_job=88)
        with patch.object(system, "job_end") as job_end, \
                patch.object(system.subprocess, "run", return_value=MagicMock(returncode=0)) as run:
            anicli.stop_process_group(proc)
        job_end.assert_called_once_with(88)
        run.assert_called_once()

    def test_failed_taskkill_falls_back_to_the_process(self):
        proc = MagicMock(pid=4242)
        with patch.object(system.subprocess, "run", return_value=MagicMock(returncode=128)):
            anicli.stop_process_group(proc, system.SIGKILL)
        proc.send_signal.assert_called_once_with(system.SIGKILL)

    def test_fake_pids_never_reach_taskkill(self):
        for pid in (MagicMock(), None, 1, 0, -1):
            with self.subTest(pid=pid), patch.object(system.subprocess, "run") as run:
                anicli.stop_process_group(MagicMock(pid=pid))
                run.assert_not_called()

    def test_spawn_runs_the_script_in_git_bash_without_pty(self):
        with patch.object(anicli, "anicli_path", return_value=r"C:\scoop\apps\ani-cli\current\ani-cli"), \
                patch.object(anicli, "anicli_check", return_value=None), \
                patch.object(anicli, "anicli_outdated", return_value=False), \
                patch.object(system, "git_bash", return_value=r"C:\Git\bin\bash.exe"), \
                patch.object(system, "detached", return_value={"creationflags": 512}), \
                patch.object(system, "job_start", return_value=88) as job_start, \
                patch.object(anicli.subprocess, "Popen") as popen:
            proc = anicli.anicli_spawn(["-V"], {}, None, None)
        self.assertEqual(popen.call_args.args[0],
                         [r"C:\Git\bin\bash.exe", r"C:\scoop\apps\ani-cli\current\ani-cli", "-V"])
        kw = popen.call_args.kwargs
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        # Suspended until it is in its own job (TODO 158).
        self.assertEqual(kw["creationflags"], 512 | system.SUSPENDED)
        job_start.assert_called_once_with(proc)
        self.assertNotIn("start_new_session", kw)
        self.assertIsNone(proc.hub_pty)
        with patch.object(system, "job_close") as job_close:
            anicli.anicli_release(proc)  # no fd to close
        job_close.assert_called_once_with(88)

    def test_no_git_bash_is_a_readable_error(self):
        with patch.object(anicli, "anicli_path", return_value=r"C:\bin\ani-cli"), \
                patch.object(anicli, "anicli_check", return_value=None), \
                patch.object(system, "git_bash", return_value=None), \
                patch.object(anicli.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(anicli.AniCliError, "Git for Windows"):
                anicli.anicli_spawn(["-V"], {}, None, None)
        popen.assert_not_called()

    def test_shims_run_directly(self):
        for exe in (r"C:\scoop\shims\ani-cli.exe", r"C:\bin\ani-cli.CMD"):
            self.assertEqual(system.script_argv(exe), [exe])

    def test_bare_script_on_path_wins_over_shim(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "ani-cli").write_text("#!/bin/sh\n")
            with patch.dict(os.environ, {"PATH": d}):
                self.assertEqual(system.find_script("ani-cli"), os.path.join(d, "ani-cli"))

    def test_scoop_sh_shim_leads_to_the_real_script(self):
        """Scoop puts a tiny sh shim on PATH; the feature check must read
        the script it starts (seen on Windows, ani-cli 5.1 from extras)."""
        with tempfile.TemporaryDirectory() as d:
            shims, app = Path(d) / "shims", Path(d) / "apps" / "ani-cli" / "current"
            shims.mkdir()
            app.mkdir(parents=True)
            (shims / "ani-cli").write_text("#!/bin/sh\n")
            (app / "ani-cli").write_text("#!/bin/sh\n")
            with patch.dict(os.environ, {"PATH": str(shims)}):
                self.assertEqual(system.find_script("ani-cli"), str(app / "ani-cli"))

    def test_env_paths_use_forward_slashes(self):
        with patch.object(anicli, "anicli_menu_helper", return_value=Path(r"C:\Users\Max Muster\anicli-menu.sh")), \
                patch.object(anicli, "stream_prefs", return_value={"quality": "best", "mode": "sub"}):
            env = anicli.anicli_env(capture=r"C:\Temp\cap.txt")
        self.assertEqual(env["ANI_CLI_MENU"], "C:/Users/Max Muster/anicli-menu.sh")
        self.assertEqual(env["HUB_ANICLI_CAPTURE"], "C:/Temp/cap.txt")
        self.assertIn("--input-ipc-server=", env["MSYS2_ARG_CONV_EXCL"])


class WindowsIpcTests(unittest.TestCase):
    """mpv's IPC on Windows is a named pipe (TODO 74 item 3)."""

    def setUp(self):
        p = patch.object(system, "WINDOWS", True)
        p.start()
        self.addCleanup(p.stop)

    def test_pipe_address(self):
        sock = system.ipc_address("anime-hub-12345678")
        self.assertEqual(str(sock).replace("/", "\\"), r"\\.\pipe\anime-hub-12345678")
        self.assertTrue(system.ipc_ready(sock))  # no file to wait for: connecting tells
        system.ipc_remove(sock)  # nothing to unlink, never raises

    def fake_pipe(self, answer=None, block=None):
        f = MagicMock()
        f.read.side_effect = (lambda n: (block.wait(5), b"")[1]) if block else [answer, b""]
        return f

    def test_exchange_reads_one_line(self):
        f = self.fake_pipe(b'{"data":12.5,"error":"success"}\n')
        with patch("builtins.open", return_value=f) as op:
            buf = system.ipc_exchange(system.ipc_address("x"), b"req\n", 2.0)
        self.assertEqual(buf, b'{"data":12.5,"error":"success"}\n')
        self.assertEqual(op.call_args.args[1:], ("r+b",))
        f.write.assert_called_once_with(b"req\n")
        f.close.assert_called_once()

    def test_exchange_reads_past_events(self):
        """mpv tells every client about a seek; that line came back instead
        of the reply, so a phone button got no position (TODO 149)."""
        f = MagicMock()
        f.read.side_effect = [b'{"event":"seek"}\n{"event":"playback-res', b'tart"}\n',
                              b'{"data":42.0,"error":"success"}\n', b""]
        with patch("builtins.open", return_value=f):
            buf = system.ipc_exchange(system.ipc_address("x"), b"req\n", 2.0)
        self.assertTrue(buf.endswith(b'{"data":42.0,"error":"success"}\n'))

    def test_silent_mpv_times_out_as_oserror(self):
        import threading
        block = threading.Event()
        self.addCleanup(block.set)
        with patch("builtins.open", return_value=self.fake_pipe(block=block)):
            with self.assertRaises(OSError):  # the watcher's "not there" error
                system.ipc_exchange(system.ipc_address("x"), b"req\n", 0.2)

    def test_missing_pipe_is_file_not_found(self):
        with patch("builtins.open", side_effect=FileNotFoundError(2, "no pipe")):
            with self.assertRaises(FileNotFoundError):
                system.ipc_exchange(system.ipc_address("x"), b"req\n", 1.0)

    def test_busy_pipe_is_tried_again(self):
        """Python reports ERROR_PIPE_BUSY as EINVAL. Two clients at once (the
        watcher and the skip ranges) ended the session on Windows."""
        busy = OSError(errno.EINVAL, "Invalid argument")
        good = self.fake_pipe(b'{"data":1,"error":"success"}\n')
        with patch("builtins.open", side_effect=[busy, FileNotFoundError(2, "gap"), good]):
            self.assertIn(b'"data":1', system.ipc_exchange(system.ipc_address("x"), b"req\n", 2.0))

    def test_pipe_stays_busy_until_the_timeout(self):
        with patch("builtins.open", side_effect=OSError(errno.EINVAL, "Invalid argument")):
            with self.assertRaises(OSError):
                system.ipc_exchange(system.ipc_address("x"), b"req\n", 0.05)


class WindowsFileTests(unittest.TestCase):
    """Windows refuses more than POSIX does."""

    def setUp(self):
        p = patch.object(system, "WINDOWS", True)
        p.start()
        self.addCleanup(p.stop)

    def test_replace_waits_out_a_reader(self):
        """A banner the hub is serving can't be replaced until it's closed:
        one banner in 14 stayed upscaled with Sharper banners off."""
        locked = PermissionError(13, "Access is denied")
        with patch.object(system.os, "replace", side_effect=[locked, locked, None]) as replace, \
                patch.object(system.time, "sleep"):
            system.replace("a", "b")
        self.assertEqual(replace.call_count, 3)

    def test_replace_gives_up_in_the_end(self):
        clock = iter(range(0, 1000, 1))
        with patch.object(system.os, "replace", side_effect=PermissionError(13, "Access is denied")), \
                patch.object(system.time, "sleep"), patch.object(system.time, "monotonic", lambda: next(clock)):
            with self.assertRaises(PermissionError):
                system.replace("a", "b")

    def test_folder_names_windows_can_make(self):
        for title, name in (("Kaguya-sama: Love is War?", "Kaguya-sama  Love is War"), ("Re:ZERO", "Re ZERO"),
                            ('A "quoted" title', "A  quoted  title"), ("Fate/stay night", "Fate stay night"),
                            ("Trailing dots...", "Trailing dots"), ("Show. ", "Show")):
            self.assertEqual(system.folder_name(title), name)

    def test_only_git_for_windows_can_be_missing(self):
        """curl, sed and grep come with Git for Windows' bash; they aren't on
        PATH, and the tour asked people to install them."""
        with patch.object(system, "git_bash", return_value=r"C:\Git\bin\bash.exe"):
            self.assertEqual(system.script_needs(("curl", "sed", "grep")), [])
        with patch.object(system, "git_bash", return_value=None):
            self.assertEqual(system.script_needs(("curl", "sed", "grep")), ["Git for Windows"])


class WindowsDesktopTests(unittest.TestCase):
    """Folders, VPN, file manager, browsers on Windows (TODO 74 items 1,
    7–10, 12). Windows paths are faked with POSIX ones where the code
    checks them on disk."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        p = patch.object(system, "WINDOWS", True)
        p.start()
        self.addCleanup(p.stop)

    def test_appdata_folders_unless_xdg_is_set(self):
        from animehub import config as cfg
        env = {"APPDATA": str(self.d / "Roaming"), "LOCALAPPDATA": str(self.d / "Local")}
        with patch.dict(os.environ, env), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XDG_CONFIG_HOME", None)
            os.environ.pop("XDG_DATA_HOME", None)
            self.assertEqual(cfg._default_config_path(), self.d / "Roaming" / "anime-hub" / "config.json")
            self.assertEqual(cfg._default_data_dir(), self.d / "Local" / "anime-hub")
        # support.py's XDG dirs still win, so the suite stays isolated on Windows.
        self.assertTrue(str(cfg._default_data_dir()).startswith(str(support.TMP)))

    def test_vpn_by_adapter_name_or_driver(self):
        cases = [
            ([("Ethernet", "Intel(R) Ethernet", True), ("home", "WireGuard Tunnel", True)], "home"),
            ([("ProtonVPN", "ProtonVPN Tunnel", True)], "ProtonVPN"),
            ([("Tailscale", "Tailscale Tunnel (Wintun)", True)], None),  # mesh, not a VPN
            ([("Mullvad", "Mullvad Tunnel", False)], None),  # installed, not connected
            ([("vEthernet (WSL)", "Hyper-V Virtual Ethernet Adapter", True)], None),
        ]
        for adapters, iface in cases:
            with self.subTest(adapters=adapters), patch.object(system, "windows_adapters", return_value=adapters):
                v = settings.vpn_status()
                self.assertEqual((v["active"], v["iface"], v["known"]), (iface is not None, iface, True))
        with patch.object(system, "windows_adapters", side_effect=OSError("no iphlpapi")):
            self.assertFalse(settings.vpn_status()["known"])

    def test_programs_are_found_as_exe_first(self):
        """PATHEXT puts .COM ahead: Settings showed mpv's console stub mpv.com."""
        found = {"mpv.exe": r"C:\mpv\mpv.exe", "mpv": r"C:\mpv\mpv.COM"}
        with patch.object(system.shutil, "which", side_effect=found.get):
            self.assertEqual(system.find_program("mpv"), r"C:\mpv\mpv.exe")
        with patch.object(system.shutil, "which", side_effect={"upscayl": r"C:\u\upscayl.cmd"}.get):
            self.assertEqual(system.find_program("upscayl"), r"C:\u\upscayl.cmd")

    def test_open_external_uses_startfile(self):
        with patch.object(system.os, "startfile", create=True) as start, \
                patch.object(system.subprocess, "Popen") as popen:
            system.open_external("https://anilist.co/anime/1")
        start.assert_called_once_with("https://anilist.co/anime/1")
        popen.assert_not_called()

    def test_drive_letters_as_places(self):
        real = Path.is_dir
        with patch.object(Path, "is_dir", lambda p: str(p) in ("C:\\", "D:\\") or real(p)):
            labels = [label for label, _ in system.browse_places()]
        self.assertEqual(labels, ["Home", "C:", "D:"])

    def test_browsers_from_install_dirs(self):
        edge = self.d / "x86" / "Microsoft" / "Edge" / "Application"
        edge.mkdir(parents=True)
        (edge / "msedge.exe").write_text("")
        helium = self.d / "local" / "imput" / "Helium" / "Application"
        helium.mkdir(parents=True)
        (helium / "chrome.exe").write_text("")
        with patch.dict(os.environ, {"PROGRAMFILES(X86)": str(self.d / "x86"), "PROGRAMFILES": str(self.d / "none"),
                                     "LOCALAPPDATA": str(self.d / "local")}), \
                patch.object(system.shutil, "which", return_value=None):
            found = system.app_browsers(("chromium", "msedge"))
        self.assertEqual([Path(p).name for p in found], ["chrome.exe", "msedge.exe"])
        self.assertIn("Helium", found[0])

    def test_short_name_or_nothing_for_paths_with_spaces(self):
        self.assertEqual(system.space_free_path(r"C:\AnimeHub\mpv\skip-credits.lua"), r"C:\AnimeHub\mpv\skip-credits.lua")
        import ctypes
        for short, want in ((r"C:\Users\MAXMUS~1\skip.lua", r"C:\Users\MAXMUS~1\skip.lua"), ("", None),
                            (r"C:\Users\Max Muster\skip.lua", None)):
            def fake(path, buf, n, short=short):
                buf.value = short
                return len(short)
            k32 = MagicMock(GetShortPathNameW=fake)
            with self.subTest(short=short), patch.object(ctypes, "windll", MagicMock(kernel32=k32), create=True):
                self.assertEqual(system.space_free_path(r"C:\Users\Max Muster\skip.lua"), want)


class MenuHelperTests(unittest.TestCase):
    def test_written_as_bytes_with_lf_line_ends(self):
        """Text mode on Windows would write CRLF, which bash can't run."""
        with tempfile.TemporaryDirectory() as d, patch.object(anicli.config, "DATA", Path(d)):
            raw = anicli.anicli_menu_helper().read_bytes()
        self.assertEqual(raw, anicli.ANICLI_MENU_SH.encode())
        self.assertNotIn(b"\r", raw)


class Utf8OutputTests(unittest.TestCase):
    """Windows writes a piped stdout in cp1252: the banner's "→" crashed the
    hub whenever it didn't run in a console (seen on Windows, TODO 74)."""

    def streams(self):
        return (io.TextIOWrapper(io.BytesIO(), encoding="cp1252"),
                io.TextIOWrapper(io.BytesIO(), encoding="cp1252"))

    def test_windows_prints_utf8_to_a_pipe(self):
        out, err = self.streams()
        with patch.object(system, "WINDOWS", True), patch.object(sys, "stdout", out), \
                patch.object(sys, "stderr", err):
            system.utf8_stdio()
            print("Anime Hub → 葬送のフリーレン")
        out.flush()
        self.assertEqual(out.buffer.getvalue().decode().rstrip(), "Anime Hub → 葬送のフリーレン")

    def test_posix_streams_untouched(self):
        out, err = self.streams()
        with patch.object(system, "WINDOWS", False), patch.object(sys, "stdout", out), \
                patch.object(sys, "stderr", err):
            system.utf8_stdio()
        self.assertEqual(out.encoding, "cp1252")


class ServerBindTests(unittest.TestCase):
    """Windows let the hub bind a port another program held (SO_REUSEADDR
    means "share" there), so "cannot bind" never fired (TODO 74)."""

    def test_windows_server_class_does_not_reuse(self):
        with patch.object(system, "WINDOWS", True):
            self.assertFalse(system.http_server_class().allow_reuse_address)
        with patch.object(system, "WINDOWS", False):
            from http.server import ThreadingHTTPServer
            self.assertIs(system.http_server_class(), ThreadingHTTPServer)

    @unittest.skipUnless(system.WINDOWS, "Windows only")
    def test_a_taken_port_fails_the_bind(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        other = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)  # SO_REUSEADDR, like python -m http.server
        self.addCleanup(other.server_close)
        with self.assertRaises(OSError):  # the error server.main words as "cannot bind"
            system.http_server_class()(("127.0.0.1", other.server_address[1]), BaseHTTPRequestHandler)


@unittest.skipIf(system.WINDOWS, "the XDG file is Linux only")
class PicturesDirTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / ".config").mkdir()
        env = patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("XDG_CONFIG_HOME", None)

    def dirs(self, text):
        (self.home / ".config" / "user-dirs.dirs").write_text(text, encoding="utf-8")

    def test_the_folder_keeps_its_language(self):
        self.dirs('# comment\nXDG_MUSIC_DIR="$HOME/Musik"\nXDG_PICTURES_DIR="$HOME/Bilder"\n')
        self.assertEqual(system.pictures_dir(), self.home / "Bilder")

    def test_a_full_path_counts(self):
        self.dirs('XDG_PICTURES_DIR="/mnt/data/Pics"\n')
        self.assertEqual(system.pictures_dir(), Path("/mnt/data/Pics"))

    def test_switched_off_or_missing_means_pictures(self):
        pictures = self.home / "Pictures"
        self.assertEqual(system.pictures_dir(), pictures)  # no file at all
        for text in ('XDG_PICTURES_DIR="$HOME/"\n', 'XDG_PICTURES_DIR="${HOME}"\n', 'XDG_MUSIC_DIR="$HOME/Musik"\n'):
            self.dirs(text)
            self.assertEqual(system.pictures_dir(), pictures, text)


class PosixUnchangedTests(unittest.TestCase):
    @unittest.skipIf(system.WINDOWS, "POSIX only")
    def test_posix_keeps_new_session_and_pty(self):
        self.assertEqual(system.detached(), {"start_new_session": True})
        master, slave = system.open_pty()
        os.close(master)
        os.close(slave)


@unittest.skipIf(system.WINDOWS, "Linux only")
class OpenFolderTests(unittest.TestCase):
    """A show folder opened in kitty: xdg-open followed the folder's default
    app, a terminal. The file manager is asked first (FileManager1)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "Frieren, Season 1"
        self.folder.mkdir()
        p = patch.object(system.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}" if n == "gdbus" else None)
        p.start()
        self.addCleanup(p.stop)

    def open(self, target, code=0):
        with patch.object(system.subprocess, "run", return_value=MagicMock(returncode=code)) as run, \
                patch.object(system.subprocess, "Popen") as popen:
            system.open_external(target)
        return run, popen

    def test_a_folder_goes_to_the_file_manager(self):
        run, popen = self.open(self.folder)
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[:2], ["gdbus", "call"])
        self.assertIn("org.freedesktop.FileManager1.ShowFolders", cmd)
        self.assertIn(f"['{self.folder.as_uri()}']", cmd)
        self.assertNotIn(",", self.folder.as_uri())
        popen.assert_not_called()

    def test_no_file_manager_falls_back_to_xdg_open(self):
        run, popen = self.open(self.folder, code=1)
        self.assertEqual(popen.call_args[0][0], ["xdg-open", str(self.folder)])

    def test_a_url_skips_the_file_manager(self):
        run, popen = self.open("https://anilist.co/anime/1")
        run.assert_not_called()
        self.assertEqual(popen.call_args[0][0], ["xdg-open", "https://anilist.co/anime/1"])


class ReviewFixesL17(unittest.TestCase):
    def test_windows_device_names_get_a_prefix(self):
        with patch.object(system, "WINDOWS", True):
            for title, name in (("CON", "_CON"), ("nul", "_nul"), ("Aux.txt", "_Aux.txt"), ("COM1", "_COM1"),
                                ("lpt9 ", "_lpt9"), ("Console", "Console"), ("COM10", "COM10"), ("..", "")):
                self.assertEqual(system.folder_name(title), name, title)

    def test_dot_names_never_mean_a_folder_itself(self):
        with patch.object(system, "WINDOWS", False):
            self.assertEqual(system.folder_name("."), "_")
            self.assertEqual(system.folder_name(".."), "_")
            self.assertEqual(system.folder_name("..."), "...")
            self.assertEqual(system.folder_name("CON"), "CON")  # only Windows has device names

    @unittest.skipIf(system.WINDOWS, "POSIX symlinks")
    def test_space_free_links_keep_same_named_files_apart(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}):
            a = Path(d) / "My Folder" / "skip.lua"
            b = Path(d) / "Other Folder" / "skip.lua"
            c = Path(d) / "plain" / "my file.lua"
            for p in (a, b, c):
                p.parent.mkdir()
                p.write_text(p.parent.name)
            la, lb, lc = (system.space_free_path(p) for p in (a, b, c))
            self.assertNotEqual(la, lb)
            self.assertEqual((Path(la).read_text(), Path(lb).read_text()), ("My Folder", "Other Folder"))
            self.assertIsNotNone(lc)
            self.assertFalse(any(ch.isspace() for ch in lc))
            self.assertTrue(lc.endswith(".lua"))
            self.assertEqual(Path(lc).read_text(), "plain")


class WindowsCaBundleTests(unittest.TestCase):
    """Clean Windows 11 installs ship ~15 cached root CAs; Python's OpenSSL
    doesn't trigger Windows's lazy root fetch, so HTTPS failed until the zip
    bundled Mozilla's CA roots beside python.exe (TODO 326)."""

    TEST_CA_PEM = (
        "-----BEGIN CERTIFICATE-----\n"
        "MIIBbDCCARKgAwIBAgIUH0Fmflb9cGsmYxItPLvpipF4kb0wCgYIKoZIzj0EAwIw\n"
        "GzEZMBcGA1UEAwwQQW5pbWVIdWIgVGVzdCBDQTAgFw0yNjEyMjEwMDE4MTVaGA8y\n"
        "MTI2MTEyNzAwMTgxNVowGzEZMBcGA1UEAwwQQW5pbWVIdWIgVGVzdCBDQTBZMBMG\n"
        "ByqGSM49AgEGCCqGSM49AwEHA0IABJPW2WEcAtcUdz2Ht/iyqNnKNVE9p/E4toTg\n"
        "CKRVCgFsk5W6NSuP9pRHP/wAd7hA1UU1Sn4EgBRJHsTIcZotjbyjMjAwMB0GA1Ud\n"
        "DgQWBBQgUk8MF2B6ZcQyRvDvl5jyKubVfTAPBgNVHRMBAf8EBTADAQH/MAoGCCqG\n"
        "SM49BAMCA0gAMEUCIFEMtVQpnIZvwEDQsbNoHCzfXvey6siubxU7Wl24yijIAiEA\n"
        "hf/LLB+cNwSftDRl3t9bsNhb1pS4DiiPycjOZR4NeaM=\n"
        "-----END CERTIFICATE-----\n"
    )

    def test_ca_bundle_off_windows_is_none(self):
        with patch.object(system, "WINDOWS", False):
            self.assertIsNone(system.ca_bundle())
            self.assertFalse(system.install_ca_bundle())

    def test_ca_bundle_finds_the_zips_own(self):
        self.assertEqual(system.BUNDLED_CA, support.ROOT.resolve() / "bundled" / "cacert.pem")
        with tempfile.TemporaryDirectory() as d:
            ca = Path(d) / "cacert.pem"
            ca.write_text(self.TEST_CA_PEM, encoding="ascii")
            with patch.object(system, "WINDOWS", True), patch.object(system, "BUNDLED_CA", ca):
                self.assertEqual(system.ca_bundle(), str(ca))

    def test_install_ca_bundle_adds_roots_even_in_unicode_path(self):
        import ssl
        orig_ctx = ssl.create_default_context
        orig_https = ssl._create_default_https_context
        self.addCleanup(setattr, ssl, "create_default_context", orig_ctx)
        self.addCleanup(setattr, ssl, "_create_default_https_context", orig_https)
        with tempfile.TemporaryDirectory(prefix="anime 日本語 ") as d:
            ca = Path(d) / "cacert.pem"
            ca.write_text(self.TEST_CA_PEM, encoding="ascii")
            env_clean = {k: v for k, v in os.environ.items() if k not in ("SSL_CERT_FILE", "SSL_CERT_DIR")}
            with patch.object(system, "WINDOWS", True), patch.dict(os.environ, env_clean, clear=True):
                before = orig_ctx().cert_store_stats()["x509_ca"]
                self.assertTrue(system.install_ca_bundle(ca))
                self.assertTrue(system.install_ca_bundle(ca))  # idempotent
                self.assertIs(ssl._create_default_https_context, ssl.create_default_context)
                self.assertNotIn("SSL_CERT_FILE", os.environ)
                after = ssl.create_default_context().cert_store_stats()["x509_ca"]
                self.assertEqual(after, before + 1)
                # Explicit cafile or SSL_CERT_FILE env override skips the bundled file.
                # (On Windows, create_default_context also calls load_verify_locations(cadata=...)
                # for the system ROOT/CA stores, so check specifically for our cafile.)
                other = str(Path(d) / "other.pem")
                with patch.object(ssl.SSLContext, "load_verify_locations") as load:
                    ssl.create_default_context(cafile=other)
                    self.assertFalse(any(c.kwargs.get("cafile") == str(ca) for c in load.call_args_list))
                    self.assertTrue(any((c.args and c.args[0] == other) or c.kwargs.get("cafile") == other
                                        for c in load.call_args_list))
                with patch.dict(os.environ, {"SSL_CERT_FILE": other}), \
                        patch.object(ssl.SSLContext, "load_verify_locations") as load:
                    ssl.create_default_context()
                    self.assertFalse(any(c.kwargs.get("cafile") == str(ca) for c in load.call_args_list))

    def test_smoke_checks_for_bundled_ca_and_license(self):
        smoke = (support.ROOT / "desktop" / "windows" / "smoke.py").read_text(encoding="utf-8")
        self.assertIn('"app/bundled/cacert.pem"', smoke)
        self.assertIn('"app/bundled/LICENSE-certifi.txt"', smoke)


class WindowsPackageTests(unittest.TestCase):
    """AnimeHub.exe must start on a clean Windows install without the Visual
    C++ Redistributable (VCRUNTIME140.dll, TODO 325)."""

    def fake_pe(self, dlls):
        """Minimal valid PE32+ with an .rdata import table listing `dlls`."""
        import struct
        pe_off = 0x80
        sec_rva, sec_raw = 0x1000, 0x200
        # Import descriptors (20 bytes each + 20-byte terminator), then NUL-terminated names.
        desc_len = (len(dlls) + 1) * 20
        descs, strings = bytearray(), bytearray()
        for name in dlls:
            name_rva = sec_rva + desc_len + len(strings)
            descs += struct.pack("<IIIII", 0, 0, 0, name_rva, 0)
            strings += name.encode("ascii") + b"\0"
        descs += b"\0" * 20
        rdata = bytes(descs + strings)

        opt = bytearray(240)
        struct.pack_into("<H", opt, 0, 0x20B)  # PE32+
        struct.pack_into("<I", opt, 108, 16)  # NumberOfRvaAndSizes
        struct.pack_into("<II", opt, 112 + 8, sec_rva, desc_len)  # Import table

        sec = bytearray(40)
        sec[:6] = b".rdata"
        struct.pack_into("<IIII", sec, 8, len(rdata), sec_rva, len(rdata), sec_raw)

        buf = bytearray(sec_raw)
        buf[:2] = b"MZ"
        struct.pack_into("<I", buf, 0x3C, pe_off)
        buf[pe_off:pe_off + 4] = b"PE\0\0"
        struct.pack_into("<HHIIIHH", buf, pe_off + 4, 0x8664, 1, 0, 0, 0, len(opt), 0)
        buf[pe_off + 24:pe_off + 24 + len(opt)] = opt
        buf[pe_off + 24 + len(opt):pe_off + 24 + len(opt) + 40] = sec
        return bytes(buf) + rdata

    def load_smoke(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("win_smoke", support.ROOT / "desktop" / "windows" / "smoke.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_windows_wrapper_statically_links_crt(self):
        cfg = (support.ROOT / "desktop" / ".cargo" / "config.toml").read_text(encoding="utf-8")
        self.assertIn('target_os = "windows"', cfg)
        self.assertIn('target_env = "msvc"', cfg)
        self.assertIn("target-feature=+crt-static", cfg)

    def test_smoke_rejects_vcruntime_import_and_accepts_static_crt(self):
        import zipfile
        smoke = self.load_smoke()
        bad_exe = self.fake_pe(["KERNEL32.dll", "VCRUNTIME140.dll"])
        good_exe = self.fake_pe(["KERNEL32.dll", "USER32.dll", "SHELL32.dll"])
        py_exe = self.fake_pe(["KERNEL32.dll", "python312.dll", "VCRUNTIME140.dll"])

        self.assertEqual(smoke.pe_imports(bad_exe), ["KERNEL32.dll", "VCRUNTIME140.dll"])
        self.assertEqual(smoke.pe_imports(good_exe), ["KERNEL32.dll", "USER32.dll", "SHELL32.dll"])

        def make_zip(exe_bytes, bundle_py_vcrt=True):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("AnimeHub/AnimeHub.exe", exe_bytes)
                z.writestr("AnimeHub/python/python.exe", py_exe)
                if bundle_py_vcrt:
                    z.writestr("AnimeHub/python/vcruntime140.dll", b"")
            buf.seek(0)
            return zipfile.ZipFile(buf)

        with make_zip(bad_exe) as z:
            with self.assertRaisesRegex(AssertionError, "VCRUNTIME140.dll"):
                smoke.check_runtime_deps(z)
        with make_zip(good_exe, bundle_py_vcrt=False) as z:
            with self.assertRaisesRegex(AssertionError, "VCRUNTIME140.dll"):
                smoke.check_runtime_deps(z)
        with make_zip(good_exe, bundle_py_vcrt=True) as z:
            smoke.check_runtime_deps(z)


if __name__ == "__main__":
    unittest.main()
