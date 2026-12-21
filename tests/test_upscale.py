"""Banner upscaling (opt-in): the blank-picture guard, finding Upscayl on
each platform, the one-at-a-time worker, and the Settings switch."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tests import support  # noqa: F401
from animehub import server, settings, upscale
from animehub.config import config


def jpeg(w, h, scan):
    """A stand-in JPEG: just the markers the guard reads (SOF size, scan data)."""
    sof = b"\xff\xc0\x00\x11\x08" + h.to_bytes(2, "big") + w.to_bytes(2, "big") + b"\x03" + b"\x00" * 9
    return b"\xff\xd8" + sof + b"\xff\xda\x00\x0c" + b"\x00" * 10 + scan + b"\xff\xd9"


def real(w, h):
    return jpeg(w, h, os.urandom(40000))


def blank(w, h):
    return jpeg(w, h, b"\xa2\x8a\x00" * 20000)


# A fake upscayl-bin: writes the picture named by $FAKE_OUT to the -o path.
FAKE = """import os, sys
out = sys.argv[sys.argv.index("-o") + 1]
open(out, "wb").write(open(os.environ["FAKE_OUT"], "rb").read())
"""


# A slower fake: waits for the test's go-ahead, and its result ends with the
# picture it was given, so a test can tell which picture it upscaled.
FAKE_WAIT = """import os, sys, time
src, out = sys.argv[sys.argv.index("-i") + 1], sys.argv[sys.argv.index("-o") + 1]
d, picture = os.path.dirname(out), open(src, "rb").read()  # read first, like Upscayl
open(os.path.join(d, "started"), "w").close()
while not os.path.exists(os.path.join(d, "go")):
    time.sleep(0.02)
