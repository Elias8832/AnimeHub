"""Tests for "Restyle, keep signs" (mpv/sub-restyle.lua): dialogue in styled
subtitles gets the hub's look, signs and songs keep their own."""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests import support  # noqa: F401
from animehub import database, player, settings, streaming
from animehub.config import config

ROOT = Path(__file__).resolve().parent.parent
MPV = shutil.which("mpv")
FFMPEG = shutil.which("ffmpeg")
# The hub's presets use names mpv 0.37 (Ubuntu 24.04) doesn't know yet.
OPTIONS = subprocess.run([MPV, "--list-options"], capture_output=True, text=True, timeout=30).stdout if MPV else ""
NEW_ENOUGH = all(f" --{o} " in OPTIONS for o in ("sub-outline-size", "sub-ass-style-overrides"))
STYLE = "Style: {},{},{},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,2,20,20,24,1\n"


def ass(*styles, res="PlayResX: 1920\nPlayResY: 1080\n", text="Hello"):
    return ("[Script Info]\nScriptType: v4.00+\n" + res + "\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
            "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
            "MarginR, MarginV, Encoding\n" + "".join(STYLE.format(*s) for s in styles)
            + "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            + f"Dialogue: 0,0:00:00.00,0:00:09.00,{styles[0][0]},,0,0,0,,{text}\n")


class RestyleFlags(unittest.TestCase):
    def setUp(self):
        config.DATA.mkdir(parents=True, exist_ok=True)
        database.init_db()
        self.addCleanup(settings.set_setting, "mpv_sub_styled", "own")

    def test_script_comes_with_the_setting_for_files_and_streams(self):
        for mode in ("own", "keep", "scale", "style", "override", "strip"):
            settings.set_setting("mpv_sub_styled", mode)
            for flags in (player.restyle_args(), streaming.player_flags("stream:1:1", "/tmp/test.sock")):
                with self.subTest(mode=mode):
                    self.assertEqual(any("sub-restyle.lua" in f for f in flags), mode == "style")


@unittest.skipUnless(NEW_ENOUGH, "mpv not installed, or too old")
class RestyleInMpv(unittest.TestCase):
    def run_mpv(self, source, *flags, steps="", name="s.ass"):
        """The overrides, override mode and current line mpv ends up with."""
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            sub, out, probe = d / name, d / "out.json", d / "probe.lua"
            sub.write_text(source, encoding="utf-8")
            probe.write_text(f"""
local utils = require("mp.utils")
mp.add_timeout(0.4, function()
    {steps}
    mp.add_timeout(0.4, function()
        local f = io.open({out.as_posix()!r}, "w")
        f:write(utils.format_json({{
            list = mp.get_property_native("sub-ass-style-overrides"),
            mode = mp.get_property("sub-ass-override"), text = mp.get_property("sub-text") }}))
        f:close()
        mp.command("quit")
    end)
end)
""", encoding="utf-8")
            r = subprocess.run([MPV, "--no-config", "--vo=null", "--ao=null", "--sub-ass-override=yes",
                                "--sub-font=Lexend", "--sub-font-size=40", "--sub-bold=yes", "--sub-color=#FFE64D",
                                "--sub-outline-size=2", "--sub-back-color=#80000000", f"--sub-file={sub}",
                                f"--script={ROOT / 'mpv' / 'sub-restyle.lua'}", f"--script={probe}", *flags,
                                "av://lavfi:color=c=black:s=320x180:d=9"], capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            return json.loads(out.read_text(encoding="utf-8"))

    @staticmethod
    def restyled(got):
        return {o.split(".", 1)[0] for o in got["list"] if ".FontName=" in o}

    def test_look_goes_on_dialogue_only(self):
        got = self.run_mpv(ass(("Default", "Arial", 70), ("Sign", "Georgia", 60), ("OP Romaji", "Arial", 70)))
        self.assertEqual(got["mode"], "yes")
        self.assertEqual(got["text"], "Hello")
        self.assertEqual(got["list"], [
            "Default.Bold=1", "Default.FontName=Lexend", "Default.FontSize=60.00",  # 40 at 720 lines → 60 at 1080
            "Default.PrimaryColour=&H004DE6FF", "Default.OutlineColour=&H00000000", "Default.BackColour=&H7F000000",
            "Default.BorderStyle=1", "Default.Outline=3.00", "Default.Shadow=0.00", "Default.Blur=0.00"])

    def test_which_styles_count_as_dialogue(self):
        for styles, want in (
            ((("Main", "Open Sans", 72), ("Italics", "Open Sans", 72), ("Top", "Open Sans", 72),
              ("Show_Title", "Open Sans", 72), ("ED-English", "Open Sans", 72)), {"Main", "Italics", "Top"}),
            # Names that say nothing: by the main style's font and size.
            ((("Default", "Arial", 70), ("Alice", "Arial", 64), ("Blackboard", "Chalk", 70), ("Phone", "Arial", 30)),
             {"Default", "Alice"}),
            ((("Subtitle", "Trebuchet", 24), ("Caption", "Trebuchet", 24), ("Song", "Trebuchet", 24)), {"Subtitle"}),
            # "op" and "ed" only as words of their own.
            ((("People", "Arial", 50), ("Fred", "Arial", 50), ("Signs", "Arial", 50)), {"People", "Fred"}),
        ):
            with self.subTest(styles=[s[0] for s in styles]):
                self.assertEqual(self.restyled(self.run_mpv(ass(*styles))), want)

    def test_only_dialogue_styles_use_force_so_placed_signs_stay(self):
        got = self.run_mpv(ass(("Default", "Arial", 70), ("Italics", "Arial", 70)))
        self.assertEqual((got["mode"], got["list"]), ("force", ["Default.Bold=1", "Italics.Bold=1"]))

    def test_plain_tracks_and_sign_only_files_are_left_alone(self):
        srt = "1\n00:00:00,000 --> 00:00:09,000\nHello\n"
        for source, name in ((srt, "s.srt"), (ass(("Signs", "Arial", 70)), "s.ass")):
            with self.subTest(name=name):
                got = self.run_mpv(source, name=name)
                self.assertEqual((got["mode"], got["list"], got["text"]), ("yes", [], "Hello"))

    def test_own_overrides_stay_and_a_new_look_applies_live(self):
        got = self.run_mpv(ass(("Default", "Arial", 70), ("Sign", "Arial", 60), res=""),
                           "--sub-ass-style-overrides=Kerning=yes", steps='mp.set_property_number("sub-font-size", 50)')
        self.assertEqual(got["list"][0], "Kerning=yes")
        self.assertIn("Default.FontSize=20.00", got["list"])  # no PlayRes: libass's 288 lines

    @unittest.skipUnless(FFMPEG, "ffmpeg not installed")
    def test_switching_embedded_tracks_keeps_the_current_line(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "a.ass").write_text(ass(("Default", "Arial", 70), ("Sign", "Arial", 60), text="One"), encoding="utf-8")
            (d / "b.ass").write_text(ass(("Main", "Arial", 70), ("Song", "Arial", 60), text="Two"), encoding="utf-8")
            video = d / "v.mkv"
            subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=320x180:d=9", "-i", d / "a.ass",
                            "-i", d / "b.ass", "-map", "0", "-map", "1", "-map", "2", "-c:s", "ass", video],
                           check=True, timeout=30)
            for steps, style, text in (("", "Default", "One"), ('mp.set_property("sid", 2)', "Main", "Two")):
                with self.subTest(text=text):
                    # The mkv goes first; the helper's own sub file is not picked.
                    got = self.run_mpv(ass(("Default", "Arial", 70)), str(video), "--sid=1", "--length=5", steps=steps)
                    self.assertEqual((self.restyled(got), got["text"]), ({style}, text))


if __name__ == "__main__":
    unittest.main()
