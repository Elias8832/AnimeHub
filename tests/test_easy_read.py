"""Tests for Easy-read subtitles (expandable settings, bundled fonts, profiles, mpv Lua, streaming parity, JS preview & phone VTT)."""

import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401
from animehub import database, player, server, settings, streaming
from animehub.config import config

ROOT = Path(__file__).resolve().parent.parent
APP = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "web" / "style.css").read_text(encoding="utf-8")
MPV = shutil.which("mpv")
NODE = shutil.which("node")


def run_js(code):
    r = subprocess.run([NODE, "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=15)
    if r.returncode != 0:
        raise AssertionError(f"node failed ({r.returncode}): {r.stderr}")
    return r.stdout


class EasyReadSettingsAndFlags(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        d = Path(cls.directory.name)
        cls.patches = [
            mock.patch.object(config, "DATA", d),
            mock.patch.object(config, "DB", d / "hub.db"),
            mock.patch.object(config, "LIBRARY", None),
        ]
        for p in cls.patches:
            p.start()
        database.init_db()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.bound = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for p in reversed(cls.patches):
            p.stop()
        cls.directory.cleanup()

    def get(self, path):
        req = urllib.request.Request(f"http://127.0.0.1:{self.bound}{path}",
                                     headers={"Host": "127.0.0.1:8787"})
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, json.loads(res.read())

    def post(self, body, path="/api/settings"):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.bound}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Host": "127.0.0.1:8787"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_bundled_readability_fonts_and_licenses(self):
        for rel in (
            "mpv/fonts/Lexend-Regular.ttf",
            "mpv/fonts/Lexend-Bold.ttf",
            "mpv/fonts/AtkinsonHyperlegible-Regular.ttf",
            "mpv/fonts/AtkinsonHyperlegible-Bold.ttf",
            "web/fonts/lexend-latin.woff2",
            "web/fonts/atkinson-400-latin.woff2",
            "web/fonts/atkinson-700-latin.woff2",
            "web/fonts/OFL-lexend.txt",
            "web/fonts/OFL-atkinsonhyperlegible.txt",
        ):
            self.assertTrue((ROOT / rel).is_file(), rel)

        self.addCleanup(settings.set_setting, "mpv_sub_font", "own")
        for key, family in (("lexend", "Lexend"), ("atkinson", "Atkinson Hyperlegible")):
            code, body = self.post({"mpv_sub_font": key})
            self.assertEqual(code, 200)
            self.assertEqual(body["mpv"]["sub_font"], key)
            inc = [f for f in settings.mpv_flags() if f.startswith("--include=")]
            self.assertEqual(len(inc), 1)
            self.assertIn(f"sub-font={family}", Path(inc[0].split("=", 1)[1]).read_text(encoding="utf-8"))

    def test_expandable_settings_profiles_and_live_sync(self):
        self.addCleanup(settings.apply_sub_profile, "own")
        self.addCleanup(settings.set_setting, "mpv_sub_profiles", "[]")

        # Defaults: master off, sensible modular defaults ready when switched on.
        code, body = self.get("/api/settings")
        self.assertEqual(code, 200)
        self.assertEqual(body["mpv"]["sub_easy_read"], "off")
        self.assertEqual(body["mpv"]["sub_er_anchors"], "bigger")
        self.assertEqual(body["mpv"]["sub_er_dim"], "on")
        self.assertEqual(body["mpv"]["sub_er_font"], "lexend")
        self.assertEqual(body["mpv"]["sub_er_tracking"], "subtle")
        self.assertEqual(body["mpv"]["sub_er_contrast"], "on")

        # Updating any Easy-read key persists and triggers live mpv sync.
        with mock.patch.object(player, "sync_easy_read") as sync_mock:
            code, body = self.post({
                "mpv_sub_easy_read": "on",
                "mpv_sub_er_anchors": "both",
                "mpv_sub_er_dim": "off",
                "mpv_sub_er_font": "atkinson",
                "mpv_sub_er_tracking": "wide",
                "mpv_sub_er_contrast": "off",
            })
            self.assertEqual(code, 200)
            self.assertTrue(sync_mock.called)
            self.assertEqual(settings.easy_read_prefs(), {
                "on": True, "anchors": "both", "dim": False,
                "font": "atkinson", "tracking": "wide", "contrast": False,
            })

        # Turning Easy-read back off returns to My config without staying "custom" due to sub-picks.
        code, body = self.post({"mpv_sub_easy_read": "off"})
        self.assertEqual(code, 200)
        self.assertEqual(body["mpv"]["sub_profile"], "own")

        # Invalid values rejected atomically.
        for bad in ({"mpv_sub_easy_read": "bigger"}, {"mpv_sub_er_anchors": "huge"},
                    {"mpv_sub_er_font": "comic"}, {"mpv_sub_er_tracking": "max"},
                    {"mpv_sub_er_dim": "maybe"}, {"mpv_sub_er_contrast": "yes"}):
            self.assertEqual(self.post(bad)[0], 400, bad)

        # Built-in Easy read preset applies full defaults; Reset returns to My config (off).
        with mock.patch.object(player, "sync_easy_read") as sync_mock:
            code, body = self.post({"op": "apply", "id": "easyread"}, "/api/subtitles/profile")
            self.assertEqual(code, 200)
            self.assertEqual(body["mpv"]["sub_profile"], "easyread")
            self.assertEqual(body["mpv"]["sub_easy_read"], "on")
            self.assertEqual(body["mpv"]["sub_er_font"], "lexend")
            self.assertEqual(body["mpv"]["sub_er_tracking"], "subtle")
            self.assertTrue(sync_mock.called)

            code, body = self.post({"op": "reset"}, "/api/subtitles/profile")
            self.assertEqual(code, 200)
            self.assertEqual(body["mpv"]["sub_profile"], "own")
            self.assertEqual(body["mpv"]["sub_easy_read"], "off")

        # Saved profile remembers custom Easy-read picks; legacy profile without them cleans cleanly.
        self.post({"mpv_sub_easy_read": "on", "mpv_sub_er_font": "atkinson", "mpv_sub_er_anchors": "bold"})
        code, body = self.post({"op": "save", "name": "Focus mode"}, "/api/subtitles/profile")
        self.assertEqual(code, 200)
        pid = body["mpv"]["sub_profiles"][0]["id"]
        self.post({"op": "apply", "id": "own"}, "/api/subtitles/profile")
        code, body = self.post({"op": "apply", "id": pid}, "/api/subtitles/profile")
        self.assertEqual((body["mpv"]["sub_easy_read"], body["mpv"]["sub_er_font"], body["mpv"]["sub_er_anchors"]),
                         ("on", "atkinson", "bold"))

        cleaned = settings._clean_sub_values({"sub_font": "app", "sub_size": "normal"})
        self.assertEqual(cleaned["sub_easy_read"], "off")
        self.assertEqual(cleaned["sub_er_font"], "lexend")

    def test_local_and_streaming_flags_parity(self):
        self.addCleanup(settings.apply_sub_profile, "own")
        self.addCleanup(settings.set_setting, "mpv_design", "on")

        settings.set_setting("mpv_design", "off")
        settings.set_setting("mpv_sub_easy_read", "off")
        settings.set_setting("mpv_sub_er_anchors", "bold")
        settings.set_setting("mpv_sub_er_font", "atkinson")
        local_off = player.easy_read_args()
        self.assertTrue(any(f.startswith("--script=") and "sub-easyread.lua" in f for f in local_off))
        # H14: always emit initial Easy-read opts (with on=no) + --osd-fonts-dir when design != 'on'
        # so live toggling preserves saved prefs and bundled fonts work immediately.
        self.assertIn("--script-opts-append=animehub_easyread-on=no", local_off)
        self.assertIn("--script-opts-append=animehub_easyread-anchors=bold", local_off)
        self.assertIn("--script-opts-append=animehub_easyread-font=atkinson", local_off)
        self.assertTrue(any(f.startswith("--osd-fonts-dir=") for f in local_off))

        settings.set_setting("mpv_sub_easy_read", "on")
        settings.set_setting("mpv_sub_er_anchors", "both")
        settings.set_setting("mpv_sub_er_font", "atkinson")
        settings.set_setting("mpv_sub_er_tracking", "wide")
        local_on = player.easy_read_args()
        for expected in (
            "--script-opts-append=animehub_easyread-on=yes",
            "--script-opts-append=animehub_easyread-anchors=both",
            "--script-opts-append=animehub_easyread-font=atkinson",
            "--script-opts-append=animehub_easyread-tracking=wide",
        ):
            self.assertIn(expected, local_on)
        self.assertTrue(any(f.startswith("--osd-fonts-dir=") for f in local_on))

        stream_flags = streaming.player_flags("stream:1:1", "/tmp/test.sock")
        self.assertTrue(any(f.startswith("--script=") and "sub-easyread.lua" in f for f in stream_flags))
        self.assertIn("--script-opts-append=animehub_easyread-on=yes", stream_flags)
        self.assertIn("--script-opts-append=animehub_easyread-font=atkinson", stream_flags)
        self.assertTrue(all(" " not in f for f in stream_flags))

    def test_custom_uploaded_font_available_in_osd_fonts_dir(self):
        """H14: when a custom uploaded subtitle font (u:...) is active,
        --osd-fonts-dir exposes both bundled fonts and the uploaded font file."""
        from animehub import fonts
        ttf = fonts.font_dir() / "Demo_EasyRead.ttf"
        ttf.parent.mkdir(parents=True, exist_ok=True)
        ttf.write_bytes(b"\x00\x01\x00\x00" + b"\x00" * 16)
        self.addCleanup(ttf.unlink, missing_ok=True)
        self.addCleanup(settings.set_setting, "mpv_sub_font", "own")
        self.addCleanup(settings.set_setting, "mpv_design", "on")
        settings.set_setting("mpv_sub_font", "u:Demo_EasyRead.ttf")
        settings.set_setting("mpv_design", "off")
        args = player.easy_read_args()
        fdir_flag = next((f for f in args if f.startswith("--osd-fonts-dir=")), None)
        self.assertIsNotNone(fdir_flag)
        fdir = Path(fdir_flag.split("=", 1)[1])
        self.assertTrue((fdir / "Demo_EasyRead.ttf").exists())
        self.assertTrue((fdir / "Lexend-Regular.ttf").exists())

    def test_sync_easy_read_pushes_ipc_json(self):
        self.addCleanup(settings.apply_sub_profile, "own")
        settings.set_setting("mpv_sub_easy_read", "on")
        settings.set_setting("mpv_sub_er_anchors", "bold")
        sent = []
        with mock.patch.dict(player._active, {"ep1": {"sock": "/tmp/fake.sock"}}, clear=False), \
             mock.patch.object(player, "mpv_ipc", side_effect=lambda s, cmd: sent.append((s, cmd))):
            player.sync_easy_read()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "/tmp/fake.sock")
        self.assertEqual(sent[0][1][:2], ["script-message", "anime-hub-easyread"])
        payload = json.loads(sent[0][1][2])
        self.assertTrue(payload["on"])
        self.assertEqual(payload["anchors"], "bold")


@unittest.skipUnless(MPV, "mpv not installed")
class EasyReadMpvLuaTests(unittest.TestCase):
    def _run_capture(self, sub_content, sub_ext, er_opts, extra_args=()):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            sub = p / f"sample{sub_ext}"
            sub.write_text(sub_content, encoding="utf-8")
            cap = p / "events.txt"
            wrap = p / "wrap.lua"
            lua_src = (ROOT / "mpv" / "sub-easyread.lua").as_posix()
            wrap.write_text(f"""
local mp = require("mp")
local orig_create = mp.create_osd_overlay
mp.create_osd_overlay = function(fmt)
    local o = orig_create(fmt)
    local orig_upd = o.update
    local function wrapped(self)
        if self.data and self.data ~= "" and not self.hidden then
            local f = io.open({cap.as_posix()!r}, "w")
            f:write("RES=" .. tostring(self.res_x) .. "x" .. tostring(self.res_y) .. "\\n")
            f:write(self.data)
            f:close()
            mp.add_timeout(0.05, function() mp.command("quit") end)
        end
        -- mpv sends every field of the overlay (compute_bounds runs it
        -- synchronously), so the wrapper must not be one of them then.
        self.update = nil
        local res = orig_upd(self)
        self.update = wrapped
        return res
    end
    o.update = wrapped
    return o
end
dofile({lua_src!r})
mp.add_timeout(4.0, function() mp.command("quit") end)
""", encoding="utf-8")
            r = subprocess.run([
                MPV, "--no-config", "--vo=null", "--ao=null",
                "--sub-font-size=40", "--sub-bold=yes", "--sub-ass-override=yes",
                f"--sub-file={sub}",
                f"--script={wrap}",
                *[f"--script-opts-append=animehub_easyread-{k}={v}" for k, v in er_opts.items()],
                *extra_args,
                "av://lavfi:color=c=black:s=640x360:d=2",
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            return cap.read_text(encoding="utf-8") if cap.exists() else ""

    def test_ass_modular_features_and_sign_preservation(self):
        ass = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,2,20,20,24,1
Style: Sign,Arial,32,&H0000FFFF,&H000000FF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,2,0,8,20,20,20,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:03.00,Default,,0,0,0,,{\\i1}We'll{\\i0} see a Brücke — I've arrived.
Dialogue: 0,0:00:00.00,0:00:03.00,Sign,,0,0,0,,{\\pos(640,120)}Tokyo Station
"""
        # Full stack: Lexend + subtle tracking + calm contrast + bigger + dimmed tails.
        full = self._run_capture(ass, ".ass", {
            "on": "yes", "anchors": "bigger", "dim": "yes",
            "font": "lexend", "tracking": "subtle", "contrast": "yes",
        })
        self.assertIn("{\\pos(640,120)}Tokyo Station", full)
        self.assertIn("\\fnLexend", full)
        self.assertIn("\\fsp1.40", full)
        self.assertIn("\\1c&HD6F5FF&", full)  # warm off-white calm contrast
        self.assertIn("\\p1}", full)  # translucent rounded box backdrop
        # Softer tails are a darker shade, never see-through.
        self.assertIn("{\\1c&HD6F5FF&\\fs50}W{\\fs40\\1c&HB8D3DB&}e'll", full)
        self.assertIn("{\\1c&HD6F5FF&\\fs50}B{\\fs40\\1c&HB8D3DB&}rücke", full)
        dialogue = [ln for ln in full.splitlines() if "rücke" in ln][0]
        self.assertEqual(set(re.findall(r"\\1a(&H\w\w&)", dialogue)), {"&H00&"})

        # Atkinson + wide tracking + bold + no dim + no calm contrast.
        bold = self._run_capture(ass, ".ass", {
            "on": "yes", "anchors": "bold", "dim": "no",
            "font": "atkinson", "tracking": "wide", "contrast": "no",
        })
        self.assertIn("\\fnAtkinson Hyperlegible", bold)
        self.assertIn("\\fsp2.80", bold)
        self.assertIn("\\b0", bold)
        self.assertIn("{\\b1}We{\\b0}'ll", bold)
        self.assertIn("{\\b1}I{\\b0}'ve", bold)
        self.assertIn("{\\b1}Brü{\\b0}cke", bold)
        self.assertNotIn("\\p1}", bold)  # no backdrop box when calm contrast off

        # Anchors off, typography-only Easy-read (Lexend + subtle tracking + calm box, untouched words).
        typo_only = self._run_capture(ass, ".ass", {
            "on": "yes", "anchors": "off", "dim": "yes",
            "font": "lexend", "tracking": "subtle", "contrast": "yes",
        })
        self.assertIn("\\fnLexend", typo_only)
        self.assertIn("{\\i1}We'll{\\i0} see a Brücke", typo_only)
        self.assertNotIn("&HB8D3DB&", typo_only)

    def test_line_spacing_and_hotkey_toggle(self):
        vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\n<i>First line here\nSecond line here</i>\n"
        tight = self._run_capture(vtt, ".vtt", {"on": "yes", "anchors": "bigger", "dim": "no", "font": "keep", "tracking": "off", "contrast": "no"},
                                  extra_args=("--sub-line-spacing=-4",))
        wide = self._run_capture(vtt, ".vtt", {"on": "yes", "anchors": "bigger", "dim": "no", "font": "keep", "tracking": "off", "contrast": "no"},
                                 extra_args=("--sub-line-spacing=11",))
        # Extract vertical y positions of line 1 and line 2; wide spacing must separate them more than tight.
        import re
        ys_tight = [int(y) for y in re.findall(r"\\pos\(\d+,(\d+)\)", tight)]
        ys_wide = [int(y) for y in re.findall(r"\\pos\(\d+,(\d+)\)", wide)]
        self.assertEqual(len(ys_tight), 2)
        self.assertEqual(len(ys_wide), 2)
        self.assertGreater(ys_wide[1] - ys_wide[0], ys_tight[1] - ys_tight[0] + 10)
        # Italic state opened on line 1 carries across the \N split onto line 2.
        line2 = [ln for ln in wide.splitlines() if "econd" in ln][0]
        self.assertIn("\\i1", line2)

        # Hotkey script-message anime-hub-easyread-toggle flips on -> off -> on and updates user-data.
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            sub = p / "sample.vtt"
            sub.write_text(vtt, encoding="utf-8")
            log = p / "log.txt"
            probe = p / "probe.lua"
            probe.write_text(f"""
local f = io.open({log.as_posix()!r}, "w")
mp.add_timeout(0.35, function()
    mp.commandv("script-message", "anime-hub-easyread-toggle")
end)
mp.add_timeout(0.65, function()
    f:write("after1=" .. tostring(mp.get_property_bool("sub-visibility")) .. "|" .. tostring(mp.get_property_native("user-data/anime-hub/easyread")) .. "\\n")
    mp.commandv("script-message", "anime-hub-easyread-toggle")
end)
mp.add_timeout(0.95, function()
    f:write("after2=" .. tostring(mp.get_property_bool("sub-visibility")) .. "|" .. tostring(mp.get_property_native("user-data/anime-hub/easyread")) .. "\\n")
    f:close()
    mp.command("quit")
end)
""", encoding="utf-8")
            r = subprocess.run([
                MPV, "--no-config", "--vo=null", "--ao=null",
                f"--sub-file={sub}",
                f"--script={(ROOT / 'mpv' / 'sub-easyread.lua').as_posix()}",
                "--script-opts-append=animehub_easyread-on=yes",
                f"--script={probe}",
                "av://lavfi:color=c=black:s=640x360:d=3",
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            lines = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].startswith("after1=true|"))
            self.assertIn('"on":false', lines[0])
            self.assertTrue(lines[1].startswith("after2=false|"))
            self.assertIn('"on":true', lines[1])

    def test_webvtt_and_visibility_cycle(self):
        vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\n<i>Cherry</i> blossoms fall.\n"
        out = self._run_capture(vtt, ".vtt", {"on": "yes", "anchors": "both", "dim": "no", "font": "keep", "tracking": "off", "contrast": "no"})
        self.assertIn("RES=1280x720", out)
        self.assertIn("{\\i1}{\\b1\\fs50}C{\\fs40}he{\\b0}rry{\\i0}", out)

        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            sub = p / "sample.vtt"
            sub.write_text(vtt, encoding="utf-8")
            log = p / "log.txt"
            probe = p / "probe.lua"
            probe.write_text(f"""
local f = io.open({log.as_posix()!r}, "w")
mp.add_timeout(0.35, function()
    f:write("start=" .. tostring(mp.get_property_bool("sub-visibility")) .. "\\n")
    mp.commandv("cycle", "sub-visibility")
end)
mp.add_timeout(0.65, function()
    f:write("cycled=" .. tostring(mp.get_property_bool("sub-visibility")) .. "\\n")
    mp.commandv("script-message", "anime-hub-easyread", '{{"on":false}}')
end)
mp.add_timeout(0.95, function()
    f:write("off=" .. tostring(mp.get_property_bool("sub-visibility")) .. "\\n")
    f:close()
    mp.command("quit")
end)
""", encoding="utf-8")
            r = subprocess.run([
                MPV, "--no-config", "--vo=null", "--ao=null",
                f"--sub-file={sub}",
                f"--script={(ROOT / 'mpv' / 'sub-easyread.lua').as_posix()}",
                "--script-opts-append=animehub_easyread-on=yes",
                f"--script={probe}",
                "av://lavfi:color=c=black:s=640x360:d=3",
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(log.read_text(encoding="utf-8").splitlines(),
                             ["start=false", "cycled=false", "off=false"])

    def test_rapid_toggle_preserves_user_visibility_and_single_render_per_cue(self):
        """H14 + M13: rapid off->on toggle does not misread mpv's async sub-visibility
        event as a user 'v' press; a single cue only updates the overlay once."""
        vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\nHello rapid toggle world.\n"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            sub = p / "sample.vtt"
            sub.write_text(vtt, encoding="utf-8")
            log = p / "log.txt"
            wrap = p / "wrap.lua"
            lua_src = (ROOT / "mpv" / "sub-easyread.lua").as_posix()
            wrap.write_text(f"""
local mp = require("mp")
local updates = 0
local last_data = ""
local orig_create = mp.create_osd_overlay
mp.create_osd_overlay = function(fmt)
    local o = orig_create(fmt)
    return setmetatable({{}}, {{
        __index = function(_, k)
            if k == "update" then
                return function()
                    if o.data and o.data ~= "" and not o.hidden then
                        updates = updates + 1
                        last_data = o.data
                    end
                    return o:update()
                end
            elseif k == "remove" then
                return function()
                    last_data = ""
                    return o:remove()
                end
            end
            return o[k]
        end,
        __newindex = function(_, k, v) o[k] = v end,
    }})
end
dofile({lua_src!r})
local init_updates = 0
mp.add_timeout(0.35, function()
    init_updates = updates
    -- Rapid off -> on before async sub-visibility=true arrives.
    mp.commandv("script-message", "anime-hub-easyread", '{{"on":false}}')
    mp.commandv("script-message", "anime-hub-easyread", '{{"on":true}}')
end)
mp.add_timeout(0.75, function()
    local f = io.open({log.as_posix()!r}, "w")
    f:write("init_updates=" .. tostring(init_updates) .. "\\n")
    f:write("visible_after_rapid=" .. tostring(last_data ~= "") .. "\\n")
    f:write("native_vis=" .. tostring(mp.get_property_bool("sub-visibility")) .. "\\n")
    f:close()
    mp.command("quit")
end)
""", encoding="utf-8")
            r = subprocess.run([
                MPV, "--no-config", "--vo=null", "--ao=null", "--keep-open=yes",
                f"--sub-file={sub}",
                f"--script={wrap}",
                "--script-opts-append=animehub_easyread-on=yes",
                "av://lavfi:color=c=black:s=640x360:d=3",
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            lines = dict(ln.split("=", 1) for ln in log.read_text(encoding="utf-8").splitlines())
            self.assertEqual(lines["init_updates"], "1")
            self.assertEqual(lines["visible_after_rapid"], "true")
            self.assertEqual(lines["native_vis"], "false")

    def test_m13_dialogue_no_conflicting_an_and_transparent_alpha_preserved(self):
        """M13: dialogue style_to_tags omits conflicting \\an so outer \\an holds;
        inline transparent alpha ({\\alpha&HFF&}) is not made visible by dim=yes."""
        ass = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TopLeft,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,7,20,20,24,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:03.00,TopLeft,,0,0,0,,{\\alpha&HFF&}Hidden{\\alpha&H00&}Visible
"""
        out = self._run_capture(
            ass, ".ass",
            {"on": "yes", "anchors": "bigger", "dim": "yes", "font": "lexend", "tracking": "off", "contrast": "no"},
            extra_args=("--sub-ass-override=no",),
        )
        dialogue_line = [ln for ln in out.splitlines() if "isible" in ln][0]
        # Outer wrapper uses \an8; inner style tags must NOT re-emit \an7.
        self.assertTrue(dialogue_line.startswith("{\\an8\\pos("), dialogue_line)
        self.assertNotIn("\\an7", dialogue_line)
        # Text inside {\alpha&HFF&}...{\alpha&H00&} must not get a \1a override.
        hidden_part = dialogue_line.split("{\\alpha&HFF&}", 1)[1].split("{\\alpha&H00&}", 1)[0]
        self.assertNotIn("\\1a", hidden_part)
        # Text after {\alpha&H00&} still receives dimmed tails.
        visible_part = dialogue_line.split("{\\alpha&H00&}", 1)[1]
        self.assertIn("\\1c&HFFFFFF&", visible_part)
        self.assertIn("\\1c&HDBDBDB&", visible_part)

    def test_inline_colours_keep_their_shade_end_and_reach_the_next_line(self):
        """A coloured word gets softer tails in its own colour, the text after it
        goes back to the line's colour, and a colour open at a line break holds."""
        srt = ('1\n00:00:00,000 --> 00:00:03,000\n'
               'Dear <font color="#ffff00">Yamamoto</font> there\n'
               '<font color="#ff0000">red one\nred two</font>\n')
        er = {"on": "yes", "anchors": "bigger", "font": "lexend", "tracking": "off", "contrast": "yes"}
        out = self._run_capture(srt, ".srt", {**er, "dim": "yes"})
        self.assertIn("{\\1c&HFFFF&\\fs50}Y{\\fs40\\1c&H00DBDB&}amamoto", out)
        self.assertIn("{\\1c&HD6F5FF&\\fs50}t{\\fs40\\1c&HB8D3DB&}here", out)
        self.assertIn("{\\1c&HFF&\\fs50}t{\\fs40\\1c&H0000DB&}wo", out)
        self.assertNotRegex(out, r"\\1?c[\\}]")
        plain = self._run_capture(srt, ".srt", {**er, "dim": "no", "anchors": "off"})
        self.assertRegex(plain, r"Yamamoto\{\\1c&HD6F5FF&\} there")
        self.assertRegex([ln for ln in plain.splitlines() if "red two" in ln][0], r"\\1?c&HFF&\}red two")

    ASS_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,2,20,20,24,1
Style: Italics,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,1,0,0,100,100,0,0,1,2,1,2,20,20,24,1
Style: Top,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,8,20,20,24,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def test_animated_cue_left_to_libass_and_v_still_toggles(self):
        """L2-2: the overlay is a still picture, so a cue with \\fad/\\move/\\t/\\k
        is shown by libass itself; `v` during it still counts, plain cues return."""
        ass = self.ASS_HEAD + (
            "Dialogue: 0,0:00:00.00,0:00:03.00,Default,,0,0,0,,{\\fad(300,300)}Fading line\n"
            "Dialogue: 0,0:00:03.00,0:00:06.00,Default,,0,0,0,,Plain line\n"
            "Dialogue: 0,0:00:06.00,0:00:09.00,Default,,0,0,0,,{\\k20}Ka{\\k30}ra{\\k40}oke line\n"
            "Dialogue: 0,0:00:09.00,0:00:12.00,Default,,0,0,0,,Plain line again\n"
        )
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            sub = p / "sample.ass"
            sub.write_text(ass, encoding="utf-8")
            log = p / "log.txt"
            wrap = p / "wrap.lua"
            wrap.write_text(f"""
local mp = require("mp")
local shown = ""
local orig_create = mp.create_osd_overlay
mp.create_osd_overlay = function(fmt)
    local o = orig_create(fmt)
    return setmetatable({{}}, {{
        __index = function(_, k)
            if k == "update" then
                return function()
                    if not o.hidden then shown = o.data or "" end
                    return o:update()
                end
            elseif k == "remove" then
                return function() shown = ""; return o:remove() end
            end
            return o[k]
        end,
        __newindex = function(_, k, v) o[k] = v end,
    }})
end
dofile({(ROOT / 'mpv' / 'sub-easyread.lua').as_posix()!r})
local f = io.open({log.as_posix()!r}, "w")
local function note(name)
    f:write(name .. "=" .. tostring(mp.get_property_bool("sub-visibility")) .. "|" .. tostring(shown:find("line", 1, true) ~= nil) .. "\\n")
end
-- lavfi can only seek forward.
local steps = {{
    {{ 0.3, function() mp.commandv("seek", "1.5", "absolute+exact") end }},
    {{ 0.7, function() note("fade") end }},
    {{ 0.8, function() mp.commandv("seek", "4.5", "absolute+exact") end }},
    {{ 1.2, function() note("plain") end }},
    {{ 1.3, function() mp.commandv("seek", "7.5", "absolute+exact") end }},
    {{ 1.7, function() note("karaoke"); mp.commandv("cycle", "sub-visibility") end }},
    {{ 2.0, function() note("karaoke_off"); mp.commandv("seek", "10.5", "absolute+exact") end }},
    {{ 2.4, function() note("plain_off"); mp.commandv("cycle", "sub-visibility") end }},
    {{ 2.7, function() note("plain_on"); f:close(); mp.command("quit") end }},
}}
for _, s in ipairs(steps) do mp.add_timeout(s[1], s[2]) end
""", encoding="utf-8")
            r = subprocess.run([
                MPV, "--no-config", "--vo=null", "--ao=null", "--pause", "--keep-open=yes",
                f"--sub-file={sub}", f"--script={wrap}",
                "--script-opts-append=animehub_easyread-on=yes",
                "--script-opts-append=animehub_easyread-anchors=off",
                "av://lavfi:color=c=black:s=640x360:d=13",
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            got = dict(ln.split("=", 1) for ln in log.read_text(encoding="utf-8").splitlines())
            # native subs visible | overlay drawing the line
            self.assertEqual(got["fade"], "true|false")
            self.assertEqual(got["plain"], "false|true")
            self.assertEqual(got["karaoke"], "true|false")
            self.assertEqual(got["karaoke_off"], "false|false")  # `v` while libass shows it
            self.assertEqual(got["plain_off"], "false|false")    # ...still off on the next cue
            self.assertEqual(got["plain_on"], "false|true")

    def test_restyle_keeps_style_italics_placement_and_resets(self):
        """L2-3 + L2-4: with sub-ass-override=yes a line keeps its style's
        italics and top placement; \\r returns to the line's own Easy-read tags."""
        ass = self.ASS_HEAD + (
            "Dialogue: 0,0:00:00.00,0:00:03.00,Default,,0,0,0,,{\\i1}Wait{\\r} for me\n"
            "Dialogue: 0,0:00:00.00,0:00:03.00,Italics,,0,0,0,,Inner thought\\Nsecond{\\i0} half\\Nthird\n"
            "Dialogue: 0,0:00:00.00,0:00:03.00,Top,,0,0,0,,Speaker on top {\\rItalics}aside\n"
        )
        out = self._run_capture(ass, ".ass", {
            "on": "yes", "anchors": "off", "dim": "no",
            "font": "lexend", "tracking": "off", "contrast": "no",
        })
        lines = out.splitlines()
        inner = [ln for ln in lines if "Inner thought" in ln][0]
        self.assertTrue(inner.startswith("{\\an2\\pos("), inner)
        self.assertRegex(inner, r"\\i0\\c[^}]*\\i1}Inner thought")
        # {\i0} on line 2 carries onto line 3 instead of the style's italics.
        third = [ln for ln in lines if ln.endswith("third")][0]
        self.assertTrue(third.split("}", 2)[1].endswith("\\i0"), third)
        top = [ln for ln in lines if "Speaker on top" in ln][0]
        self.assertTrue(top.startswith("{\\an8\\pos(640,32)}"), top)
        # \rItalics → that style's tags (Easy-read font, italic) right after the reset.
        self.assertRegex(top, r"\{\\rItalics\\fnLexend[^}]*\\i1}aside")
        wait = [ln for ln in lines if "Wait" in ln][0]
        self.assertIn("{\\r\\fnLexend", wait)

    def test_contrast_box_follows_measured_text(self):
        """L2-6: the calm-contrast box is sized from what libass draws, not a
        per-character guess, so wide CJK and narrow Latin both fit."""
        for text in ("今日は本当にありがとうございました。また明日。",
                     "We will meet again tomorrow at the old station."):
            with self.subTest(text=text[:8]):
                srt = f"1\n00:00:00,000 --> 00:00:03,000\n{text}\n"
                with tempfile.TemporaryDirectory() as d:
                    p = Path(d)
                    sub = p / "sample.srt"
                    sub.write_text(srt, encoding="utf-8")
                    log = p / "bounds.txt"
                    wrap = p / "wrap.lua"
                    wrap.write_text(f"""
local mp = require("mp")
local utils = require("mp.utils")
local orig_create = mp.create_osd_overlay
mp.create_osd_overlay = function(fmt)
    local o = orig_create(fmt)
    local orig_upd = o.update
    local function wrapped(self)
        if self.data and self.data ~= "" and not self.hidden then
            local f = io.open({log.as_posix()!r}, "w")
            for line in self.data:gmatch("[^\\n]+") do
                local b = mp.command_native({{name = "osd-overlay", id = 77, format = "ass-events",
                    data = line, res_x = self.res_x, res_y = self.res_y, z = 0,
                    compute_bounds = true, hidden = true}})
                f:write((line:find("\\\\p1}}", 1, true) and "box " or "text ") .. utils.format_json(b) .. "\\n")
            end
            f:close()
            mp.add_timeout(0.05, function() mp.command("quit") end)
        end
        self.update = nil
        local res = orig_upd(self)
        self.update = wrapped
        return res
    end
    o.update = wrapped
    return o
end
dofile({(ROOT / 'mpv' / 'sub-easyread.lua').as_posix()!r})
mp.add_timeout(4.0, function() mp.command("quit") end)
""", encoding="utf-8")
                    r = subprocess.run([
                        MPV, "--no-config", "--vo=null", "--ao=null",
                        f"--sub-file={sub}", f"--script={wrap}",
                        "--script-opts-append=animehub_easyread-on=yes",
                        "--script-opts-append=animehub_easyread-font=keep",
                        "--script-opts-append=animehub_easyread-anchors=off",
                        "av://lavfi:color=c=black:s=1280x720:d=2",
                    ], capture_output=True, text=True, timeout=15)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    rows = [ln.split(" ", 1) for ln in log.read_text(encoding="utf-8").splitlines()]
                    box = [json.loads(b) for kind, b in rows if kind == "box"][0]
                    txt = [json.loads(b) for kind, b in rows if kind == "text"][0]
                    self.assertLessEqual(box["x0"], txt["x0"])
                    self.assertGreaterEqual(box["x1"], txt["x1"])
                    # Padding only: no ~50 % too-wide box around Latin text.
                    self.assertLess((box["x1"] - box["x0"]) - (txt["x1"] - txt["x0"]), 70)


class EasyReadFrontendTests(unittest.TestCase):
    def test_ui_wiring_expandable_settings_phone_and_mpv_panels(self):
        fn = APP[APP.index("const ER_DESC ="):APP.index("function skipGroup(")]
        for row in ('"Easy-read subtitles"', '"Word starts"', '"Softer word tails"',
                    '"Readability font"', '"Letter spacing"', '"Calm contrast"'):
            self.assertIn(f"srow({row},", fn)
        self.assertIn('foldRow("er", "Easy-read subtitles"', fn)
        self.assertIn('<div class="er-sub">', APP)
        self.assertIn('data-a="foldtog"', APP)
        self.assertIn('class="er-fold', APP)
        self.assertIn('aria-controls="${id}"', APP)
        self.assertIn("foldtog:", APP)
        self.assertIn("foldSet(", APP)
        self.assertIn('["lexend", "Lexend"', fn)
        self.assertIn('["atkinson", "Atkinson Hyperlegible"', fn)
        self.assertIn('["easyread", "Easy read"]', APP)
        self.assertIn('["Easy-read subtitles", "subs",', APP)
        self.assertIn('["easy_read", "Easy-read on / off"]', APP)
        self.assertIn('["Easy-read on / off", "player",', APP)
        self.assertIn("easy_read", settings.PLAYER_KEYS)
        self.assertEqual(settings.PLAYER_KEYS["easy_read"], "")
        self.assertIn('easy_read = { "script-message", "anime-hub-easyread-toggle" }',
                      (ROOT / "mpv" / "player-mouse.lua").read_text(encoding="utf-8"))
        self.assertIn('pick("ppeasy",', APP)
        self.assertIn('pick("ppeasya",', APP)
        self.assertIn("function ppEasyReadClasses(", APP)
        self.assertIn('font-family:"Lexend"', CSS)
        self.assertIn('font-family:"Atkinson Hyperlegible"', CSS)
        self.assertIn(".subprev .sp-line .er-tail{color:color-mix(in srgb,currentColor 86%,#000)}", CSS)
        self.assertIn(".er-sub{", CSS)
        self.assertIn(".er-fold{", CSS)
        self.assertIn(".er-fold.open{", CSS)
        self.assertIn("#pp.er-contrast video::cue{", CSS)
        src = (ROOT / "mpv" / "player-menus.lua").read_text(encoding="utf-8")  # both looks' menus
        self.assertIn('label = "Easy-read"', src)
        self.assertIn('title = "Word starts"', src)
        self.assertIn("anime-hub-easyread", src)
        self.assertIn("user-data/anime-hub/easyread", src)

    @unittest.skipUnless(NODE, "node not installed")
    def test_js_easy_read_collapsible_menu_and_summary(self):
        fold_snip = APP[APP.index("const foldOpen ="):APP.index("/* Something wrong,")]
        cfg_snip = APP[APP.index("const SUB_ER_ANCHORS ="):APP.index("const SUB_ER_TRACKING =") + 120]
        cfg_snip = cfg_snip[:cfg_snip.index("\n", cfg_snip.index("const SUB_ER_TRACKING =")) + 1]
        er_cfg = APP[APP.index("function easyReadCfg("):APP.index("function easyReadWord(")]
        er_rows = APP[APP.index("const ER_DESC ="):APP.index("function subExtraSummary(")]
        out = run_js(f"""
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({{ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }}[c]));
const ico = (k) => `<svg data-i="${{k}}"></svg>`;
const srow = (t, desc, ctl, cls) => `<div class="srow${{cls ? " " + cls : ""}}"><b>${{t}}</b><p>${{desc}}</p>${{ctl}}</div>`;
const pick = (_l, _a, k, _o, cur) => `<select data-k="${{k}}" data-v="${{cur}}"></select>`;
const mpick = (m, k, l, o) => pick(l, "spref", "mpv_" + k, o, m[k]);
const SUB_ONOFF = [["off", "Off"], ["on", "On"]];
const S = {{ folds: {{}}, foldFresh: null }};
const lsSet = () => {{}};
{fold_snip}
{cfg_snip}
{er_cfg}
{er_rows}
const onCfg = {{ sub_easy_read: "on", sub_er_anchors: "bigger", sub_er_dim: "on", sub_er_font: "lexend", sub_er_tracking: "wide", sub_er_contrast: "off" }};
const offHtml = easyReadRows({{ ...onCfg, sub_easy_read: "off" }});
const defaultOnHtml = easyReadRows(onCfg);
S.folds.er = true;
const openHtml = easyReadRows(onCfg);
S.folds.er = false;
const minHtml = easyReadRows(onCfg);
const allOffSummary = easyReadSummary(easyReadCfg({{ sub_easy_read: "on", sub_er_anchors: "off", sub_er_dim: "on", sub_er_font: "keep", sub_er_tracking: "off", sub_er_contrast: "off" }}));
console.log(JSON.stringify({{ offHtml, defaultOnHtml, openHtml, minHtml, allOffSummary }}));
""")
        d = json.loads(out)
        self.assertNotIn("er-tog", d["offHtml"])
        self.assertNotIn("er-fold", d["offHtml"])
        self.assertIn('aria-expanded="false"', d["defaultOnHtml"])
        self.assertIn('data-a="foldtog" data-v="er"', d["openHtml"])
        self.assertIn('aria-expanded="true"', d["openHtml"])
        self.assertIn('class="er-fold open"', d["openHtml"])
        self.assertNotIn("inert", d["openHtml"])
        self.assertIn("Applies live.", d["openHtml"])
        self.assertIn('aria-expanded="false"', d["minHtml"])
        self.assertIn('class="er-fold" id="fold-er" data-fk="er" aria-hidden="true" inert', d["minHtml"])
        self.assertIn("Bigger first letter · Softer tails · Lexend · Wide spacing", d["minHtml"])
        self.assertIn('data-k="mpv_sub_easy_read" data-v="on"', d["minHtml"])
        self.assertEqual(d["allOffSummary"], "All options off")

    @unittest.skipUnless(NODE, "node not installed")
    def test_js_easy_read_html_vtt_and_expandable_render(self):
        snippet = APP[APP.index("const EASY_LETTER ="):APP.index("function subLineStyle(")]
        out = run_js(f"""
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({{ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }}[c]));
{snippet}
const res = {{
  off: easyReadHtml("We'll meet & <go>", "off", true),
  bigger: easyReadHtml("We'll see a Brücke", "bigger", false),
  biggerDim: easyReadHtml("We'll see", "bigger", true),
  bold: easyReadHtml("We'll see I've Brücke", "bold", false),
  bothDim: easyReadHtml("We'll see", "both", true),
  vtt: easyReadVtt("<i>Rock &amp; Roll</i> We'll go", "both", true),
}};
console.log(JSON.stringify(res));
""")
        d = json.loads(out)
        self.assertEqual(d["off"], "We'll meet &amp; &lt;go&gt;")
        self.assertEqual(
            d["bigger"],
            '<span class="er-big">W</span>e\'ll <span class="er-big">s</span>ee a <span class="er-big">B</span>rücke',
        )
        self.assertEqual(
            d["biggerDim"],
            '<span class="er-big">W</span><span class="er-tail">e\'ll</span><span class="er-tail"> </span><span class="er-big">s</span><span class="er-tail">ee</span>',
        )
        self.assertEqual(
            d["bold"],
            '<span class="er-bold">We</span>\'ll <span class="er-bold">se</span>e <span class="er-bold">I</span>\'ve <span class="er-bold">Brü</span>cke',
        )
        self.assertEqual(
            d["bothDim"],
            '<span class="er-both">W</span><span class="er-bold">e</span><span class="er-tail">\'ll</span><span class="er-tail"> </span><span class="er-both">s</span><span class="er-bold">e</span><span class="er-tail">e</span>',
        )
        self.assertEqual(
            d["vtt"],
            '<i><c.er-both>R</c><c.er-bold>o</c><c.er-tail>ck</c> &amp; <c.er-both>R</c><c.er-bold>o</c><c.er-tail>ll</c></i> <c.er-both>W</c><c.er-bold>e</c><c.er-tail>\'ll</c> <c.er-both>g</c><c.er-tail>o</c>',
        )


if __name__ == "__main__":
    unittest.main()
