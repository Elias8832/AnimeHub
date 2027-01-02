"""The real thing where other tests can only fake it (TODO 148). The v0.4
Windows pass found its bugs (TODO 144–147) in what a fake can't show: a busy
pipe, a locked file, a name the disk refuses. GitHub runs this on real Windows
on every push (.github/workflows/tests.yml). No network: online episodes run
through STAND_IN below, which starts the player on a local file.

RealDisk needs nothing. RealMpv needs mpv and ffmpeg and takes a minute, so it
runs only with ANIME_HUB_REAL_TOOLS=1. It plays with no window and no sound."""

import http.client
import http.server
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support
from animehub import anicli, database, downloader, lengths, library, player, prepare, remote, server, settings, streaming, system
from animehub.config import apply_config, config, CONFIG

# ani-cli as the bridge sees it: its version, its two menus, its player and
# download settings. Nothing here knows a site. Written as bytes by the test:
# a checkout's CRLF line ends would break bash.
STAND_IN = b"""#!/bin/sh
# ANI_CLI_MENU ANI_CLI_PLAYER_FLAGS ANI_CLI_PLAYER ANI_CLI_MODE ANI_CLI_QUALITY
version_number="5.2.0"
episode="" download=""
while [ $# -gt 0 ]; do
    case "$1" in
        -V) echo "$version_number"; exit 0 ;;
        -d) download=1 ;;
        -e) episode=$2; shift ;;
    esac
    shift
done
printf '1 Test Show\\n' | "$ANI_CLI_MENU" "Select anime: " >/dev/null || exit 1
if [ -z "$episode" ]; then
    printf '1\\n2\\n3\\n' | "$ANI_CLI_MENU" "Select episode: "
    exit 0
fi
if [ -n "$download" ]; then
    cp "$HUB_TEST_FILE" "$ANI_CLI_DOWNLOAD_DIR/Test Show Episode $episode.mp4"
    exit
fi
"$ANI_CLI_PLAYER" $ANI_CLI_PLAYER_FLAGS "--force-media-title=Test Show Episode $episode" "$HUB_TEST_FILE"
"""
TITLES = ("Kaguya-sama: Love is War?", "Re:ZERO", 'A "quoted" title', "Fate/stay night", "Trailing dots...", "Show. ")


def wait_for(check, limit=20):
    end = time.time() + limit
    while time.time() < end:
        got = check()
        if got:
            return got
        time.sleep(0.1)
    return check()


