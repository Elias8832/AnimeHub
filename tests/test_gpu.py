"""Normal video starts through OpenGL, HDR and 10-bit stay on Vulkan
(Decision 138): where it applies, what a file is, and the pick in real mpv."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support
from animehub import database, gpu, streaming, system
from animehub.config import config

ROOT = Path(__file__).resolve().parent.parent
MPV, FFMPEG, FFPROBE = shutil.which("mpv"), shutil.which("ffmpeg"), shutil.which("ffprobe")


def screens(*outs):
    """A pretend /sys/class/drm: (card, output, status, driver)."""
    root = Path(tempfile.mkdtemp(dir=support.TMP))
    for card, out, status, driver in outs:
        drv = root / "drivers" / driver
        drv.mkdir(parents=True, exist_ok=True)
        dev = root / card / "device"
        if not dev.exists():
            dev.mkdir(parents=True)
            (dev / "driver").symlink_to(drv)
        (root / f"{card}-{out}").mkdir()
        (root / f"{card}-{out}" / "status").write_text(status + "\n")
    return mock.patch.object(gpu, "DRM", root)


@unittest.skipIf(os.name == "nt", "Linux only: mpv on Windows doesn't use Vulkan")
class Where(unittest.TestCase):
    def test_only_when_every_screen_is_on_nvidias_driver(self):
        nv, amd = ("card2", "DP-4", "connected", "nvidia"), ("card1", "eDP-1", "connected", "amdgpu")
        with screens(nv, ("card1", "DP-1", "disconnected", "amdgpu"), ("card1", "Writeback-1", "unknown", "amdgpu")):
            self.assertTrue(gpu.helps())
        with screens(nv, amd):
            self.assertFalse(gpu.helps())
        with screens(("card0", "DP-1", "connected", "nouveau")):
            self.assertFalse(gpu.helps())
        with screens():
            self.assertFalse(gpu.helps())

    def test_not_on_windows_or_android(self):
        with screens(("card0", "DP-1", "connected", "nvidia")):
            for name in ("WINDOWS", "ANDROID"):
                with mock.patch.object(system, name, True):
                    self.assertFalse(gpu.helps())

    def test_files_and_online_episodes_load_the_same_script(self):
        data = Path(tempfile.mkdtemp(dir=support.TMP))
        for p in (mock.patch.object(config, "DATA", data), mock.patch.object(config, "DB", data / "hub.db")):
            p.start()
            self.addCleanup(p.stop)
        database.init_db()
        with mock.patch.object(gpu, "helps", return_value=True):
            local, online = gpu.args(plain_file=True), streaming.player_flags("stream:1:1", "/tmp/t.sock", from_start=True)
        self.assertTrue(local[0].endswith("quick-start.lua"))
        self.assertIn("--script-opts-append=animehub-quick-plain=yes", local)
        self.assertTrue(any(f.startswith("--script=") and f.endswith("quick-start.lua") for f in online))
        self.assertTrue(all(" " not in f for f in online))
        with mock.patch.object(gpu, "helps", return_value=False):
            self.assertEqual(gpu.args(plain_file=True), [])
            self.assertFalse(any("quick" in f for f in streaming.player_flags("stream:1:1", "/tmp/t.sock", from_start=True)))


@unittest.skipIf(os.name == "nt", "Linux only")
@unittest.skipUnless(MPV and FFMPEG and FFPROBE, "needs mpv and ffmpeg")
class Pick(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(dir=support.TMP))
        src = [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=1"]
        x264 = ["-c:v", "libx264", "-preset", "ultrafast"]
        hdr = ["-x264-params", "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"]
        for name, extra in (("plain.mp4", [*x264, "-pix_fmt", "yuv420p"]), ("ten.mkv", [*x264, "-pix_fmt", "yuv420p10le"]),
                            ("hdr.mkv", [*x264, "-pix_fmt", "yuv420p", *hdr]),
                            ("plain.m3u8", [*x264, "-pix_fmt", "yuv420p"]), ("ten.m3u8", [*x264, "-pix_fmt", "yuv420p10le"]),
                            ("hdr.m3u8", [*x264, "-pix_fmt", "yuv420p", *hdr])):
            seg = ["-hls_segment_filename", str(cls.dir / (name + "%d.ts"))] if name.endswith("m3u8") else []
            r = subprocess.run([*src, *extra, *seg, str(cls.dir / name)], capture_output=True, text=True)
            if r.returncode:
                raise unittest.SkipTest("ffmpeg can't make the samples: " + r.stderr[-200:])

    def api(self, *names, plain=False, extra=()):
        """gpu-api at the end of what mpv played."""
        out = self.dir / "api.txt"
        spy = self.dir / "spy.lua"
        spy.write_text("mp.register_event('end-file', function() local f = io.open(%r, 'w') "
                       "f:write(mp.get_property('gpu-api') or '') f:close() end)" % str(out))
        script = ROOT / "mpv" / "quick-start.lua"
        r = subprocess.run([MPV, "--no-config", "--vo=null", "--ao=null", "--untimed", f"--script={script}", f"--script={spy}",
                            *(["--script-opts-append=animehub-quick-plain=yes"] if plain else []), *extra,
                            *(str(self.dir / n) for n in names)], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return out.read_text()

    def found(self, name):
        gpu._looked.clear()
        with mock.patch.object(gpu, "helps", return_value=True), mock.patch.object(gpu, "LOOK_WAIT", 10):
            first = gpu.plain(gpu.look(self.dir / name))
            with mock.patch.object(gpu.subprocess, "Popen", side_effect=AssertionError("asked twice")):
                self.assertEqual(gpu.plain(gpu.look(self.dir / name)), first)
        return first

    def test_the_hub_tells_a_file_apart(self):
        self.assertTrue(self.found("plain.mp4"))
        self.assertFalse(self.found("ten.mkv"))
        self.assertFalse(self.found("hdr.mkv"))

    def test_a_missing_or_slow_look_means_vulkan(self):
        gpu._looked.clear()
        with mock.patch.object(gpu, "helps", return_value=True):
            self.assertFalse(gpu.plain(gpu.look(self.dir / "gone.mp4")))
            with mock.patch.object(system, "find_program", return_value=None):
                self.assertFalse(gpu.plain(gpu.look(self.dir / "plain.mp4")))
            with mock.patch.object(gpu, "LOOK_WAIT", 0):
                self.assertFalse(gpu.plain(gpu.look(self.dir / "plain.mp4")))

    def test_files(self):
        if not self.api("plain.mp4", plain=True).startswith("opengl"):
            self.skipTest("this mpv takes no list for gpu-api")
        self.assertNotIn("opengl", self.api("plain.mp4"))  # the hub couldn't tell
        # Told wrongly: what gets decoded has the last word.
        self.assertNotIn("opengl", self.api("ten.mkv", plain=True))
        self.assertNotIn("opengl", self.api("hdr.mkv", plain=True))
        self.assertNotIn("opengl", self.api("plain.mp4", "ten.mkv", plain=True))

    def test_streams(self):
        if not self.api("plain.mp4", plain=True).startswith("opengl"):
            self.skipTest("this mpv takes no list for gpu-api")
        self.assertEqual(self.api("plain.m3u8"), "opengl,vulkan")
        self.assertNotIn("opengl", self.api("ten.m3u8"))
        self.assertNotIn("opengl", self.api("hdr.m3u8"))

    def test_shaders_opengl_would_leave_out_mean_vulkan(self):
        """Anime4K's Restore_CNN_UL reads 16 textures in one step: OpenGL
        leaves the whole shader out, without a word."""
        if not self.api("plain.mp4", plain=True).startswith("opengl"):
            self.skipTest("this mpv takes no list for gpu-api")

        def shader(name, binds, more=""):
            path = self.dir / name
            path.write_text("//!DESC a\n//!HOOK MAIN\n//!BIND HOOKED\n//!SAVE T\nvec4 hook() { return HOOKED_tex(HOOKED_pos); }\n"
                            "//!DESC b\n//!HOOK MAIN\n" + "//!BIND T\n" * binds + more + "vec4 hook() { return T_tex(T_pos); }\n")
            return str(path)
        fine, much, compute = shader("fine.glsl", 15), shader("much.glsl", 16), shader("compute.glsl", 1, "//!COMPUTE 8 8\n")
        for shaders, opengl in (([fine], True), ([fine, much], False), ([compute], False), ([str(self.dir / "gone.glsl")], False)):
            got = self.api("plain.mp4", plain=True, extra=[f"--glsl-shaders-append={x}" for x in shaders])
            self.assertEqual("opengl" in got, opengl, shaders)
        # Picked while it plays
        pick = self.dir / "pick.lua"
        pick.write_text("mp.register_event('file-loaded', function() mp.commandv('change-list', 'glsl-shaders', 'append', %r) end)" % much)
        self.assertNotIn("opengl", self.api("plain.mp4", plain=True, extra=[f"--script={pick}"]))

    def test_the_users_own_choice_wins(self):
        self.assertEqual(self.api("plain.mp4", plain=True, extra=["--gpu-api=vulkan"]), "vulkan")
        self.assertNotIn("opengl", self.api("plain.mp4", plain=True, extra=["--gpu-context=waylandvk"]))


if __name__ == "__main__":
    unittest.main()