open(out, "wb").write(open(os.environ["FAKE_OUT"], "rb").read() + picture)
"""


def png(w, h):
    """A stand-in PNG: the signature and the IHDR chunk the size check reads."""
    return (b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + w.to_bytes(4, "big") + h.to_bytes(4, "big")
            + b"\x08\x06\x00\x00\x00" + os.urandom(40000))


# A fake Upscayl AppImage: `--appimage-extract PATTERN` writes what matches
# into ./squashfs-root, and each run leaves a line in `asked` beside it.
FAKE_APPIMAGE = r"""#!/bin/sh
PATH=/usr/bin:/bin
[ "$1" = --appimage-extract ] || exit 1
echo "$2" >> "$(dirname "$0")/asked"
r=squashfs-root/resources
mkdir -p $r/bin $r/models
case "$2" in
  resources/bin/upscayl-bin) echo bin > $r/bin/upscayl-bin ;;
  resources/models/*) n=${2#resources/models/}; n=${n%.*}; echo m > $r/models/$n.bin; echo p > $r/models/$n.param ;;
esac
"""


class Guard(unittest.TestCase):
    def test_blank_pictures_are_caught(self):
        """The 2026-10-26 failure: right size, all black, exit code 0."""
        self.assertTrue(upscale.jpeg_looks_blank(blank(7600, 1600)))
        self.assertFalse(upscale.jpeg_looks_blank(real(7600, 1600)))
        self.assertFalse(upscale.upscale_looks_sane(real(1900, 400), blank(7600, 1600)))
        self.assertTrue(upscale.upscale_looks_sane(real(1900, 400), real(7600, 1600)))
        self.assertFalse(upscale.upscale_looks_sane(real(1900, 400), real(27440, 5776)))

    def test_fatal_error_classifies_vulkan_dll_and_model_failures(self):
        """Windows VM / missing Vulkan driver, missing DLL, and missing models
        all surface a clear reason instead of failing silently."""
        vk = upscale.fatal_error(-1, b"vkCreateInstance failed -9\nError: Invalid GPU Device\n")
        self.assertIsNotNone(vk)
        self.assertIn("Vulkan", vk)
        dll_unsigned = upscale.fatal_error(0xC0000135, b"")
        dll_signed = upscale.fatal_error(-1073741515, b"")
        self.assertIsNotNone(dll_unsigned)
        self.assertEqual(dll_unsigned, dll_signed)
        self.assertIn("DLL", dll_unsigned)
        model = upscale.fatal_error(1, b"fopen models/high-fidelity-4x.param failed\n")
        self.assertIsNotNone(model)
        self.assertIn("model", model.lower())
        self.assertIsNone(upscale.fatal_error(1, b"decode image failed\n"))

    def test_vulkan_errors_are_detected(self):
        """upscayl-bin prints Vulkan tile/memory failures while still exiting 0."""
        self.assertEqual(upscale.vulkan_error(b"0%\nvkQueueSubmit failed -4\n100%\n"), "vkQueueSubmit failed -4")
        self.assertEqual(upscale.vulkan_error(b"", b"vkAllocateMemory failed -2\n"), "vkAllocateMemory failed -2")
        self.assertEqual(upscale.vulkan_error(b"FATAL ERROR! out of hardware queue 0\n"), "FATAL ERROR! out of hardware queue 0")
        self.assertIsNone(upscale.vulkan_error(b"0%\n50%\n100.00%\nUpscayled Successfully!\n"))
        self.assertIsNone(upscale.vulkan_error(b"vkGetPhysicalDeviceCooperativeMatrixPropertiesNV failed -1\n"))

    def test_grids_match_catches_partial_black_and_allows_dark_borders(self):
        """Half-black or single-tile black outputs fail; banners whose original
        art already has black margins still pass."""
        n = upscale.GRID_W * upscale.GRID_H
        src = bytes([160] * n)
        # Healthy upscale with small brightness drift passes.
        self.assertTrue(upscale.grids_match(src, bytes([156] * n)))
        # Legitimately black-bordered banner (80% black in both src and out) passes.
        bordered = bytes([0] * 320 + [180] * 80)
        self.assertTrue(upscale.grids_match(bordered, bytes([0] * 320 + [176] * 80)))
        # Half-black output (failed second tile row, like Bocchi) is caught.
        half_black = bytes([160] * (n // 2) + [0] * (n // 2))
        self.assertFalse(upscale.grids_match(src, half_black))
        # Single failed 200x200 tile (~5% of cells zeroed) is caught.
        one_tile_black = bytes([160] * (n - 20) + [0] * 20)
        self.assertFalse(upscale.grids_match(src, one_tile_black))
        # Non-black corrupted/blown-out tile (5% shifted sharply) is caught.
        blown_out = bytes([160] * (n - 20) + [255] * 20)
        self.assertFalse(upscale.grids_match(src, blown_out))

    def test_unreadable_output_is_rejected_when_source_decoded(self):
        src_grid = bytes([150] * (upscale.GRID_W * upscale.GRID_H))
        with patch.object(upscale, "_luma_grid", side_effect=[src_grid, None]):
            self.assertFalse(upscale.picture_matches(Path("src.jpg"), Path("out.jpg")))
        with patch.object(upscale, "_luma_grid", return_value=None):
            self.assertTrue(upscale.picture_matches(Path("src.jpg"), Path("out.jpg")))


class Tool(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=support.TMP))
        self.addCleanup(upscale._found.update, at=0.0, value=None)

    def test_finds_a_normal_install_first(self):
        res = self.tmp / "resources"
        (res / "bin").mkdir(parents=True)
        (res / "models").mkdir()
        exe = "upscayl-bin.exe" if sys.platform == "win32" else "upscayl-bin"
        (res / "bin" / exe).write_text("")
        with patch.object(upscale, "_install_dirs", return_value=[self.tmp / "nope", res]), \
             patch.object(upscale, "_find_flatpak", side_effect=AssertionError("asked the Flatpak")):
            tool = upscale.find_upscayl(fresh=True)
        self.assertEqual(tool["cmd"], [str(res / "bin" / exe)])
        self.assertEqual(tool["models"], str(res / "models"))

    def test_windows_looks_in_the_installers_folders(self):
        with patch.object(upscale.system, "WINDOWS", True), \
             patch.dict(os.environ, {"LOCALAPPDATA": "C:/Users/e/AppData/Local", "PROGRAMFILES": "C:/Program Files"}):
            dirs = upscale._install_dirs()
        self.assertEqual(dirs[0], Path("C:/Users/e/AppData/Local/Programs/Upscayl/resources"))
        self.assertIn(Path("C:/Program Files/Upscayl/resources"), dirs)
        with patch.object(upscale.system, "WINDOWS", True):
            self.assertIsNone(upscale._find_flatpak())

    def test_windows_finds_an_install_in_a_folder_of_ones_own(self):
        """The installer lets you pick the folder; its uninstall entry says which."""
        entry = upscale._entry_folder
        self.assertEqual(entry({"InstallLocation": "D:\\Tools\\Upscayl"}), Path("D:\\Tools\\Upscayl"))
        self.assertEqual(entry({"DisplayIcon": "D:\\Tools\\Upscayl\\Upscayl.exe,0"}), Path("D:\\Tools\\Upscayl"))
        self.assertEqual(entry({"UninstallString": '"D:\\Tools\\Upscayl\\Uninstall Upscayl.exe" /currentuser'}),
                         Path("D:\\Tools\\Upscayl"))
        self.assertIsNone(entry({}))
        with patch.object(upscale.system, "WINDOWS", True), \
             patch.object(upscale, "_registry_dirs", return_value=[Path("D:/Tools/Upscayl/resources")]), \
             patch.dict(os.environ, {"LOCALAPPDATA": "C:/Users/e/AppData/Local"}):
            self.assertEqual(upscale._install_dirs()[-1], Path("D:/Tools/Upscayl/resources"))

    def test_a_missing_upscayl_is_looked_for_again_soon(self):
        """Installed while the tour's tools page is open: found within seconds, not a minute."""
        found = {"cmd": ["upscayl-bin"], "models": "m", "where": "w"}
        with patch.object(upscale, "_find_native", return_value=None) as native, \
             patch.object(upscale, "_find_appimage", return_value=None), \
             patch.object(upscale, "_find_flatpak", return_value=None):
            self.assertIsNone(upscale.find_upscayl(fresh=True))
            native.return_value = found
            self.assertIsNone(upscale.find_upscayl())  # asked a moment ago
            upscale._found["at"] -= 6
            self.assertIs(upscale.find_upscayl(), found)
            native.return_value = None
            upscale._found["at"] -= 30
            self.assertIs(upscale.find_upscayl(), found)  # a found one is kept for a minute

    @unittest.skipIf(sys.platform == "win32", "AppImages are Linux only")
    def test_unpacks_an_appimage_once(self):
        """Elias, 2026-11-18: Upscayl installed as an AppImage wasn't found."""
        home = self.tmp / "home"
        (home / "Applications").mkdir(parents=True)
        appimage = home / "Applications" / "upscayl-2.15.0-linux.AppImage"
        appimage.write_text(FAKE_APPIMAGE)
        appimage.chmod(0o755)
        asked = home / "Applications" / "asked"
        find = lambda: upscale.find_upscayl(fresh=True)  # noqa: E731
        with patch.object(upscale, "_appimage_candidates", support.find_upscayl_appimages), \
             patch.object(upscale.Path, "home", return_value=home), \
             patch.dict(os.environ, {"PATH": "", "XDG_DATA_HOME": str(home / "share")}), \
             patch.object(upscale, "_find_native", return_value=None), \
             patch.object(upscale, "_find_flatpak", side_effect=AssertionError("asked the Flatpak")):
            tool = find()
            self.assertEqual(tool["where"], str(appimage))
            self.assertTrue(Path(tool["cmd"][0]).is_file())
            self.assertTrue(Path(tool["cmd"][0]).is_relative_to(config.CACHE))
            for model, _ in upscale.STYLES.values():
                self.assertTrue((Path(tool["models"]) / f"{model}.bin").is_file())
            runs = len(asked.read_text().splitlines())
            self.assertEqual(find(), tool)
            self.assertEqual(len(asked.read_text().splitlines()), runs)  # not unpacked again
            os.utime(appimage, (1, 1))  # a new version in its place
            find()
            self.assertEqual(len(asked.read_text().splitlines()), 2 * runs)

    @unittest.skipIf(sys.platform == "win32", "AppImages are Linux only")
    def test_finds_an_appimage_through_its_desktop_entry(self):
        home = self.tmp / "home"
        (home / "share" / "applications").mkdir(parents=True)
        (home / "elsewhere").mkdir()
        appimage = home / "elsewhere" / "Upscayl.AppImage"
        appimage.write_text(FAKE_APPIMAGE)
        appimage.chmod(0o755)
        (home / "share" / "applications" / "upscayl.desktop").write_text(
            f'[Desktop Entry]\nName=Upscayl\nExec="{appimage}" --no-sandbox %U\n')
        with patch.object(upscale, "_appimage_candidates", support.find_upscayl_appimages), \
             patch.object(upscale.Path, "home", return_value=home), \
             patch.dict(os.environ, {"PATH": "", "XDG_DATA_HOME": str(home / "share")}):
            self.assertEqual(upscale._find_appimage()["where"], str(appimage))
            appimage.write_text("#!/bin/sh\nexit 1\n")  # an AppImage that won't unpack
            shutil.rmtree(config.CACHE / "upscayl")
            self.assertIsNone(upscale._find_appimage())

    def test_falls_back_to_the_flatpak(self):
        flat = {"cmd": ["flatpak", "run"], "models": "/app/m", "where": "Flatpak"}
        with patch.object(upscale, "_find_native", return_value=None), \
             patch.object(upscale, "_find_flatpak", return_value=flat):
            self.assertEqual(upscale.find_upscayl(fresh=True), flat)
            self.assertIs(upscale.find_upscayl(), flat)  # cached


class Worker(unittest.TestCase):
    def setUp(self):
        support.use_library(support.case("aot"))  # settings live in the database
        self.tmp = Path(tempfile.mkdtemp(dir=support.TMP))
        script = self.tmp / "fake.py"
        script.write_text(FAKE)
        self.tool = {"cmd": [sys.executable, str(script)], "models": str(self.tmp), "where": "fake"}
        self.posters = self.tmp / "posters"
        self.posters.mkdir()
        for name, value in (("POSTERS", self.posters), ("DATA", self.tmp), ("UPSCALE_BANNERS", True)):
            self.addCleanup(setattr, config, name, getattr(config, name))
            setattr(config, name, value)
        self.addCleanup(upscale.status.update, state="idle", done=0, left=0, error=None)
        self.addCleanup(upscale._skipped.clear)
        self.addCleanup(setattr, upscale, "_viewed", None)
        self.addCleanup(upscale.art.update, stamp=0, changed={})  # /api/now would report it to later tests
        self.found = patch.object(upscale, "find_upscayl", return_value=self.tool)
        self.found.start()
        self.addCleanup(self.found.stop)

    def out(self, data):
        p = self.tmp / "result.jpg"
        p.write_bytes(data)
        patcher = patch.dict(os.environ, {"FAKE_OUT": str(p)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def wait(self):
        for _ in range(200):
            t = upscale._worker["thread"]
            if not (t and t.is_alive()):
                return
            time.sleep(0.05)
        self.fail("worker never finished")

    def test_upscales_only_banners_not_done_yet(self):
        self.out(real(7600, 1600))
        (self.posters / "a.banner.jpg").write_bytes(real(1900, 400))
        (self.posters / "b.banner.jpg").write_bytes(old := real(7600, 1600))
        (self.posters / "a.jpg").write_bytes(real(460, 650))  # a poster: never touched
        upscale.queue_all()
        self.wait()
        self.assertEqual(upscale.jpeg_dimensions((self.posters / "a.banner.jpg").read_bytes()), (7600, 1600))
        self.assertEqual((self.posters / "b.banner.jpg").read_bytes(), old)
        self.assertEqual(upscale.status["done"], 1)
        self.assertEqual(upscale.payload()["state"], "idle")
        self.assertEqual(list(self.posters.glob("*.upscayl.jpg")), [])

    def test_a_blank_result_keeps_the_banner_and_stops(self):
        self.out(blank(7600, 1600))
        originals = {}
        for n in "abc":
            originals[n] = real(1900, 400)
            (self.posters / f"{n}.banner.jpg").write_bytes(originals[n])
        with patch.object(upscale, "upscale_banner", wraps=upscale.upscale_banner) as run:
            upscale.queue_all()
            self.wait()
        self.assertEqual(run.call_count, 1)
        for n in "abc":
            self.assertEqual((self.posters / f"{n}.banner.jpg").read_bytes(), originals[n])
        self.assertEqual(upscale.payload()["state"], "broken")
        upscale.queue_banner(self.posters / "a.banner.jpg")  # stays stopped
        self.assertEqual(upscale.status["left"], 0)

    def test_vulkan_error_on_stderr_rejects_output_and_keeps_original(self):
        """A transient mid-run Vulkan error with exit code 0 never overwrites
        the original, and later banners in the queue still run."""
        script = self.tmp / "fake_vk.py"
        script.write_text(
            'import os, sys\n'
            'src = sys.argv[sys.argv.index("-i") + 1]\n'
            'out = sys.argv[sys.argv.index("-o") + 1]\n'
            'open(out, "wb").write(open(os.environ["FAKE_OUT"], "rb").read())\n'
            'if os.path.basename(src) == "a.banner.jpg":\n'
            '    sys.stderr.write("vkQueueSubmit failed -4\\n")\n'
        )
        self.tool["cmd"] = [sys.executable, str(script)]
        self.out(big := real(7600, 1600))
        (self.posters / "a.banner.jpg").write_bytes(orig_a := real(1900, 400))
        (self.posters / "b.banner.jpg").write_bytes(real(1900, 400))
        upscale.queue_all()
        self.wait()
        self.assertEqual((self.posters / "a.banner.jpg").read_bytes(), orig_a)
        self.assertFalse(upscale.original_of(self.posters / "a.banner.jpg").exists())
        self.assertEqual((self.posters / "b.banner.jpg").read_bytes(), big)
        self.assertEqual(upscale.status["done"], 1)
        self.assertEqual(upscale.payload()["state"], "idle")

    def test_partial_black_output_keeps_original(self):
        """A half-black output that fools jpeg_looks_blank() is still rejected
        by picture_matches(), leaving the original banner intact."""
        self.out(real(7600, 1600))
        banner = self.posters / "a.banner.jpg"
        banner.write_bytes(src := real(1900, 400))
        n = upscale.GRID_W * upscale.GRID_H
        with patch.object(upscale, "_luma_grid", side_effect=[bytes([170] * n), bytes([170] * (n // 2) + [0] * (n // 2))]):
            self.assertIs(upscale.upscale_banner(banner, self.tool), False)
        self.assertEqual(banner.read_bytes(), src)
        self.assertFalse(upscale.original_of(banner).exists())
        self.assertEqual(list(self.posters.glob("*.upscayl.jpg")), [])

    def test_keeps_the_original_and_redoes_after_a_model_change(self):
        """The original stays beside the upscale: a new model starts again
        from it, and switching off puts it back."""
        self.out(real(7600, 1600))
        banner = self.posters / "a.banner.jpg"
        banner.write_bytes(src := real(1900, 400))
        self.assertIs(upscale.upscale_banner(banner, self.tool), True)
        self.assertEqual(upscale.original_of(banner).read_bytes(), src)
        self.assertFalse(upscale.needs_upscale(banner))
        with patch.object(upscale, "style", return_value="digital"):
            self.assertTrue(upscale.needs_upscale(banner))
            self.out(newer := real(7600, 1600))
            self.assertIs(upscale.upscale_banner(banner, self.tool), True)
            self.assertEqual(banner.read_bytes(), newer)
            self.assertEqual(upscale.original_of(banner).read_bytes(), src)
            upscale.restore_originals()
        self.assertEqual(banner.read_bytes(), src)
        self.assertFalse(upscale.original_of(banner).exists())

    def test_a_fresh_download_counts_as_an_original(self):
        """AniList's banner saved again over an upscale: upscaled anew; the
        original kept from before is stale and never restored over it."""
        self.out(real(7600, 1600))
        banner = self.posters / "a.banner.jpg"
        banner.write_bytes(real(1900, 400))
        upscale.upscale_banner(banner, self.tool)
        banner.write_bytes(fresh := real(1900, 401))
        self.assertTrue(upscale.needs_upscale(banner))
        upscale.restore_originals()
        self.assertEqual(banner.read_bytes(), fresh)
        self.assertFalse(upscale.original_of(banner).exists())

    def test_switching_off_gives_the_page_a_new_stamp(self):
        """The page swaps a picture only when its ?v= changed; the original's
        mtime can equal the upscale's to the second."""
        self.addCleanup(upscale.art["changed"].clear)
        self.out(real(7600, 1600))
        banner = self.posters / "a.banner.jpg"
        banner.write_bytes(real(1900, 400))
        upscale.upscale_banner(banner, self.tool)
        first = upscale.art["changed"][banner.name]
        upscaled_at = int(banner.stat().st_mtime)
        os.utime(upscale.original_of(banner), (upscaled_at, upscaled_at))  # saved in the same second
        upscale.restore_originals()
        self.assertGreater(upscale.art["changed"][banner.name], first)
        # The file's own date moves too: the library's ?v= link is the date,
        # and a cached upscale under the old link would stay on screen.
        self.assertNotEqual(int(banner.stat().st_mtime), upscaled_at)

    def test_an_old_upscale_without_its_original_is_left_alone(self):
        (self.posters / "a.banner.jpg").write_bytes(real(7600, 1600))
        self.assertFalse(upscale.needs_upscale(self.posters / "a.banner.jpg"))

    def test_the_open_page_hears_of_each_swap(self):
        """/api/now's `art`: a counter and the new ?v= per banner name."""
        self.addCleanup(upscale.art.update, stamp=0, changed={})
        upscale.art.update(stamp=0, changed={})
        self.assertIsNone(upscale.art_payload())
        self.out(real(7600, 1600))
        banner = self.posters / "a.banner.jpg"
        banner.write_bytes(real(1900, 400))
        upscale.upscale_banner(banner, self.tool)
        after = int(time.time())
        art = upscale.art_payload()
        self.assertEqual(art["stamp"], 1)
        # The stamp is max(mtime, now), so a second boundary between the
        # write and the swap may push it one past the file's mtime.
        self.assertEqual(list(art["changed"]), ["a.banner.jpg"])
        v = art["changed"]["a.banner.jpg"]
        self.assertGreaterEqual(v, int(banner.stat().st_mtime))
        self.assertLessEqual(v, after)

    def test_a_png_banner_is_upscaled_too(self):
        """AniList serves a few banners as PNG (stream-99634 was never
        upscaled: its size was unreadable)."""
        self.out(real(7600, 1600))
        banner = self.posters / "stream-1.banner.jpg"
        banner.write_bytes(src := png(1900, 400))
        self.assertTrue(upscale.needs_upscale(banner))
        upscale.queue_all()
        self.wait()
        self.assertEqual(upscale.jpeg_dimensions(banner.read_bytes()), (7600, 1600))
        self.assertEqual(upscale.original_of(banner).read_bytes(), src)

    def test_a_new_picture_saved_during_a_run_is_not_overwritten(self):
        """AniList's new banner lands while the old one is being upscaled:
        the run's end must not put the old picture back over it."""
        from animehub import metadata
        script = self.tmp / "fake_wait.py"
        script.write_text(FAKE_WAIT)
        self.tool["cmd"] = [sys.executable, str(script)]
        self.out(real(7600, 1600))
        banner = self.posters / "s1.banner.jpg"
        banner.write_bytes(real(1900, 400))
        new = real(1900, 400)
        upscale.queue_banner(banner)
        for _ in range(200):
            if (self.posters / "started").exists():
                break
            time.sleep(0.02)
        with patch.object(metadata, "_fetch_image", return_value=new):
            saver = threading.Thread(target=metadata.save_art, args=("https://x/new.jpg", banner))
            saver.start()
            time.sleep(0.3)  # save_art now waits for the run
            (self.posters / "go").touch()
            saver.join(10)
        self.wait()
        self.assertTrue(banner.read_bytes().endswith(new), "the old picture's upscale won")
        self.assertEqual(upscale.original_of(banner).read_bytes(), new)
        self.assertNotIn(banner, upscale._skipped)

    def test_a_banner_queued_as_the_worker_ends_gets_a_worker(self):
        # P8-features-4: the worker still looks alive just after it gave up.
        self.addCleanup(upscale._worker.update, thread=None)
        upscale._worker["thread"] = threading.current_thread()
        upscale._work()  # nothing queued: it ends
        banner = self.posters / "late.banner.jpg"
        self.addCleanup(upscale._queued.discard, banner)
        self.addCleanup(upscale._queue.clear)
        with patch.object(upscale.threading, "Thread") as thread:
            upscale.queue_banner(banner)
        thread.return_value.start.assert_called_once()

    def test_off_queues_nothing(self):
        config.UPSCALE_BANNERS = False
        (self.posters / "a.banner.jpg").write_bytes(real(1900, 400))
        upscale.queue_all()
        self.assertEqual(upscale.status["left"], 0)
        self.assertEqual(upscale.payload()["state"], "off")

    def test_vulkan_failure_stops_worker_and_reports_error(self):
        """No Vulkan GPU (e.g. Windows 11 VM): stops after the first banner,
        reports the reason in payload().error, and clears on turned_on()."""
        script = self.tmp / "fail_vk.py"
        script.write_text("import sys\nsys.stderr.write('vkCreateInstance failed -9\\nError: Invalid GPU Device\\n')\nsys.exit(1)\n")
        self.tool["cmd"] = [sys.executable, str(script)]
        originals = {}
        for n in "abc":
            originals[n] = real(1900, 400)
            (self.posters / f"{n}.banner.jpg").write_bytes(originals[n])
        with patch.object(upscale, "upscale_banner", wraps=upscale.upscale_banner) as run:
            upscale.queue_all()
            self.wait()
        self.assertEqual(run.call_count, 1)
        for n in "abc":
            self.assertEqual((self.posters / f"{n}.banner.jpg").read_bytes(), originals[n])
        got = upscale.payload()
        self.assertEqual(got["state"], "broken")
        self.assertEqual(got["left"], 0)
        self.assertIn("Vulkan", got["error"])
        # Switching back on clears the old error.
        with patch.object(upscale, "queue_all"):
            upscale.turned_on()
        self.assertEqual(upscale.payload()["state"], "idle")
        self.assertIsNone(upscale.payload()["error"])

    def test_repeated_unknown_failures_stop_worker(self):
        """Three consecutive unrecognized failures stop the worker instead of
        burning through the entire library silently."""
        script = self.tmp / "fail_generic.py"
        script.write_text("import sys\nsys.stderr.write('something went wrong\\n')\nsys.exit(1)\n")
        self.tool["cmd"] = [sys.executable, str(script)]
        for n in "abcd":
            (self.posters / f"{n}.banner.jpg").write_bytes(real(1900, 400))
        with patch.object(upscale, "upscale_banner", wraps=upscale.upscale_banner) as run:
            upscale.queue_all()
            self.wait()
        self.assertEqual(run.call_count, 3)
        got = upscale.payload()
        self.assertEqual(got["state"], "broken")
        self.assertIn("hub.log", got["error"])

    def test_upscayl_runs_with_passive_openmp_wait_policy(self):
        """upscayl-bin gets OMP_WAIT_POLICY=PASSIVE so OpenMP threads don't
        spin-wait at ~1000% CPU while the GPU runs."""
        recorded = self.tmp / "omp.txt"
        script = self.tmp / "rec_omp.py"
        script.write_text(
            "import os, sys\n"
            f"open({str(recorded)!r}, 'w').write(os.environ.get('OMP_WAIT_POLICY', ''))\n"
            "out = sys.argv[sys.argv.index('-o') + 1]\n"
            "open(out, 'wb').write(open(os.environ['FAKE_OUT'], 'rb').read())\n"
        )
        self.tool["cmd"] = [sys.executable, str(script)]
        self.out(real(7600, 1600))
        banner = self.posters / "a.banner.jpg"
        banner.write_bytes(real(1900, 400))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OMP_WAIT_POLICY", None)
            self.assertIs(upscale.upscale_banner(banner, self.tool), True)
        self.assertEqual(recorded.read_text(), "PASSIVE")
        # Explicit user override in the environment is respected.
        banner2 = self.posters / "b.banner.jpg"
        banner2.write_bytes(real(1900, 400))
        with patch.dict(os.environ, {"OMP_WAIT_POLICY": "ACTIVE"}):
            self.assertIs(upscale.upscale_banner(banner2, self.tool), True)
        self.assertEqual(recorded.read_text(), "ACTIVE")

    def test_turned_on_and_style_changed_report_working_immediately(self):
        """Settings only starts polling when the POST answer already says
        'working'; queueing must set state='working' before _work() runs."""
        (self.posters / "a.banner.jpg").write_bytes(real(1900, 400))
        with patch.object(upscale.threading.Thread, "start"):
            upscale.turned_on()
            p = upscale.payload()
            self.assertEqual(p["state"], "working")
            self.assertEqual(p["left"], 1)
            # Calling turned_on() again while already queued must not flip back to idle.
            upscale.turned_on()
            self.assertEqual(upscale.payload()["state"], "working")
        with upscale._lock:
            upscale._queue.clear()
            upscale._queued.clear()
            upscale._worker["thread"] = None
            upscale.status.update(state="idle", done=0, left=0)

    def test_quick_off_then_on_aborts_pending_restore(self):
        """Toggling off then right back on while a run holds _run_lock must
        not let the superseded restore_originals() wipe the upscaled banners."""
        self.out(big := real(7600, 1600))
        banner = self.posters / "a.banner.jpg"
        banner.write_bytes(real(1900, 400))
        self.assertIs(upscale.upscale_banner(banner, self.tool), True)
        with upscale._run_lock:
            config.UPSCALE_BANNERS = False
            upscale.turned_off()
            time.sleep(0.05)  # restore thread is now waiting on _run_lock
            config.UPSCALE_BANNERS = True
            upscale.turned_on()
        time.sleep(0.1)  # let the superseded restore thread acquire _run_lock and exit
        self.assertEqual(banner.read_bytes(), big)
        self.assertTrue(upscale.original_of(banner).exists())

    def test_prioritize_moves_banner_to_front_while_worker_runs(self):
        """Opening a show moves its banner ahead of the waiting queue without
        dropping or displacing the banner currently on the GPU."""
        order = []
        script = self.tmp / "fake_order.py"
        script.write_text(
            'import os, sys, time\n'
            'src, out = sys.argv[sys.argv.index("-i") + 1], sys.argv[sys.argv.index("-o") + 1]\n'
            'd = os.path.dirname(out)\n'
            'open(os.path.join(d, "order.txt"), "a").write(os.path.basename(src) + "\\n")\n'
            'if os.path.basename(src) == "a.banner.jpg":\n'
            '    open(os.path.join(d, "started"), "w").close()\n'
            '    while not os.path.exists(os.path.join(d, "go")):\n'
            '        time.sleep(0.02)\n'
            'open(out, "wb").write(open(os.environ["FAKE_OUT"], "rb").read())\n'
        )
        self.tool["cmd"] = [sys.executable, str(script)]
        self.out(real(7600, 1600))
        for n in "abcd":
            (self.posters / f"{n}.banner.jpg").write_bytes(real(1900, 400))
        upscale.queue_all()
        for _ in range(200):
            if (self.posters / "started").exists():
                break
            time.sleep(0.02)
        upscale.prioritize(self.posters / "d.banner.jpg")
        (self.posters / "go").touch()
        self.wait()
        order = (self.posters / "order.txt").read_text().splitlines()
        self.assertEqual(order, ["a.banner.jpg", "d.banner.jpg", "b.banner.jpg", "c.banner.jpg"])
        self.assertEqual(upscale.status["done"], 4)
        self.assertEqual(upscale.status["left"], 0)

    def test_opening_a_show_prioritizes_its_banner_but_hover_peek_does_not(self):
        """franchise_view() bumps the clicked show's banner to the front; a
        hover prefetch (peek=True) leaves the queue order alone."""
        from animehub import pages
        fake_page = {"entries": [{"id": 130003, "banner": "/img/z.banner.jpg?v=1"}], "banner": "/img/z.banner.jpg?v=1"}
        with patch.object(pages.franchise, "franchise_of", return_value=(130003, [{"id": 130003}])), \
             patch.object(pages, "franchise_page", return_value=fake_page), \
             patch.object(pages, "drop_premature_links"), \
             patch.object(pages.streaming, "stream_links_all", return_value=[]), \
             patch.object(pages.streaming, "_stream_rows", return_value=[]), \
             patch.object(pages.streaming, "stream_missed_ids", return_value=set()), \
             patch.object(pages.streaming, "stream_resolve_async"), \
             patch.object(pages.mapping, "entry_art_all", return_value={130003: {}}), \
             patch.object(pages.progress, "rewatches_all", return_value={}), \
             patch.object(pages.subtitles, "summary_for_entries", return_value={}), \
             patch.object(upscale, "prioritize") as prio:
            pages.franchise_view(130003, peek=True)
            prio.assert_not_called()
            pages.franchise_view(130003, peek=False)
            prio.assert_called_once_with(self.posters / "z.banner.jpg")

    def test_opening_a_show_whose_banner_is_only_on_anilist(self):
        """Most of a list has no folder and no linked release, so its banner
        was never saved and never upscaled: opening the show does both."""
        from animehub import metadata, pages
        self.out(big := real(7600, 1600))
        url = "https://s4.anilist.co/b/7.jpg"
        page = {"entries": [{"id": 7, "banner": url}, {"id": 8, "banner": None}], "banner": url}
        banner = self.posters / "stream-7.banner.jpg"
        for opened in (7, 8):  # 8 has no banner of its own and shows 7's
            with self.subTest(opened=opened), patch.object(metadata, "_fetch_image", return_value=real(1900, 400)) as get:
                upscale._viewed = None
                banner.unlink(missing_ok=True)
                upscale.original_of(banner).unlink(missing_ok=True)
                with metadata.database.db() as c:
                    c.execute("DELETE FROM art_sources")
                pages._sharpen_first(page, opened)
                for _ in range(200):
                    if banner.is_file() and banner.read_bytes() == big:
                        break
                    time.sleep(0.02)
                self.wait()
                get.assert_called_once_with(url)
                self.assertEqual(banner.read_bytes(), big)
        self.assertFalse(upscale._fetching)
        # Switched off, opening a show downloads nothing.
        config.UPSCALE_BANNERS = False
        with patch.object(metadata, "_fetch_image") as get:
            pages._sharpen_first({"entries": [{"id": 9, "banner": url}], "banner": url}, 9)
            time.sleep(0.05)
        get.assert_not_called()

    def test_a_new_banner_is_saved_while_another_is_on_the_gpu(self):
        """The worker takes the run lock again at once, so an opened show's
        first download would wait behind the whole queue."""
        from animehub import metadata
        saved = []
        with patch.object(metadata, "_fetch_image", return_value=real(1900, 400)), \
             patch.object(upscale, "queue_banner"), upscale._run_lock:
            t = threading.Thread(target=lambda: saved.append(metadata.save_art("https://x/n.jpg", self.posters / "n.banner.jpg")), daemon=True)
            t.start()
            t.join(5)
        self.assertEqual(saved, [True])

    def test_the_open_show_goes_first_when_everything_is_redone(self):
        """Switching the look with a show open: that show is redone first,
        without opening it again."""
        for n in "abc":
            (self.posters / f"{n}.banner.jpg").write_bytes(real(1900, 400))
        config.UPSCALE_BANNERS = False
        upscale.prioritize(self.posters / "c.banner.jpg")
        config.UPSCALE_BANNERS = True
        self.addCleanup(upscale._queued.clear)
        self.addCleanup(upscale._queue.clear)
        self.addCleanup(upscale._worker.update, thread=None)
        with patch.object(upscale.threading.Thread, "start"):
            upscale.style_changed()
            self.assertEqual([p.name[0] for p in upscale._queue], ["c", "a", "b"])

    def test_look_changed_while_a_banner_is_on_the_gpu(self):
        """That banner is redone too, not left in the old look."""
        self.out(real(7600, 1600))
        banner = self.posters / "a.banner.jpg"
        banner.write_bytes(real(1900, 400))
        run, looks = upscale.upscale_banner, []

        def switching(path, tool):
            got = run(path, tool)
            looks.append(upscale.model_id())
            if len(looks) == 1:
                settings.set_setting("upscale_style", "digital")
                upscale.style_changed()
            return got
        with patch.object(upscale, "upscale_banner", side_effect=switching):
            upscale.queue_all()
            self.wait()
        self.assertEqual(len(looks), 2)
        self.assertTrue(upscale.is_current(banner))


class Served(unittest.TestCase):
    def test_an_upscaled_banner_reaches_the_browser(self):
        """Banners revalidate (same name, new picture); a link whose ?v= is
        the file's date stays cached (Decision 86)."""
        posters = Path(tempfile.mkdtemp(dir=support.TMP))
        self.addCleanup(setattr, config, "POSTERS", config.POSTERS)
        config.POSTERS = posters
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        def get(name, tag=None):
            headers = {"Host": "127.0.0.1:8787", **({"If-None-Match": tag} if tag else {})}
            req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/img/{name}", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=5) as res:
                    return res.status, res.headers, res.read()
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, e.headers, b""

        (posters / "a.banner.jpg").write_bytes(small := real(1900, 400))
        code, headers, body = get("a.banner.jpg")
        self.assertEqual((code, body, headers["Cache-Control"]), (200, small, "no-cache"))
        tag = headers["ETag"]
        self.assertEqual(get("a.banner.jpg", tag)[0], 304)
        (posters / "a.banner.jpg").write_bytes(big := real(7600, 1600))
        code, headers, body = get("a.banner.jpg", tag)
        self.assertEqual((code, body), (200, big))
        (posters / "a.jpg").write_bytes(real(460, 650))
        self.assertEqual(get("a.jpg")[1]["Cache-Control"], "no-cache")
        v = int((posters / "a.jpg").stat().st_mtime)
        self.assertEqual(get(f"a.jpg?v={v}")[1]["Cache-Control"], "max-age=31536000, immutable")
        self.assertEqual(get(f"a.jpg?v={v - 1}")[1]["Cache-Control"], "no-cache")


class SwapInPage(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_swap_art_rewrites_data_and_screen(self):
        """The page swaps a finished banner in place: its data and what is
        on screen point at the new ?v=, other pictures stay as they are."""
        app = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(encoding="utf-8")
        fn = re.search(r"^function swapArt\(changed\) \{.*?^\}", app, re.S | re.M).group(0)
        src = """
const el = { style: { backgroundImage: 'url("/img/a.banner.jpg?v=1")' } };
const $$ = (q) => (q.startsWith("[style") ? [el] : []);
const S = { data: { shows: [{ banner: "/img/a.banner.jpg?v=1", poster: "/img/a.jpg?v=1" }, { banner: "/img/b.banner.jpg?v=1" }] },
            fr: { page: { banner: "/img/a.banner.jpg?v=1" } } };
const frMemo = new Map(), canvasNow = { "cv-blur": "/img/a.banner.jpg?v=1" }, swapped = [];
const swapLayer = (cls, url) => swapped.push([cls, url]);
%s
swapArt({ "a.banner.jpg": 9 });
console.log(JSON.stringify([S.data.shows, S.fr.page.banner, el.style.backgroundImage, swapped]));
""" % fn
        out = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        shows, page, bg, swapped = json.loads(out.stdout)
        self.assertEqual(shows, [{"banner": "/img/a.banner.jpg?v=9", "poster": "/img/a.jpg?v=1"}, {"banner": "/img/b.banner.jpg?v=1"}])
        self.assertEqual(page, "/img/a.banner.jpg?v=9")
        self.assertEqual(bg, 'url("/img/a.banner.jpg?v=9")')
        self.assertEqual(swapped, [["cv-blur", "/img/a.banner.jpg?v=9"]])
        # The open show had only AniList's link: it moves to the sharpened
        # copy, for its own banner and for the page's.
        src = """
const $$ = () => [], canvasNow = {}, swapLayer = () => {};
const page = { banner: "https://x/7.jpg", entries: [{ id: 7, banner: "https://x/7.jpg" }, { id: 8, banner: null }, { id: 9, banner: "https://x/9.jpg" }] };
const S = { view: "fr", data: {}, fr: { page } }, frMemo = new Map([[7, page]]);
let painted = 0;
const paintCanvas = () => painted++;
%s
swapArt({ "stream-7.banner.jpg": 5 });
swapArt({ "stream-7.banner.jpg": 6 });
console.log(JSON.stringify([page.banner, page.entries.map((e) => e.banner), painted]));
""" % fn
        out = subprocess.run(["node", "-e", src], capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), ["/img/stream-7.banner.jpg?v=6", ["/img/stream-7.banner.jpg?v=6", None, "https://x/9.jpg"], 1])


class Switch(unittest.TestCase):
    def test_settings_switch_writes_the_config_file(self):
        cfg = Path(tempfile.mkdtemp(dir=support.TMP)) / "config.json"
        cfg.write_text(json.dumps({"port": 8787}))
        self.addCleanup(setattr, config, "UPSCALE_BANNERS", config.UPSCALE_BANNERS)
        with patch.object(settings, "CONFIG_PATH", cfg), patch.object(upscale, "turned_on") as on:
            settings.set_upscale(True)
            self.assertEqual(json.loads(cfg.read_text()), {"port": 8787, "upscale_banners": True})
            self.assertTrue(config.UPSCALE_BANNERS)
            on.assert_called_once()
            settings.set_upscale(False)
        self.assertFalse(json.loads(cfg.read_text())["upscale_banners"])
        self.assertFalse(config.UPSCALE_BANNERS)



class ArtStamps(unittest.TestCase):
    def test_changes_from_many_threads_all_count(self):
        import threading as th
        from pathlib import Path as P
        folder = P(tempfile.mkdtemp(dir=support.TMP))
        files = []
        for i in range(8):
            f = folder / ("%d.banner.jpg" % i)
            f.write_bytes(b"x")
            files.append(f)
        before = upscale.art["stamp"]
        threads = [th.Thread(target=lambda f=f: [upscale._changed(f) for _ in range(50)]) for f in files]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(upscale.art["stamp"] - before, 400)
        got = upscale.art_payload()
        self.assertTrue(all(f.name in got["changed"] for f in files))

if __name__ == "__main__":
    unittest.main()