class RealDisk(unittest.TestCase):
    """What this system's disk and shell really do."""

    def test_a_prepared_folder_goes_after_its_log_is_let_go(self):
        """Windows won't delete a file an ending run still holds open: the
        first run of Decision 49 left its folder behind (GitHub, 2026-10-31)."""
        d = Path(tempfile.mkdtemp(dir=support.TMP)) / "run"
        d.mkdir()
        log = open(d / "stderr.log", "ab")
        prepare.clean({"dir": d})
        time.sleep(0.3)
        log.close()
        self.assertTrue(wait_for(lambda: not d.exists(), 6))

    def test_a_stopped_run_takes_its_whole_tree(self):
        """A process whose parent already ended is outside taskkill's tree,
        and one Git Bash is still making when taskkill comes slips past it:
        either kept a prepared run's log open for good, so its folder stayed
        (TODO 158). Stopping a run ends everything it started."""
        d = Path(tempfile.mkdtemp(dir=support.TMP))
        script = d / "ani-cli"
        script.write_bytes(b"#!/bin/sh\n(sleep 60 &)\nsleep 60\n")
        script.chmod(0o755)
        log = d / "stderr.log"
        with mock.patch.object(anicli, "anicli_path", return_value=str(script)), \
                mock.patch.object(anicli, "anicli_check", return_value={"ok": True, "missing": []}), \
                mock.patch.object(anicli, "anicli_outdated", return_value=False), \
                open(log, "ab") as f:
            proc = anicli.anicli_spawn([], dict(os.environ), subprocess.DEVNULL, f)
        time.sleep(1.5)  # both sleeps are running
        anicli.stop_process_group(proc, system.SIGKILL)
        proc.wait(timeout=5)
        anicli.anicli_release(proc)

        def let_go():
            try:
                log.rename(d / "moved.log")
                return True
            except OSError:
                return False

        self.assertTrue(wait_for(let_go, 5), "something the run started still holds its log")

    def test_replace_outlasts_readers(self):
        """Windows refuses to replace an open file: a banner being served
        stayed upscaled with Sharper banners off (TODO 145). Readers come and
        go, as page requests do; with no gap at all a file can't be replaced."""
        d = Path(tempfile.mkdtemp(dir=support.TMP))
        target = d / "banner.jpg"
        target.write_bytes(b"x" * 500_000)
        stop = threading.Event()
        errors = []

        def read():
            while not stop.is_set():
                try:
                    system.read_bytes(target)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    errors.append(e)
                time.sleep(0.002)

        readers = [threading.Thread(target=read, daemon=True) for _ in range(3)]
        for t in readers:
            t.start()
        try:
            for n in range(100):
                tmp = d / f"{n}.tmp"
                tmp.write_bytes(b"y" * 500_000)
                system.replace(tmp, target)
        finally:
            stop.set()
            for t in readers:
                t.join()
        self.assertEqual(errors, [])

    def test_title_folders_can_be_made(self):
        """A new show's folder comes from its title (TODO 146)."""
        base = Path(tempfile.mkdtemp(dir=support.TMP))
        for title in TITLES:
            folder = base / " ".join(system.folder_name(title).split())
            folder.mkdir(exist_ok=True)
            (folder / "E01.mp4").write_bytes(b"x")
            self.assertTrue((folder / "E01.mp4").is_file(), title)

    def test_a_full_hub_answers_busy_every_time(self):
        """A phone over the connection limit gets its 503. Windows reset a link
        closed with the request still unread, and the 503 went with it (PR #213 CI)."""
        sem = threading.BoundedSemaphore(1)
        sem.acquire()  # the one slot is taken
        with mock.patch.object(config, "REMOTE_PORT", 0):
            self.assertTrue(remote.start(server.RemoteHandler))
        self.addCleanup(remote.stop)
        port = remote._listener["server"].server_address[1]
        with mock.patch.object(remote._listener["server"], "slots", sem):
            for _ in range(40):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c.request("POST", "/api/remote/pair", body=b"x" * 4096, headers={"Host": "192.168.1.20:8790"})
                self.assertEqual(c.getresponse().status, 503)
                c.close()

    @unittest.skipUnless(system.WINDOWS, "Windows")
    def test_an_update_swaps_in_beside_the_running_app(self):
        """Windows won't overwrite a running program, but lets it be moved
        (Decision 79). A copy of ping.exe stands in for AnimeHub.exe and keeps
        running, started in app\\ like the hub, while the zip swaps in."""
        from animehub import update
        from tests.test_update import NEW, OLD, Reply, snapshot, windows_zip
        root = Path(tempfile.mkdtemp(dir=support.TMP)) / "AnimeHub"
        for name, data in OLD.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(data)
        exe = root / "AnimeHub.exe"
        shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "PING.EXE", exe)
        running = subprocess.Popen([str(exe), "-n", "60", "127.0.0.1"], cwd=root / "app",
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(running.kill)
        time.sleep(0.5)
        with self.assertRaises(PermissionError):
            exe.write_bytes(b"MZ")  # what a plain overwrite gets
        body = windows_zip(NEW)
        found = {"download": update.DOWNLOADS + "x", "sha256": __import__("hashlib").sha256(body).hexdigest()}
        with mock.patch.object(update, "urlopen", return_value=Reply(body)):
            update._swap_zip(found, root)
        self.assertEqual((update._job["state"], update._job["error"]), ("done", None))
        self.assertIsNone(running.poll(), "the running app was stopped")
        self.assertEqual(snapshot(root)["AnimeHub.exe"], NEW["AnimeHub.exe"])
        self.assertEqual(snapshot(root)["app/hub.py"], NEW["app/hub.py"])
        self.assertNotIn("app/animehub/gone.py", snapshot(root))
        running.kill()
        running.wait(timeout=10)
        with mock.patch.object(update, "ROOT", root), mock.patch.object(update, "REPO", root / "app"), \
                mock.patch.object(update, "kind", return_value="windows"):
            self.assertTrue(wait_for(lambda: update.tidy() or not list(root.glob(".update-*")), 5), list(root.glob(".update-*")))

    @unittest.skipUnless(system.WINDOWS, "Windows")
    def test_an_update_swaps_the_python_it_runs_on(self):
        """Decision 129. A process on python\\python.exe installs a zip whose
        Python differs, goes on loading compiled modules of its own Python,
        and starts the new one. The new files are the same programs with a
        byte more; Windows holds them just the same."""
        from tests.test_update import NEW, windows_zip
        base = Path(sys.base_prefix)
        root = Path(tempfile.mkdtemp(dir=support.TMP)) / "Anime Hub"
        binaries = [base / "python.exe", *base.glob("python3*.dll"), *base.glob("vcruntime*.dll"),
                    *(p for p in (base / "DLLs").iterdir() if p.suffix in (".pyd", ".dll"))]
        pth = "python%d%d._pth" % sys.version_info[:2]
        lib = ("%s\n.\n../app\n" % (base / "Lib")).encode()
        for p in binaries:
            (root / "python").mkdir(parents=True, exist_ok=True)
            shutil.copy(p, root / "python" / p.name)
        (root / "python" / pth).write_bytes(lib)
        (root / "python" / "dropped.zip").write_bytes(b"the old library")
        files = {k: v for k, v in NEW.items() if not k.startswith("python/")}
        for name, data in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(b"old " + data)
        body = windows_zip({**files, "python/" + pth: lib,
                            **{"python/" + p.name: p.read_bytes() + b"\0" for p in binaries}})
        (root.parent / "new.zip").write_bytes(body)
        script = root.parent / "hub.py"
        script.write_text(textwrap.dedent("""
            import hashlib, subprocess, sys
            from pathlib import Path
            sys.path.insert(0, sys.argv[1])
            root = Path(sys.argv[2])
            from animehub import update
            body = (root.parent / "new.zip").read_bytes()
            update.urlopen = lambda *a, **k: Reply(body)
            import io
            class Reply(io.BytesIO):
                headers = {}
            for name in ("_zoneinfo", "_elementtree"):
                assert name not in sys.modules, name
            update._swap_zip({"download": update.DOWNLOADS + "x", "sha256": hashlib.sha256(body).hexdigest()}, root)
            assert update._job["state"] == "done", update._job
            import _zoneinfo, _elementtree
            assert ".update-" in _zoneinfo.__file__, _zoneinfo.__file__
            new = subprocess.run([sys.executable, "-c", "import ssl, _zoneinfo; print(_zoneinfo.__file__)"],
                                 capture_output=True, text=True)
            assert new.returncode == 0 and ".update-" not in new.stdout, new
        """), encoding="utf-8")
        env = {**os.environ, "XDG_CONFIG_HOME": str(root.parent / "config"), "XDG_DATA_HOME": str(root.parent / "share")}
        r = subprocess.run([root / "python" / "python.exe", script, support.ROOT, root], capture_output=True, text=True,
                           env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        from animehub import update
        for p in binaries:
            self.assertEqual((root / "python" / p.name).read_bytes(), p.read_bytes() + b"\0", p.name)
        with mock.patch.object(update, "ROOT", root), mock.patch.object(update, "REPO", root / "app"), \
                mock.patch.object(update, "kind", return_value="windows"):
            self.assertTrue(wait_for(lambda: update.tidy() or not list(root.glob(".update-*")), 5), list(root.glob(".update-*")))
        self.assertFalse((root / "python" / "dropped.zip").exists())

    def test_a_restart_brings_the_hub_back_in_its_own_place(self):
        """Restart now (after an install): a real hub stops, and a hub that
        started later answers on the same port while the process its starter
        holds stays the same (POSIX: exec; Windows: a child that waits). When
        the starter ends that process, nothing is left on the port: on
        Windows the job ends the new hub with it."""
        import socket
        import urllib.request
        base = Path(tempfile.mkdtemp(dir=support.TMP))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        cfg = base / "config.json"
        cfg.write_text(json.dumps({"port": port, "window": "none", "data_dir": str(base / "data")}))
        start = ("import sys; hub, cfg = sys.argv[1:3]; sys.argv = [hub, '--no-browser', '--config', cfg]; "
                 "sys.path.insert(0, %r); from animehub import server, update; update._job['state'] = 'done'; server.main()"
                 % str(support.ROOT))
        env = {**os.environ, "XDG_CONFIG_HOME": str(base / "config"), "XDG_DATA_HOME": str(base / "share")}
        hub = subprocess.Popen([sys.executable, "-c", start, str(support.ROOT / "hub.py"), str(cfg)], env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(hub.wait, 10)
        self.addCleanup(hub.kill)
        url = f"http://127.0.0.1:{port}"

        def started():
            try:
                with urllib.request.urlopen(url + "/api/settings", timeout=2) as r:
                    return json.loads(r.read())["update"]["started"]
            except (OSError, ValueError, KeyError):
                return None

        first = wait_for(started, 60)
        self.assertTrue(first, "the hub never answered")
        req = urllib.request.Request(url + "/api/update-restart", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(json.loads(r.read()), {"ok": True})
        self.assertTrue(wait_for(lambda: (started() or first) != first, 60), "no new hub answered")
        self.assertIsNone(hub.poll(), "the process its starter holds ended")
        hub.kill()
        hub.wait(timeout=10)

        def gone():
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return False
            except OSError:
                return True

        self.assertTrue(wait_for(gone, 10), "a hub outlived its starter")

    @unittest.skipUnless(system.WINDOWS and system.git_bash(), "Windows with Git for Windows")
    def test_git_bash_brings_what_ani_cli_needs(self):
        """curl, sed and grep aren't on a normal Windows PATH (TODO 147)."""
        path = os.path.join(os.environ["SystemRoot"], "System32")
        with mock.patch.dict(os.environ, {"PATH": path}):
            self.assertEqual(system.script_needs(anicli.ANICLI_TOOLS), [])
            r = subprocess.run([system.git_bash(), "-c", "command -v curl && command -v sed && command -v grep"],
                               capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(system.WINDOWS, "Windows")
    def test_a_start_menu_shortcut_is_made(self):
        """Decision 87: a real .lnk through PowerShell, in a folder with a space
        and an apostrophe, pointing at the exe."""
        folder = Path(tempfile.mkdtemp(dir=support.TMP)) / "Start Menu's Programs"
        exe = Path(sys.executable)
        self.assertTrue(system.add_start_menu(exe, folder))
        r = subprocess.run([system.powershell(), "-NoProfile", "-Command",
                            "(New-Object -ComObject WScript.Shell).CreateShortcut($env:L).TargetPath"],
                           env={**os.environ, "L": str(folder / system.SHORTCUT)}, capture_output=True, text=True)
        self.assertEqual(os.path.normcase(r.stdout.strip()), os.path.normcase(str(exe)))

    @unittest.skipUnless(system.WINDOWS, "Windows")
    def test_a_show_linked_by_a_junction(self):
        """mklink /J needs no admin, unlike a symlink. A junction whose target
        is gone still lists as a folder, so the scan said "Some folders could
        not be read"; and Open the folder resolved the junction out of the
        library and refused it (v0.5 Windows pass)."""
        import _winapi
        from animehub import server
        base = Path(tempfile.mkdtemp(dir=support.TMP))
        lib, disk = base / "library", base / "other disk" / "Frieren"
        lib.mkdir()
        disk.mkdir(parents=True)
        (disk / "Frieren - 01.mkv").write_bytes(b"x")
        _winapi.CreateJunction(str(disk), str(lib / "Frieren"))
        apply_config(dict(CONFIG, library_root=lib, data_dir=base / "data"))
        self.addCleanup(apply_config, CONFIG)
        config.DATA.mkdir(parents=True)
        database.init_db()
        library._scan_memo["sig"] = None
        show, = library.scan_library()
        with mock.patch.object(system, "open_external") as opened:
            server.open_show_folder(show["id"])
        self.assertEqual(os.path.normcase(opened.call_args[0][0]), os.path.normcase(lib / "Frieren"))
        disk.rename(disk.with_name("away"))
        self.assertEqual(library.scan_library(), [])
        self.assertEqual(library.scan_state["state"], "ok")
        disk.with_name("away").rename(disk)
        self.assertEqual([s["title"] for s in library.scan_library()], ["Frieren"])  # no folder in the library changed

    @unittest.skipUnless(system.WINDOWS, "Windows")
    def test_windows_takes_a_toast(self):
        """TODO 339: the real PowerShell and WinRT accept our toast, and Windows
        knows the app that sends it (an unknown one is dropped without an error)."""
        import winreg
        from animehub import notify
        xml = notify._build_windows_toast_xml('Fate & "Zero" <test>', "Episode 1 is out", "http://127.0.0.1:8787/",
                                              str(notify._DEFAULT_ICON), [("Play", "http://127.0.0.1:8787/")])
        self.assertEqual(notify._show_windows_toast(shutil.which("powershell.exe"), xml), "")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software\\Classes\\AppUserModelId\\" + notify.WINDOWS_APP_ID) as key:
            self.assertEqual(winreg.QueryValueEx(key, "DisplayName")[0], "Anime Hub")

    @unittest.skipUnless(system.WINDOWS, "Windows")
    def test_toasts_switched_off_in_windows_are_told(self):
        """Windows takes the toast, shows nothing and reports no error."""
        import winreg
        from animehub import notify
        path = "Software\\Microsoft\\Windows\\CurrentVersion\\Notifications\\Settings\\AnimeHubTest"
        with mock.patch.object(notify, "WINDOWS_APP_ID", "AnimeHubTest"):
            before = notify._windows_off()
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
                self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, path)
                winreg.SetValueEx(key, "Enabled", 0, winreg.REG_DWORD, 0)
            self.assertIn("off in Windows", notify._windows_off())
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, "Enabled", 0, winreg.REG_DWORD, 1)
            self.assertEqual(notify._windows_off(), before)

    @unittest.skipUnless(system.WINDOWS, "Windows")
    def test_a_window_comes_to_the_front(self):
        """Windows gives the front only to a program the user just worked with:
        a full-screen episode opened behind the app. Two windows of other
        programs, the first one asked for once the second is in front."""
        import ctypes
        user32 = ctypes.WinDLL("user32")
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        code = textwrap.dedent("""
            import ctypes, sys
            from ctypes import wintypes
            u = ctypes.WinDLL("user32")
            u.CreateWindowExW.restype = wintypes.HWND
            u.SetForegroundWindow.argtypes = [wintypes.HWND]
            w = u.CreateWindowExW(0, "STATIC", "Anime Hub test", 0x10CF0000, 50, 50, 300, 200, None, None, None, None)
            u.SetForegroundWindow(w)
            print(w, flush=True)
            m = wintypes.MSG()
            while u.GetMessageW(ctypes.byref(m), None, 0, 0) > 0:
                u.DispatchMessageW(ctypes.byref(m))
        """)
        windows = []
        for _ in range(2):
            p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, **system.quiet())
            self.addCleanup(p.stdout.close)
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
            windows.append(int(p.stdout.readline()))
        time.sleep(0.5)
        if not user32.GetForegroundWindow():
            self.skipTest("no desktop to show windows on")
        for window in (windows[0], windows[1], windows[0]):
            self.assertTrue(system.bring_to_front(window))
            self.assertEqual(user32.GetForegroundWindow(), window)
        self.assertFalse(system.bring_to_front(1))  # no such window

    @unittest.skipUnless(system.WINDOWS, "Windows")
    def test_the_players_window_is_the_apps(self):
        """Another program's window gets the app's place in the taskbar and its
        icon: mpv stood there as a program of its own."""
        import ctypes
        from ctypes import wintypes
        code = textwrap.dedent("""
            import ctypes
            from ctypes import wintypes
            u = ctypes.WinDLL("user32")
            u.CreateWindowExW.restype = wintypes.HWND
            print(u.CreateWindowExW(0, "STATIC", "Anime Hub test", 0x10CF0000, 50, 50, 300, 200, None, None, None, None), flush=True)
            m = wintypes.MSG()
            while u.GetMessageW(ctypes.byref(m), None, 0, 0) > 0:
                u.DispatchMessageW(ctypes.byref(m))
        """)
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, **system.quiet())
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        window = int(p.stdout.readline())
        user32 = ctypes.WinDLL("user32")
        user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.SendMessageW.restype = ctypes.c_void_p

        def icons():
            return [user32.SendMessageW(window, 0x7F, kind, 0) for kind in (0, 1)]  # WM_GETICON
        self.assertEqual(icons(), [None, None])
        self.assertIsNotNone(system.window_in_front(window))
        self.assertTrue(system.dress_window(window))  # no AnimeHub.exe: the web app's picture
        first = icons()
        self.assertTrue(all(first))
        self.assertTrue(system.dress_window(window))
        self.assertEqual(icons(), first)  # the same two for every episode
        self.assertTrue(system.dress_window(window, sys.executable))  # an exe's own icon, and what a pin starts
        self.assertTrue(all(icons()))
        self.assertNotEqual(icons(), first)
        self.assertEqual(self.window_text(window, 5), "AnimeHub")
        self.assertEqual(self.window_text(window, 2), f'"{sys.executable}"')
        self.assertFalse(system.dress_window(1))  # no such window
        self.assertIsNone(system.window_in_front(1))

    def window_text(self, window, number):
        """One of a window's System.AppUserModel texts, read back from Windows."""
        import ctypes
        import uuid

        def guid(text):
            return uuid.UUID(text).bytes_le
        ole32, shell32 = ctypes.WinDLL("ole32"), ctypes.WinDLL("shell32")
        shell32.SHGetPropertyStoreForWindow.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p]
        ole32.CoInitializeEx(None, 2)
        self.addCleanup(ole32.CoUninitialize)
        store = ctypes.c_void_p()
        self.assertEqual(shell32.SHGetPropertyStoreForWindow(window, guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"), ctypes.byref(store)), 0)
        table = ctypes.cast(ctypes.cast(store, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        value = (ctypes.c_void_p * 3)()  # PROPVARIANT: its kind, then the text's address
        key = guid("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3") + number.to_bytes(4, "little")
        get = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p)(table[5])
        self.assertEqual(get(store, key, ctypes.byref(value)), 0)
        self.assertEqual((value[0] or 0) & 0xFFFF, 31)  # VT_LPWSTR
        text = ctypes.wstring_at(value[1])
        ole32.PropVariantClear(ctypes.byref(value))
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])(store)
        return text

    @unittest.skipUnless(system.WINDOWS, "Windows")
    def test_the_stored_path_is_read(self):
        """Decision 87: Windows' own PATH from the registry holds System32."""
        dirs = [os.path.normcase(d.rstrip("\\")) for d in system.stored_path_dirs()]
        self.assertIn(os.path.normcase(os.path.join(os.environ["SystemRoot"], "System32")), dirs)

    def test_outdated_ani_cli_on_unlinked_play_signals_upgrade(self):
        """TODO 307: playing an unlinked online show with an outdated ani-cli
        (5.1.0 < 5.2) keeps needs_upgrade=True through stream_match and
        stream_autolink so /api/play returns anicli_update=True."""
        base = Path(tempfile.mkdtemp(dir=support.TMP))
        script = base / "ani-cli"
        script.write_bytes(STAND_IN.replace(b'version_number="5.2.0"', b'version_number="5.1.0"'))
        script.chmod(0o755)
        apply_config(dict(CONFIG, library_root=base / "lib", data_dir=base / "data"))
        self.addCleanup(apply_config, CONFIG)
        config.DATA.mkdir(parents=True)
        (base / "lib").mkdir()
        database.init_db()
        anicli._anicli_versions.clear()
        anicli._anicli_checks.clear()
        self.addCleanup(anicli._anicli_versions.clear)
        self.addCleanup(anicli._anicli_checks.clear)
        meta = {"id": 900099, "title": {"english": "Frieren", "romaji": "Sousou no Frieren"},
                "synonyms": [], "episodes": 28, "status": "FINISHED"}
        with mock.patch.object(anicli, "anicli_path", return_value=str(script)), \
                mock.patch.object(system, "find_program", return_value="mpv"), \
                mock.patch.object(streaming, "release_meta", return_value=meta):
            res = streaming.start_stream("stream:900099:1")
        self.assertTrue(res.get("anicli_update"), res)
        self.assertIn("5.1.0", res.get("error") or "")


@unittest.skipUnless(os.environ.get("ANIME_HUB_REAL_TOOLS"), "set ANIME_HUB_REAL_TOOLS=1 to play for real")
class RealPlayerScripts(unittest.TestCase):
    def test_controls_load_in_real_mpv(self):
        """Decision 52: mpv runs the player look and finds its fonts' folder."""
        mpv = system.find_program("mpv")
        if not (os.environ.get("ANIME_HUB_REAL_TOOLS") and mpv):
            self.skipTest("needs ANIME_HUB_REAL_TOOLS and mpv")
        for look in player.PLAYER_LOOKS.values():
            with self.subTest(look.name):
                run = subprocess.run([mpv, "--no-config", "--vo=null", "--ao=null", "--osc=no", "--msg-level=all=warn", "--frames=5",
                                      "av://lavfi:testsrc=d=1", f"--script={player.SKIP_CREDITS_LUA}", f"--script={look}",
                                      f"--script={player.PLAYER_MOUSE_LUA}", f"--script={player.PLAYER_THUMB_LUA}",
                                      f"--osd-fonts-dir={player.PLAYER_FONTS}"], capture_output=True, text=True, timeout=30)
                self.assertNotIn("Lua error", run.stdout + run.stderr)
                self.assertNotIn("error loading", (run.stdout + run.stderr).lower())

    def test_left_click_pauses_while_mouse_moves(self):
        """Moving the mouse during a left-click in fullscreen (or slightly when
        windowed) must still pause instead of being canceled by VO dragging."""
        mpv = system.find_program("mpv")
        if not (os.environ.get("ANIME_HUB_REAL_TOOLS") and mpv):
            self.skipTest("needs ANIME_HUB_REAL_TOOLS and mpv")
        sock = player.ipc_socket_path()
        proc = subprocess.Popen(
            [mpv, "--no-config", "--vo=null", "--ao=null", "--idle=yes",
             "--fullscreen=yes", f"--input-ipc-server={sock}",
             f"--script={player.PLAYER_LOOKS['soft']}",
             f"--script={player.PLAYER_MOUSE_LUA}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    if player.mpv_ipc(sock, ["get_property", "pid"], timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.05)
            player.mpv_ipc(sock, ["script-message", "anime-hub-info", json.dumps({
                "prefs": {"click": "pause", "click_windowed": "off", "double": "fullscreen",
                          "right": "menu", "right_double": "own", "priority": "settings"}
            })])
            time.sleep(0.05)
            # Fullscreen: even a large 50 px sweep while clicking must pause.
            player.mpv_ipc(sock, ["mouse", 400, 300])
            player.mpv_ipc(sock, ["keydown", "MBTN_LEFT"])
            player.mpv_ipc(sock, ["mouse", 450, 320])
            player.mpv_ipc(sock, ["keyup", "MBTN_LEFT"])
            time.sleep(0.05)
            self.assertTrue((player.mpv_ipc(sock, ["get_property", "pause"]) or {}).get("data"))
            # Windowed with click_windowed="off": clicking must leave pause unchanged.
            player.mpv_ipc(sock, ["set_property", "fullscreen", False])
            time.sleep(0.35)
            player.mpv_ipc(sock, ["mouse", 400, 300])
            player.mpv_ipc(sock, ["keydown", "MBTN_LEFT"])
            player.mpv_ipc(sock, ["keyup", "MBTN_LEFT"])
            time.sleep(0.05)
            self.assertTrue((player.mpv_ipc(sock, ["get_property", "pause"]) or {}).get("data"))
            # Double-click from windowed -> fullscreen must not fire the fullscreen pause on release.
            player.mpv_ipc(sock, ["set_property", "pause", False])
            time.sleep(0.35)
            player.mpv_ipc(sock, ["keydown", "MBTN_LEFT"])
            player.mpv_ipc(sock, ["keyup", "MBTN_LEFT"])
            player.mpv_ipc(sock, ["keydown", "MBTN_LEFT"])
            time.sleep(0.05)
            player.mpv_ipc(sock, ["keyup", "MBTN_LEFT"])
            time.sleep(0.05)
            self.assertTrue((player.mpv_ipc(sock, ["get_property", "fullscreen"]) or {}).get("data"))
            self.assertFalse((player.mpv_ipc(sock, ["get_property", "pause"]) or {}).get("data"))
            # Windowed with click_windowed="pause": even a large 80 px mouse sweep while clicking pauses.
            player.mpv_ipc(sock, ["script-message", "anime-hub-info", json.dumps({
                "prefs": {"click": "pause", "click_windowed": "pause", "double": "fullscreen",
                          "right": "menu", "right_double": "own", "priority": "settings"}
            })])
            player.mpv_ipc(sock, ["set_property", "fullscreen", False])
            time.sleep(0.35)
            player.mpv_ipc(sock, ["mouse", 400, 300])
            player.mpv_ipc(sock, ["keydown", "MBTN_LEFT"])
            player.mpv_ipc(sock, ["mouse", 480, 340])
            player.mpv_ipc(sock, ["keyup", "MBTN_LEFT"])
            time.sleep(0.05)
            self.assertTrue((player.mpv_ipc(sock, ["get_property", "pause"]) or {}).get("data"))
        finally:
            proc.terminate()
            try:
                _, err = proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                _, err = proc.communicate(timeout=3)
            if isinstance(sock, str) and not sock.startswith("\\\\") and os.path.exists(sock):
                os.unlink(sock)
        self.assertNotIn("Lua error", err or "")

    def test_moved_speed_hotkeys_show_osd_in_real_mpv(self):
        """Rebound speed hotkeys in player-mouse.lua must emit mpv's OSD speed
        message (osd-auto), matching mpv's untouched default keys."""
        mpv = system.find_program("mpv")
        if not (os.environ.get("ANIME_HUB_REAL_TOOLS") and mpv):
            self.skipTest("needs ANIME_HUB_REAL_TOOLS and mpv")
        sock = player.ipc_socket_path()
        proc = subprocess.Popen(
            [mpv, "--no-config", "--vo=null", "--ao=null", "--osc=no", "--no-osd-bar",
             "--term-osd=force", "--term-status-msg=", f"--input-ipc-server={sock}",
             f"--script={player.PLAYER_MOUSE_LUA}", "av://lavfi:color=c=black:s=64x64:d=10"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    if (player.mpv_ipc(sock, ["get_property", "duration"], timeout=0.5) or {}).get("data"):
                        break
                except OSError:
                    pass
                time.sleep(0.05)
            player.mpv_ipc(sock, ["script-message", "anime-hub-info", json.dumps({
                "prefs": {
                    "priority": "settings",
                    "keys": {
                        "bind": {"speed_up": "PGUP", "speed_down": "PGDWN"},
                        "bind2": {"speed_reset": "r"},
                        "free": ["]", "["],
                        "all": {"back": "LEFT", "forward": "RIGHT"},
                    },
                }
            })])
            time.sleep(0.05)
            player.mpv_ipc(sock, ["keypress", "PGUP"])
            time.sleep(0.08)
            up_speed = (player.mpv_ipc(sock, ["get_property", "speed"]) or {}).get("data")
            player.mpv_ipc(sock, ["keypress", "PGDWN"])
            time.sleep(0.08)
            down_speed = (player.mpv_ipc(sock, ["get_property", "speed"]) or {}).get("data")
            player.mpv_ipc(sock, ["keypress", "PGUP"])
            time.sleep(0.08)
            player.mpv_ipc(sock, ["keypress", "r"])
            time.sleep(0.08)
            reset_speed = (player.mpv_ipc(sock, ["get_property", "speed"]) or {}).get("data")
            player.mpv_ipc(sock, ["quit"])
            out, err = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=3)
            if isinstance(sock, str) and not sock.startswith("\\\\") and os.path.exists(sock):
                os.unlink(sock)
        self.assertNotIn("Lua error", (out or "") + (err or ""))
        self.assertAlmostEqual(up_speed, 1.1, places=2)
        self.assertAlmostEqual(down_speed, 1.0, places=2)
        self.assertAlmostEqual(reset_speed, 1.0, places=2)
        lines = [ln.strip() for ln in (out or "").splitlines()]
        self.assertIn("Speed: 1.1", lines)
        self.assertIn("Speed: 1", lines)

    def test_jumps_keep_a_separate_sound_track(self):
        """TODO 371: an online episode can bring its sound as a second file. A
        jump to a keyframe left it silent until the picture caught up, so
        every jump key (mpv's own too) must land on the exact second."""
        mpv, ffmpeg = system.find_program("mpv"), system.find_program("ffmpeg")
        if not (os.environ.get("ANIME_HUB_REAL_TOOLS") and mpv and ffmpeg):
            self.skipTest("needs ANIME_HUB_REAL_TOOLS, mpv and ffmpeg")
        tmp = Path(tempfile.mkdtemp(dir=support.TMP))
        video, audio = tmp / "v.mkv", tmp / "a.mka"
        # One keyframe every 50 s, as far apart as a jump can miss.
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=200",
                        "-c:v", "mpeg4", "-g", "500", "-sc_threshold", "1000000000", str(video),
                        "-f", "lavfi", "-i", "sine=duration=200", "-map", "1:a", "-c:a", "aac", str(audio)],
                       check=True, timeout=60)
        sock = player.ipc_socket_path()
        proc = subprocess.Popen(
            [mpv, "--no-config", "--vo=null", "--ao=null", "--osc=no", "--pause", "--start=140",
             f"--input-ipc-server={sock}", f"--script={player.PLAYER_MOUSE_LUA}", f"--audio-file={audio}", str(video)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")

        def get(name):
            try:
                return (player.mpv_ipc(sock, ["get_property", name], timeout=0.5) or {}).get("data")
            except OSError:
                return None

        def at(second):
            return lambda: get("seeking") is False and abs((get("time-pos") or 0) - second) < 0.3

        try:
            self.assertTrue(wait_for(at(140)))
            player.mpv_ipc(sock, ["script-message", "anime-hub-info", json.dumps({"prefs": {
                "priority": "settings", "skip": 10, "keys": {"all": {"back": "LEFT", "forward": "RIGHT"}}}})])
            time.sleep(0.2)
            for key, second in (("LEFT", 130), ("DOWN", 70), ("RIGHT", 80)):
                player.mpv_ipc(sock, ["keypress", key])
                self.assertTrue(wait_for(at(second), 5), f"{key} landed on {get('time-pos')}, not {second}")
            player.mpv_ipc(sock, ["set_property", "pause", False])
            player.mpv_ipc(sock, ["keypress", "LEFT"])
            time.sleep(1)
            self.assertAlmostEqual(get("audio-pts") or 0, get("time-pos"), delta=0.5)
            player.mpv_ipc(sock, ["quit"])
            _, err = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=3)
            if isinstance(sock, str) and not sock.startswith("\\\\") and os.path.exists(sock):
                os.unlink(sock)
        self.assertNotIn("Lua error", err or "")

    def test_a_ring_turns_while_a_stream_has_run_dry(self):
        """TODO 377: out of loaded video, mpv stands still without a word. The
        ring comes then, not for a pause, and goes when the rest arrives."""
        mpv, ffmpeg = system.find_program("mpv"), system.find_program("ffmpeg")
        if not (os.environ.get("ANIME_HUB_REAL_TOOLS") and mpv and ffmpeg):
            self.skipTest("needs ANIME_HUB_REAL_TOOLS, mpv and ffmpeg")
        tmp = Path(tempfile.mkdtemp(dir=support.TMP))
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=30",
                        "-c:v", "mpeg4", "-b:v", "1M", "-f", "mpegts", str(tmp / "v.ts")], check=True, timeout=60)
        clip, rest = (tmp / "v.ts").read_bytes(), threading.Event()

        class Dry(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.end_headers()
                try:
                    self.wfile.write(clip[:len(clip) // 6])
                    rest.wait(40)
                    self.wfile.write(clip[len(clip) // 6:])
                except OSError:
                    pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Dry)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(rest.set)
        sock = player.ipc_socket_path()
        proc = subprocess.Popen(
            [mpv, "--no-config", "--vo=null", "--ao=null", "--osc=no", f"--input-ipc-server={sock}",
             f"--script={player.PLAYER_WAIT_LUA}", "--script-opts-append=animehub_wait-look=soft", f"http://127.0.0.1:{srv.server_address[1]}/v.ts"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")

        def get(name):
            try:
                return (player.mpv_ipc(sock, ["get_property", name], timeout=0.5) or {}).get("data")
            except OSError:
                return None

        def ring():
            return get("user-data/anime-hub/waiting") is True

        try:
            self.assertTrue(wait_for(lambda: (get("time-pos") or 0) > 1))
            self.assertFalse(ring())
            self.assertTrue(wait_for(ring), f"no ring at {get('time-pos')}")
            player.mpv_ipc(sock, ["set_property", "pause", True])
            self.assertTrue(wait_for(lambda: not ring(), 3), "the ring turns in a pause")
            player.mpv_ipc(sock, ["set_property", "pause", False])
            self.assertTrue(wait_for(ring, 5))
            at = get("time-pos")
            rest.set()
            self.assertTrue(wait_for(lambda: not ring() and get("time-pos") > at, 10), "the ring stayed")
            player.mpv_ipc(sock, ["quit"])
            _, err = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=3)
            if isinstance(sock, str) and not sock.startswith("\\\\") and os.path.exists(sock):
                os.unlink(sock)
        self.assertNotIn("Lua error", err or "")

    def test_custom_hud_silences_raw_osd_in_real_mpv(self):
        """With Float or Dock loaded, the custom HUD silences raw mpv OSD text
        (osd-level=0, user-data/anime-hub/hud=true) while rebound speed & skip
        hotkeys work cleanly with zero Lua errors."""
        mpv = system.find_program("mpv")
        if not (os.environ.get("ANIME_HUB_REAL_TOOLS") and mpv):
            self.skipTest("needs ANIME_HUB_REAL_TOOLS and mpv")
        for look in player.PLAYER_LOOKS.values():
            with self.subTest(look.name):
                sock = player.ipc_socket_path()
                proc = subprocess.Popen(
                    [mpv, "--no-config", "--vo=null", "--ao=null", "--osc=no", "--no-osd-bar",
                     "--term-osd=force", "--term-status-msg=", f"--input-ipc-server={sock}",
                     f"--script={look}", f"--script={player.PLAYER_MOUSE_LUA}",
                     "av://lavfi:color=c=black:s=64x64:d=30"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                )
                try:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        try:
                            if (player.mpv_ipc(sock, ["get_property", "duration"], timeout=0.5) or {}).get("data"):
                                break
                        except OSError:
                            pass
                        time.sleep(0.05)
                    player.mpv_ipc(sock, ["script-message", "anime-hub-info", json.dumps({
                        "prefs": {
                            "skip": 10, "priority": "settings",
                            "keys": {"bind": {"speed_up": "PGUP", "speed_down": "PGDWN"},
                                     "free": ["]", "["], "all": {"back": "LEFT", "forward": "RIGHT"}},
                        }
                    })])
                    osd_level = (player.mpv_ipc(sock, ["get_property", "osd-level"]) or {}).get("data")
                    hud_flag = (player.mpv_ipc(sock, ["get_property", "user-data/anime-hub/hud"]) or {}).get("data")
                    player.mpv_ipc(sock, ["keypress", "PGUP"])
                    time.sleep(0.08)
                    up_speed = (player.mpv_ipc(sock, ["get_property", "speed"]) or {}).get("data")
                    player.mpv_ipc(sock, ["keypress", "RIGHT"])
                    time.sleep(0.08)
                    player.mpv_ipc(sock, ["quit"])
                    out, err = proc.communicate(timeout=5)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate(timeout=3)
                    if isinstance(sock, str) and not sock.startswith("\\\\") and os.path.exists(sock):
                        os.unlink(sock)
                self.assertNotIn("Lua error", (out or "") + (err or ""))
                self.assertEqual(osd_level, 0)
                self.assertTrue(hud_flag)
                self.assertAlmostEqual(up_speed, 1.1, places=2)
                self.assertNotIn("Speed: 1.1", out or "")


@unittest.skipUnless(os.environ.get("ANIME_HUB_REAL_TOOLS"), "set ANIME_HUB_REAL_TOOLS=1 to play for real")
class RealArtCopies(unittest.TestCase):
    def test_mpv_makes_the_smaller_copies(self):
        """Decision 86: the phone's banner copy and a PNG cover's JPEG, made by
        the real mpv (its encoder, on Windows too)."""
        from animehub import artsize, upscale
        mpv = system.find_program("mpv")
        if not mpv:
            raise AssertionError("ANIME_HUB_REAL_TOOLS is set but mpv is missing")
        tmp = Path(tempfile.mkdtemp(dir=support.TMP))
        posters = tmp / "posters"
        posters.mkdir()
        for name, value in (("POSTERS", posters), ("CACHE", tmp)):
            self.addCleanup(setattr, config, name, getattr(config, name))
            setattr(config, name, value)
        self.addCleanup(artsize._swept.clear)
        artsize._swept.append(1)
        for name, size in (("a.banner.jpg", "3000x632"), ("c.jpg", "460x650")):
            src = tmp / f"{name}.png"
            subprocess.run([mpv, "--no-config", "--really-quiet", "--frames=1", f"--o={src}", "--ovc=png", "--ofopts=update=1",
                            f"av://lavfi:testsrc2=s={size}:d=1"], capture_output=True, timeout=60, check=True)
            src.rename(posters / name)  # saved art keeps .jpg, whatever is inside
        got = artsize.pick(posters / "a.banner.jpg", 2400)
        data = got.read_bytes()
        self.assertEqual(got.parent, artsize.folder())
        self.assertEqual(upscale.image_dimensions(data)[0], 2400)
        self.assertEqual(data[:2], b"\xff\xd8")
        self.assertFalse(upscale.jpeg_looks_blank(data))
        cover = artsize.pick(posters / "c.jpg", 2400)
        self.assertEqual(cover.read_bytes()[:2], b"\xff\xd8")
        self.assertEqual(upscale.image_dimensions(cover.read_bytes()), (460, 650))

    def test_mpv_catches_half_black_upscaled_banner(self):
        """Partial-black upscale guard via real mpv (Linux and Windows):
        rejects a half-black output while passing a clean upscale and a banner
        whose original art legitimately has wide black side borders."""
        from animehub import upscale
        mpv = system.find_program("mpv")
        if not mpv:
            raise AssertionError("ANIME_HUB_REAL_TOOLS is set but mpv is missing")
        tmp = Path(tempfile.mkdtemp(dir=support.TMP))
        src = tmp / "src.jpg"
        good = tmp / "good.jpg"
        half_black = tmp / "half_black.jpg"
        bordered_src = tmp / "bordered_src.jpg"
        bordered_out = tmp / "bordered_out.jpg"
        base = [mpv, "--no-config", "--load-scripts=no", "--really-quiet", "--frames=1",
                "--ovc=mjpeg", "--ovcopts=qmin=2,qmax=2", "--ofopts=update=1"]
        for out, vf in (
            (src, "format=yuvj420p"),
            (good, "scale=1900:400,format=yuvj420p"),
            (half_black, "scale=1900:400,drawbox=x=0:y=ih/2:w=iw:h=ih/2:color=black:t=fill,format=yuvj420p"),
            (bordered_src, "drawbox=x=0:y=0:w=iw*0.4:h=ih:color=black:t=fill,drawbox=x=iw*0.6:y=0:w=iw*0.4:h=ih:color=black:t=fill,format=yuvj420p"),
            (bordered_out, "scale=1900:400,drawbox=x=0:y=0:w=iw*0.4:h=ih:color=black:t=fill,drawbox=x=iw*0.6:y=0:w=iw*0.4:h=ih:color=black:t=fill,format=yuvj420p"),
        ):
            subprocess.run([*base, f"--vf=lavfi=[{vf}]", f"--o={out}", "av://lavfi:testsrc2=s=950x200:d=1"],
                           capture_output=True, timeout=60, check=True)
        self.assertTrue(upscale.picture_matches(src, good))
        self.assertFalse(upscale.picture_matches(src, half_black))
        self.assertTrue(upscale.picture_matches(bordered_src, bordered_out))


@unittest.skipUnless(os.environ.get("ANIME_HUB_REAL_TOOLS"), "set ANIME_HUB_REAL_TOOLS=1 to play for real")
class RealAniListCopies(unittest.TestCase):
    def test_mpv_tells_see_through_from_solid_and_copies_the_solid_one(self):
        """Decision 90: AniList's PNG covers as JPEGs for a phone. The real
        mpv reads a PNG's alpha (raw output, on Windows too) and makes the
        copy; a see-through picture is left alone."""
        from animehub import alpics, upscale
        mpv = system.find_program("mpv")
        if not mpv:
            raise AssertionError("ANIME_HUB_REAL_TOOLS is set but mpv is missing")
        tmp = Path(tempfile.mkdtemp(dir=support.TMP))
        self.addCleanup(setattr, config, "CACHE", config.CACHE)
        config.CACHE = tmp
        self.addCleanup(alpics._swept.clear)
        alpics._swept.append(1)
        self.addCleanup(alpics._failed.clear)
        pngs = {}
        for name, source in (("solid", "testsrc2=s=460x650:d=1,format=rgba"),
                             ("clear", "testsrc2=s=460x650:d=1,format=rgba,colorchannelmixer=aa=0.4")):
            src = tmp / f"{name}.png"
            subprocess.run([mpv, "--no-config", "--really-quiet", "--frames=1", f"--o={src}", "--ovc=png", "--ofopts=update=1",
                            "--vf=format=rgba", f"av://lavfi:{source}"], capture_output=True, timeout=60, check=True)
            pngs[name] = src.read_bytes()
            self.assertEqual(pngs[name][25], 6, "the test picture has no alpha channel")  # IHDR colour type: RGBA
            self.assertIs(alpics._opaque(src), name == "solid")
        for name, rel in (("solid", "media/anime/cover/large/bx1-solid.png"), ("clear", "media/anime/cover/large/bx2-clear.png")):
            with mock.patch.object(alpics.metadata, "_fetch_image", return_value=pngs[name]):
                out = alpics.copy(rel)
            if name == "solid":
                data = out.read_bytes()
                self.assertEqual((data[:2], upscale.image_dimensions(data)), (b"\xff\xd8", (460, 650)))
                self.assertFalse(upscale.jpeg_looks_blank(data))
            else:
                self.assertIsNone(out)
                self.assertTrue(alpics.kept(rel))
        self.assertEqual(sorted(p.suffix for p in alpics.folder().iterdir()), [".jpg", ".keep"])  # nothing left over


@unittest.skipUnless(os.environ.get("ANIME_HUB_REAL_TOOLS"), "set ANIME_HUB_REAL_TOOLS=1 to play for real")
class RealMpv(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mpv, cls.ffmpeg = system.find_program("mpv"), system.find_program("ffmpeg")
        if not (cls.mpv and cls.ffmpeg):
            raise AssertionError("ANIME_HUB_REAL_TOOLS is set but mpv or ffmpeg is missing")  # never a quiet skip
        base = Path(tempfile.mkdtemp(dir=support.TMP))
        home = base / "mpv-home"
        home.mkdir()
        # vo: a list whose first one always works, so a run started ahead can tell it got it back (TODO 214)
        (home / "mpv.conf").write_text("vo=null,gpu\nao=null\n", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"MPV_HOME": str(home)})
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        tend = mock.patch.object(player, "_tend_window", support.tend_window)  # off for the fake players
        tend.start()
        cls.addClassCleanup(tend.stop)
        cls.clip = base / "clip.mkv"
        cls.make_clip(cls.clip)
        cls.show = base / "library" / "Test Show 日本語"
        cls.show.mkdir(parents=True)
        for n in (1, 2, 3):
            shutil.copyfile(cls.clip, cls.show / f"Test Show - {n:02d}.mkv")
        saved = dict(CONFIG)
        cls.addClassCleanup(apply_config, saved)
        apply_config(dict(CONFIG, library_root=base / "library", data_dir=base / "data"))
        for d in (config.DATA, config.CACHE, config.POSTERS, config.EPIMGS):
            d.mkdir(parents=True, exist_ok=True)
        database.init_db()
        library.merge_db(library.scan_library())
        cls.script = base / "ani-cli"
        cls.script.write_bytes(STAND_IN)
        cls.script.chmod(0o755)

    @classmethod
    def make_clip(cls, path):
        """30 s, two audio tracks, two subtitle tracks: nothing to keep in the repo."""
        subs = path.with_suffix(".srt")
        subs.write_text("1\n00:00:00,000 --> 00:00:30,000\nHi\n", encoding="utf-8")
        tracks = [("a:0", "jpn", "Japanese"), ("a:1", "eng", "English"), ("s:0", "eng", "Full"), ("s:1", "eng", "Signs")]
        meta = [x for s, lang, title in tracks for x in (f"-metadata:s:{s}", f"language={lang}", f"-metadata:s:{s}", f"title={title}")]
        subprocess.run([cls.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=30",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=30", "-f", "lavfi", "-i", "sine=frequency=880:duration=30",
                        "-i", str(subs), "-i", str(subs), *[x for n in range(5) for x in ("-map", str(n))],
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "srt", *meta, str(path)], check=True)

    def setUp(self):
        with database.db() as c:
            c.execute("DELETE FROM episodes")
            c.execute("DELETE FROM track_prefs")
        self.addCleanup(self.end_session)

    def end_session(self):
        session = self.session()
        if session:
            player.control("stop")
            if not wait_for(lambda: not self.session(), 12):
                anicli.stop_process_group(session["proc"], system.SIGKILL)

    def session(self):
        with player._active_lock:
            return next(iter(player._active.values()), None)

    def episodes(self):
        show = next(s for s in library.scan_library() if s["title"].startswith("Test Show"))
        return sorted((e for sea in show["seasons"] for e in sea["episodes"]), key=lambda e: e["number"])

    def playing(self, ep_id=None):
        """The session once mpv reports a position, on `ep_id` if given."""
        def ready():
            a = self.session()
            return a if a and a.get("position") is not None and (ep_id is None or a["ep_id"] == ep_id) else None
        a = wait_for(ready, 30)
        self.assertIsNotNone(a, "mpv never reported a position")
        return a

    def press(self, action, value=None):
        self.assertNotIn("error", player.control(action, value))

    def see(self, name, value, near=0.0):
        """mpv itself says so soon. Read here, not from the button's reply:
        an mpv event can arrive ahead of a reply's value (TODO 149)."""
        sock = self.session()["sock"]

        def now():
            got = (player.mpv_ipc(sock, ["get_property", name]) or {}).get("data")
            return got is not None and abs(got - value) <= near

        self.assertTrue(wait_for(now, 8), f"{name} never became {value}")

    def picks(self):
        tracks = self.session()["tracks"]
        return {kind: [t["title"] for t in tracks[kind] if t["selected"]] for kind in tracks}

    def test_a_session_outlives_its_first_seconds(self):
        """A busy pipe counted as "mpv is gone" and the hub killed it 10 s
        later: most episodes stopped there on Windows (TODO 144)."""
        self.assertEqual(player.start_play(self.episodes()[0]["id"]), {"ok": True})
        self.playing()
        time.sleep(12)
        a = self.session()
        self.assertIsNotNone(a, "the session ended")
        self.assertIsNone(a["proc"].poll())
        self.assertGreater(a["position"], 7)

    def test_the_start_is_told(self):
        """The Play button's steps come from files mpv's script leaves (Decision 152)."""
        ep = self.episodes()[0]["id"]
        self.assertEqual(player.start_play(ep), {"ok": True})
        sock = self.session()["starts"]
        self.assertEqual(player.start_step(ep), "wait")
        self.assertTrue(wait_for(lambda: system.ipc_opened(sock).exists(), 30), "never said it was open")
        self.playing()["seen"] -= 10  # no window here: playing for a while counts too
        self.assertEqual(player.start_step(ep), "shown")
        self.assertFalse(player.is_loading(self.session()))
        self.end_session()
        self.assertFalse(system.ipc_opened(sock).exists())
        self.assertEqual(player.start_step(ep), "")

    def test_the_window_says_show_and_episode(self):
        """On Windows by itself; elsewhere the title is mpv's own, so asked for here."""
        ep = self.episodes()[1]["id"]
        self.assertEqual(player.start_play(ep), {"ok": True})
        sock = self.playing()["sock"]

        def reads(name):
            return (player.mpv_ipc(sock, ["get_property", name]) or {}).get("data")
        if not system.WINDOWS:
            self.assertTrue(reads("title").endswith(" - mpv"))
            player._name_window(sock, player._window_title(ep))
        media = reads("media-title")
        self.assertTrue(wait_for(lambda: reads("title") == "$>Test Show 日本語 · S1 E2"), reads("title"))
        odd = 'A "quoted" ${media-title} $$ } title'
        player._name_window(sock, odd)
        self.assertEqual(player.mpv_ipc(sock, ["expand-text", reads("title")])["data"], odd)
        self.assertEqual(reads("media-title"), media)  # the controls and Windows' media box read this one
        player.mpv_ipc(sock, ["set_property", "title", "mine"])
        player._name_window(sock, odd)
        self.assertEqual(reads("title"), "mine")

    def test_many_clients_at_once(self):
        """The watcher, the skip ranges and phone buttons share mpv's pipe."""
        player.start_play(self.episodes()[0]["id"])
        sock = self.playing()["sock"]
        errors = []

        def ask():
            for _ in range(40):
                try:
                    player.mpv_ipc(sock, ["get_property", "volume"])
                except OSError as e:
                    errors.append(repr(e))

        threads = [threading.Thread(target=ask) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def test_the_remote_buttons(self):
        player.start_play(self.episodes()[0]["id"])
        self.playing()
        self.press("toggle")
        self.see("pause", True)
        self.press("toggle")
        self.see("pause", False)
        self.press("seek_to", 20)
        self.see("time-pos", 20, near=3)
        self.press("volume", 55)
        self.see("volume", 55)
        self.press("speed", 1.5)
        self.addCleanup(player.control, "speed", 1.0)
        self.see("speed", 1.5)
        self.press("sub_delay", 0.5)
        self.see("sub-delay", 0.5)

    def test_next_marks_watched_and_keeps_the_tracks(self):
        eps = self.episodes()
        player.start_play(eps[0]["id"])
        self.playing()
        tracks = wait_for(lambda: self.session().get("tracks"))
        self.assertEqual(self.picks(), {"audio": ["Japanese"], "sub": ["Full"]})
        self.press("audio", next(t["id"] for t in tracks["audio"] if t["title"] == "English"))
        self.press("sub", next(t["id"] for t in tracks["sub"] if t["title"] == "Signs"))

        def remembered():
            with database.db() as c:
                saved = str(c.execute("SELECT audio, sub FROM track_prefs").fetchall())
            return "English" in saved and "Signs" in saved

        self.assertTrue(wait_for(remembered, 10))
        self.press("next")
        self.playing(eps[1]["id"])
        self.assertTrue(wait_for(lambda: self.session() and self.picks() == {"audio": ["English"], "sub": ["Signs"]}, 15))
        with database.db() as c:
            self.assertEqual(c.execute("SELECT watched FROM episodes WHERE id=?", (eps[0]["id"],)).fetchone(), (1,))

    def test_screenshots_go_to_pictures(self):
        pictures = Path(tempfile.mkdtemp(dir=support.TMP)) / "My Pictures"
        with mock.patch.object(system, "pictures_dir", return_value=pictures):
            player.start_play(self.episodes()[0]["id"])
            sock = self.playing()["sock"]
        folder = pictures / "AnimeHub"
        self.assertEqual(player.mpv_ipc(sock, ["get_property", "screenshot-directory"])["data"], folder.as_posix())
        self.assertFalse(folder.exists())  # no empty folder for people who never take one
        player.mpv_ipc(sock, ["screenshot", "video"])
        self.assertTrue(wait_for(lambda: any(folder.glob("mpv-shot*")), 8), "no screenshot in the folder")

    def test_a_folder_from_mpv_conf_stays(self):
        player.start_play(self.episodes()[0]["id"])
        sock = self.playing()["sock"]
        own = str(Path(support.TMP) / "own")
        player.mpv_ipc(sock, ["set_property", "screenshot-directory", own])
        with mock.patch.object(system, "pictures_dir", return_value=Path("elsewhere")):
            player.screenshots_folder(sock)
        self.assertEqual(player.mpv_ipc(sock, ["get_property", "screenshot-directory"])["data"], own)

    def test_sharper_video_from_settings_and_from_the_player(self):
        """Decision 147: the shaders' paths open on this system, a pick in
        Settings is live, and one made in the player's menu is saved."""
        self.addCleanup(settings.set_setting, "mpv_sharp", "off")
        settings.set_setting("mpv_sharp", "light")
        player.start_play(self.episodes()[0]["id"])
        sock = self.playing()["sock"]

        def shaders():
            return (player.mpv_ipc(sock, ["get_property", "glsl-shaders"]) or {}).get("data") or []
        # A test machine draws without a graphics card: the level steps down soon.
        self.assertIn(len(shaders()), (0, 6))
        self.assertTrue(all(Path(p).is_file() for p in shaders()), shaders())
        settings.set_setting("mpv_sharp", "off")
        player.sync_sharp()
        self.assertTrue(wait_for(lambda: not shaders(), 5), shaders())
        player.mpv_ipc(sock, ["set_property", "user-data/anime-hub/sharp", "strong 1"])
        self.assertTrue(wait_for(lambda: settings.mpv_choice("mpv_sharp") == "strong", 8))

    @unittest.skipIf(os.name == "nt", "ends mpv with a signal")
    def test_a_crash_with_sharper_video_on_reopens_without_it(self):
        self.addCleanup(settings.set_setting, "mpv_sharp", "off")
        self.addCleanup(setattr, player, "_sharp_rest", 0.0)
        settings.set_setting("mpv_sharp", "light")
        ep = self.episodes()[0]["id"]
        player.start_play(ep)
        first = self.playing()
        player.mpv_ipc(first["sock"], ["seek", 12, "absolute"])
        self.assertTrue(wait_for(lambda: player.resume_seconds(ep) >= 12, 15), "a known spot")
        os.kill(first["proc"].pid, signal.SIGSEGV)
        self.assertTrue(wait_for(lambda: any(a["proc"] is not first["proc"] and a.get("sock") for a in player._active.values()), 15))
        sock = self.playing()["sock"]
        self.assertEqual(player.mpv_ipc(sock, ["get_property", "glsl-shaders"])["data"], [])
        self.assertGreaterEqual(player.mpv_ipc(sock, ["get_property", "time-pos"])["data"], 11)

    def test_marks_land_on_the_seek_bar(self):
        player.start_play(self.episodes()[0]["id"])
        sock = self.playing()["sock"]
        segments = [{"kind": "op", "start": 5.0, "end": 10.0}, {"kind": "ed", "start": 20.0, "end": 25.0, "finish": True}]
        player.mpv_ipc(sock, ["script-message", "anime-hub-segments", json.dumps({"segments": segments, "marks": True})])

        def titles():
            data = (player.mpv_ipc(sock, ["get_property", "chapter-list"]) or {}).get("data") or []
            return [c.get("title") for c in data]
        self.assertTrue(wait_for(lambda: {"Opening", "Ending"} <= set(titles()), 5), titles())

    def test_lengths_with_mpv_and_ffprobe(self):
        self.assertAlmostEqual(lengths.measure(self.clip, ("mpv", self.mpv)), 30, delta=1)
        ffprobe = system.find_program("ffprobe")
        if ffprobe:
            self.assertAlmostEqual(lengths.measure(self.clip, ("ffprobe", ffprobe)), 30, delta=1)

    def online(self, media_id, display="Test Show"):
        """A linked release, played and downloaded through STAND_IN."""
        for patcher in (mock.patch.object(anicli, "anicli_path", return_value=str(self.script)),
                        mock.patch.dict(os.environ, {"HUB_TEST_FILE": system.shell_path(self.clip)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        streaming.stream_link_set(media_id, "Test Show", "Test Show", 1, None, display)

    def test_an_online_episode_through_the_shell(self):
        """bash, ani-cli and mpv, with the hub's flags surviving Git Bash, the
        pipe working through all of that, and Stop ending the whole tree."""
        self.online(900001)
        self.assertEqual(streaming.start_stream("stream:900001:2", from_start=True).get("error"), None)
        a = self.playing("stream:900001:2")
        self.press("seek_to", 15)
        self.see("time-pos", 15, near=3)
        proc = a["proc"]
        self.press("stop")
        self.assertTrue(wait_for(lambda: not self.session(), 12))
        self.assertIsNotNone(proc.poll())

    def ahead(self, media_id):
        """A prepared run whose mpv started ahead (TODO 214), and a way to ask it."""
        self.online(media_id)
        for patcher in (mock.patch.object(settings, "site_ok", return_value=True),
                        mock.patch.object(system, "memory_free", return_value=None),
                        mock.patch.dict(settings.AUTOMATION_DEFAULTS, {"prepare_online": True})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(prepare.discard)
        streaming.stream_refresh(media_id)  # its episode list: preparing only takes an episode it lists
        streaming.prepare_episode(f"stream:{media_id}:2")
        slot = wait_for(lambda: prepare.NEXT.slot, 10)
        self.assertTrue(slot, "nothing was prepared")

        def ask(name):
            try:
                return (player.mpv_ipc(slot["sock"], ["get_property", name]) or {}).get("data")
            except OSError:
                return None
        self.assertTrue(wait_for(lambda: ask("pause") is True, 20), "no paused mpv ahead")
        return slot, ask

    def test_an_online_episode_started_ahead(self):
        """mpv runs before the click, paused, without a picture and reading
        30 s ahead; the click shows it, plays it and gives mpv.conf's reading
        back. Through bash and a named pipe on Windows too."""
        slot, ask = self.ahead(900003)
        self.assertTrue(wait_for(lambda: ask("duration"), 20), "the episode never opened ahead")
        # No picture anywhere yet: the dummy output, or none made yet (Windows makes it later)
        self.assertIn(ask("current-vo"), (None, "null"))
        self.assertEqual((ask("cache-secs"), ask("demuxer-readahead-secs")), (30, 30))
        self.assertEqual([v["name"] for v in ask("vo")], ["null"])
        self.assertEqual(streaming.start_stream("stream:900003:2").get("error"), None)
        a = self.playing("stream:900003:2")
        self.assertIs(a["proc"], slot["proc"])  # the run from before the click, not a new one
        self.assertTrue(wait_for(lambda: ask("pause") is False, 8))
        # mpv.conf's own output (vo=null here) and reading back
        self.assertTrue(wait_for(lambda: [v["name"] for v in ask("vo") or []] == ["null", "gpu"] and ask("cache-secs") not in (None, 30), 8),
                        (ask("vo"), ask("cache-secs")))
        self.assertEqual(ask("demuxer-readahead-secs"), 1)  # mpv's default

    def test_an_mpv_started_ahead_ends_on_the_stop_file(self):
        """A run being ended can slip past taskkill on Windows: its mpv then
        quits by itself, as the wait script does (AHEAD_LUA)."""
        slot, _ = self.ahead(900004)
        (slot["dir"] / "go.stop").touch()
        self.assertTrue(wait_for(lambda: slot["proc"].poll() is not None, 10), "mpv kept running")

    def closed_midway(self, media_id, how):
        """An online episode of two minutes, closed at 0:40: its process, once it is kept."""
        clip = Path(support.TMP) / "long.mkv"
        if not clip.exists():
            subprocess.run([self.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=120",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=120", "-c:v", "libx264", "-preset", "ultrafast",
                            "-c:a", "aac", str(clip)], check=True)
        self.online(media_id)
        for patcher in (mock.patch.object(settings, "site_ok", return_value=True),
                        mock.patch.object(system, "memory_free", return_value=None),
                        mock.patch.dict(os.environ, {"HUB_TEST_FILE": system.shell_path(clip)}),
                        mock.patch.dict(settings.AUTOMATION_DEFAULTS, {"prepare_online": True})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(prepare.discard)
        ep = f"stream:{media_id}:2"
        self.assertEqual(streaming.start_stream(ep, from_start=True).get("error"), None)
        a = self.playing(ep)
        self.press("seek_to", 40)
        self.see("time-pos", 40, near=3)
        how(a["sock"])
        self.assertTrue(wait_for(lambda: not self.session(), 8), "the session didn't end")
        return ep, a

    def test_an_episode_closed_midway_comes_back_at_once(self):
        """Closing hides mpv with all it loaded; the click shows the same one
        where it was (Decision 141), and it can be closed that way again."""
        ask = lambda name: (player.mpv_ipc(a["sock"], ["get_property", name]) or {}).get("data")
        ep, a = self.closed_midway(900005, lambda sock: player.control("stop"))
        slot = wait_for(lambda: prepare.KEPT.slot, 5)
        self.assertTrue(slot, "it wasn't kept")
        self.assertIsNone(a["proc"].poll())
        self.assertEqual((ask("pause"), [v["name"] for v in ask("vo")]), (True, ["null"]))
        with database.db() as c:
            at = c.execute("SELECT position FROM episodes WHERE id=?", (ep,)).fetchone()[0]
        self.assertAlmostEqual(at, ask("time-pos"), delta=0.2)
        for key in ("q", "CLOSE_WIN"):
            self.assertEqual(streaming.start_stream(ep).get("error"), None)
            b = self.playing(ep)
            self.assertIs(b["proc"], a["proc"])
            self.assertIsNone(prepare.KEPT.slot)
            self.assertFalse(ask("pause"))
            self.assertEqual([v["name"] for v in ask("vo")], ["null", "gpu"])  # mpv.conf's own again
            self.assertAlmostEqual(ask("time-pos"), at, delta=4)
            time.sleep(1.5)
            self.assertIsNotNone(self.session(), "it was taken for closed again")
            player.mpv_ipc(a["sock"], ["keypress", key])
            self.assertTrue(wait_for(lambda: prepare.KEPT.slot, 8), f"{key} didn't keep it")
            self.assertIsNone(self.session())
            at = ask("time-pos")
        prepare._expire(prepare.KEPT, prepare.KEPT.slot)
        self.assertIsNotNone(a["proc"].poll())

    def test_a_click_right_after_closing_takes_it_too(self):
        """Faster than the hub notices the closing."""
        ep, a = self.closed_midway(900006, lambda sock: player.control("stop"))
        self.assertTrue(wait_for(lambda: prepare.KEPT.slot, 8))
        for _ in range(3):
            self.assertEqual(streaming.start_stream(ep).get("error"), None)
            self.assertIs(self.playing(ep)["proc"], a["proc"])
            player.mpv_ipc(a["sock"], ["keypress", "q"])
            time.sleep(0.15)
        self.assertEqual(streaming.start_stream(ep).get("error"), None)
        self.assertIs(self.playing(ep)["proc"], a["proc"])

    def test_a_quit_key_switched_off_stays_off(self):
        settings.set_setting("mpv_keys", json.dumps({"quit": ""}))
        self.addCleanup(settings.set_setting, "mpv_keys", "{}")
        _, a = self.closed_midway(900008, lambda sock: (
            time.sleep(1), player.mpv_ipc(sock, ["keypress", "q"]), time.sleep(1),
            self.assertFalse(system.ipc_kept(sock).exists()), player.mpv_ipc(sock, ["keypress", "CLOSE_WIN"])))
        self.assertTrue(wait_for(lambda: prepare.KEPT.slot, 8))

    def test_a_kept_player_ends_without_the_hub(self):
        """Nobody answers (the hub is gone): it quits by itself."""
        with mock.patch.object(prepare, "_ipc", return_value=(None, None)), mock.patch.object(prepare, "end"):
            _, a = self.closed_midway(900007, lambda sock: player.control("stop"))
            self.assertTrue(wait_for(lambda: a["proc"].poll() is not None, 12), "it stayed for good")

    def test_a_download_for_a_title_windows_refuses(self):
        self.online(900002, "Kaguya-sama: Love is War?")
        queued = downloader.download_enqueue(900002, ["2"])
        self.assertEqual(queued.get("queued"), 1, queued)
        job = wait_for(lambda: next((j for j in downloader.downloads_payload()
                                     if j["media_id"] == 900002 and j["status"] not in ("queued", "running")), None), 30)
        self.assertEqual(job and job["status"], "done", job)
        self.assertTrue((Path(queued["dest"]) / "Test Show Episode 2.mp4").is_file())


if __name__ == "__main__":
    unittest.main()
