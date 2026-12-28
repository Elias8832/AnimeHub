"""Settings → Performance → Sharper video (Decision 147): the setting, the flags
for files and online episodes, and mpv/player-sharp.lua, run with a stand-in mpv."""

import shutil
import subprocess
import unittest
from unittest import mock

from tests import support
from tests import test_easy_read  # its hub over HTTP
from animehub import player, prepare, server, settings, streaming

MPV = support.ROOT / "mpv"
LUA = shutil.which("luajit") or shutil.which("lua")
HARNESS = r"""
local path, mode, own = arg[1], arg[2], arg[3]
local free, answer, hook = "9000", nil, nil
local props, seen, said, tick = { ["glsl-shaders"] = {}, deband = false, ["deband-grain"] = 32, hwdec = "auto-safe" }, {}, {}, nil
for x in own:gmatch("[^,]+") do table.insert(props["glsl-shaders"], x) end
local function copy(t) local o = {} for k, v in pairs(t) do o[k] = v end return o end
package.preload["mp.options"] = function() return { read_options = function(o) o.mode = mode end } end
mp = {
    get_property = function(n) return props[n] end,
    set_property = function(n, v) props[n] = v end,
    add_hook = function(_, _, fn) hook = fn end,
    get_property_native = function(n) return type(props[n]) == "table" and copy(props[n]) or props[n] end,
    set_property_native = function(n, v) props[n] = v end,
    observe_property = function(n, _, fn) seen[n] = fn end,
    register_script_message = function(n, fn) said[n] = fn end,
    add_periodic_timer = function(_, fn) tick = fn end,
    command_native = function() return { stdout = free } end,
    command_native_async = function(_, fn) answer = fn end,
}
dofile(path)
local function show(what)
    local out = {}
    for _, p in ipairs(props["glsl-shaders"]) do out[#out + 1] = p:match("Anime4K_(.*)%.glsl$") or p:match("[^/]*$") end
    local now = props["user-data/anime-hub/sharp-now"]
    print(table.concat({ what, table.concat(out, ","), now.no, now.mode, now.drawn .. now.why, tostring(props.deband) .. " " .. props["deband-grain"] }, "|"))
end
local function video(p) props["video-params"] = p seen["video-params"]("video-params", p) end
show("start")
video({ w = 1920, h = 1080, gamma = "bt.1886" }) show("1080p")
table.insert(props["glsl-shaders"], "/x/player-glass.glsl")
said["anime-hub-sharp"]("light") show("light")
video({ w = 1920, h = 1080, gamma = "pq" }) show("hdr")
video({ w = 3840, h = 2160, gamma = "bt.1886" }) show("4k")
video({ w = 1280, h = 720, gamma = "bt.1886" }) show("720p")
props["glsl-shaders"] = { "hand.glsl" }
said["anime-hub-sharp"]("strong") show("strong")
said["anime-hub-sharp"]("off") show("off")
-- A frame at 24 fps has 41.7 ms. One slow look can be anything, two are the card.
local function draws(ms) props["vo-passes"] = { fresh = { { avg = ms * 5e5 }, { avg = ms * 5e5 } } } tick() end
said["anime-hub-sharp"]("max") draws(30) draws(30) draws(30) show("fits")
draws(50) draws(30) draws(50) show("once")
props.pause = true draws(549) draws(549) show("paused") props.pause = false
draws(150) draws(150) show("card")
draws(50) draws(50) show("again")
said["anime-hub-sharp"]("max") show("picked")
draws(549) draws(549) show("weak")
draws(60) draws(60) show("none")
video({ w = 1920, h = 1080, gamma = "bt.1886" }) show("next")
said["anime-hub-sharp"]("light") props.speed = 2 draws(25) draws(25) show("speed")
props.speed, free = 1, "300\n" said["anime-hub-sharp"]("max") show("full")
free = "0\n" said["anime-hub-sharp"]("light") show("nothing left")
"""
LIGHT = "Clamp_Highlights,Restore_CNN_M,Upscale_CNN_x2_M,AutoDownscalePre_x2,AutoDownscalePre_x4,Upscale_CNN_x2_S"
MEDIUM = "Clamp_Highlights,Restore_CNN_M,Upscale_CNN_x2_M,AutoDownscalePre_x2,AutoDownscalePre_x4,Restore_CNN_M,Upscale_CNN_x2_M"
STRONG = "Clamp_Highlights,Restore_CNN_VL,Upscale_CNN_x2_VL,Restore_CNN_M,AutoDownscalePre_x2,AutoDownscalePre_x4,Upscale_CNN_x2_M"
MAX = "Clamp_Highlights,Restore_CNN_UL,Upscale_CNN_x2_UL,AutoDownscalePre_x2,AutoDownscalePre_x4,Restore_CNN_UL,Upscale_CNN_x2_UL"
LEAST = "Clamp_Highlights,Restore_CNN_S,Upscale_CNN_x2_S,AutoDownscalePre_x2,AutoDownscalePre_x4,Upscale_CNN_x2_S"
BAND, OWN = "true 4", "false 32"


class Setting(unittest.TestCase):
    _hub = test_easy_read.EasyReadSettingsAndFlags
    setUpClass, tearDownClass = classmethod(_hub.setUpClass.__func__), classmethod(_hub.tearDownClass.__func__)
    get, post = _hub.get, _hub.post

    def test_off_by_default_and_live_when_picked(self):
        self.addCleanup(settings.set_setting, "mpv_sharp", "off")
        self.assertEqual(self.get("/api/settings")[1]["mpv"]["sharp"], "off")
        with mock.patch.object(player, "_active", {"e": {"sock": "s"}}), mock.patch.object(player, "mpv_ipc") as ipc:
            code, body = self.post({"mpv_sharp": "light"})
        self.assertEqual((code, body["mpv"]["sharp"]), (200, "light"))
        ipc.assert_called_once_with("s", ["script-message", "anime-hub-sharp", "light"])
        self.assertEqual(self.post({"mpv_sharp": "ultra"})[0], 400)
        self.assertIn("mpv_sharp", server.REMOTE_BLOCKED_SETTINGS)

    def test_the_own_shaders_are_named(self):
        self.addCleanup(settings.set_setting, "mpv_sharp", "off")
        for has in (True, False):
            with mock.patch.object(settings.system, "mpv_conf_sets", side_effect=lambda o: has and o == "glsl-shaders"):
                self.assertIs(self.get("/api/settings")[1]["mpv"]["own_shaders"], has)
                self.assertEqual(self.post({"mpv_sharp": "none"})[1]["mpv"]["sharp"], "none" if has else "off", "without any, Off is just Off")

    def test_files_and_online_episodes_start_the_same(self):
        self.addCleanup(settings.set_setting, "mpv_sharp", "off")
        for mode in ("off", "none", "medium", "strong", "max"):
            settings.set_setting("mpv_sharp", mode)
            args = player.sharp_args()
            self.assertEqual(args, [f"--script={MPV / 'player-sharp.lua'}", prepare.SHARP + mode])
            flags = streaming.player_flags("stream:1:1", "sock")
            self.assertIn(args[1], flags)
            self.assertTrue(any(f.startswith("--script=") and f.endswith("player-sharp.lua") for f in flags))


class Crash(unittest.TestCase):
    """mpv crashes when the graphics memory runs out under its shaders."""
    setUpClass, tearDownClass = Setting.__dict__["setUpClass"], Setting.__dict__["tearDownClass"]

    def setUp(self):
        self.addCleanup(setattr, player, "_sharp_rest", 0.0)
        self.addCleanup(settings.set_setting, "mpv_sharp", "off")
        self.addCleanup(streaming._session_notice.update, msg=None, ts=0.0)
        for target, name in ((player, "start_play"), (streaming, "start_stream"), (player, "save_position"), (player, "_record_session_error")):
            p = mock.patch.object(target, name, return_value={"ok": True})
            setattr(self, name, p.start())
            self.addCleanup(p.stop)

    def dies(self, ep="1", rc=-11):
        player._handle_premature_exit(ep, 300.0, 1400.0, rc, True, None, version=1)

    def test_it_comes_back_without_shaders_once(self):
        settings.set_setting("mpv_sharp", "max")
        self.dies()
        self.start_play.assert_called_once_with("1", 1)
        self.save_position.assert_called_once_with("1", 300.0, 1400.0)
        self._record_session_error.assert_not_called()
        self.assertIn("graphics memory", streaming._session_notice["msg"])
        self.assertEqual(player.sharp_args()[1:], [prepare.SHARP + "none"], "the user's own are out, too")
        self.assertFalse(player._reopen_plain("1", 1.0, 2.0, 1, None))
        self.dies()  # without them, too: something else is wrong
        self.start_play.assert_called_once()
        self._record_session_error.assert_called_once()
        player.sync_sharp()  # a new pick
        self.assertEqual(player.sharp_args()[1:], [prepare.SHARP + "max"])

    def test_online_the_same_and_only_with_the_vpn(self):
        settings.set_setting("mpv_sharp", "light")
        with mock.patch.object(settings, "site_ok", return_value=False):
            self.dies("stream:1:1", 139)
        self.start_stream.assert_not_called()
        with mock.patch.object(settings, "site_ok", return_value=True):
            self.dies("stream:1:1", 139)
        self.start_stream.assert_called_once_with("stream:1:1", cold=True, start=300.0)

    def test_nothing_reopens_when_it_was_no_crash_or_no_shaders(self):
        with mock.patch.object(player.system, "mpv_conf_sets", return_value=False):
            self.dies()
        settings.set_setting("mpv_sharp", "max")
        for rc in (-15, -9, 1, 2, 143, 0xC000013A):
            self.dies(rc=rc)
        self.start_play.assert_not_called()
        for rc in (-6, 139, 0xC0000005):
            self.assertTrue(player._crashed(rc), rc)


class Shaders(unittest.TestCase):
    def test_they_run_on_opengl(self):
        """quick-start.lua keeps the fast start only for shaders OpenGL can run: all but Max's."""
        names = {f"Anime4K_{n}.glsl" for n in ",".join((LIGHT, MEDIUM, STRONG, MAX, LEAST)).split(",")}
        self.assertEqual({p.name for p in (MPV / "shaders").glob("*.glsl")}, names)
        self.assertIn("MIT License", (MPV / "shaders" / "LICENSE-anime4k.txt").read_text(encoding="utf-8"))
        for name in names:
            if "_UL" in name:
                continue
            binds = 0
            for line in (MPV / "shaders" / name).read_text(encoding="utf-8").splitlines():
                self.assertFalse(line.startswith(("//!COMPUTE", "//!BUFFER", "//!TEXTURE")), name)
                binds = 0 if line.startswith(("//!DESC", "//!HOOK")) else binds + line.startswith("//!BIND")
                self.assertLess(binds, 16, name)

    def run_script(self, mode, own=""):
        r = subprocess.run([LUA, "-", str(MPV / "player-sharp.lua"), mode, own], input=HARNESS, capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stderr)
        return dict((x.split("|")[0], x.split("|")[1:]) for x in r.stdout.splitlines())

    @unittest.skipUnless(LUA, "needs luajit or lua on PATH")
    def test_the_script_puts_them_in_and_takes_them_out(self):
        run = self.run_script
        def shaders(x):
            return got[x][:2]
        got = run("strong", "mine.glsl")
        self.assertEqual(shaders("start"), [STRONG, ""])
        self.assertEqual(shaders("1080p"), [STRONG, ""])
        self.assertEqual(shaders("light"), [LIGHT + ",player-glass.glsl", ""], "the menus' glass stays")
        self.assertEqual(shaders("hdr"), ["mine.glsl,player-glass.glsl", "HDR"])
        self.assertEqual(shaders("4k"), ["mine.glsl,player-glass.glsl", "above 1080p"])
        self.assertEqual(shaders("720p"), [LIGHT + ",player-glass.glsl", ""])
        self.assertEqual(shaders("strong"), [STRONG, ""])
        self.assertEqual(shaders("off"), ["hand.glsl", ""], "a list picked by hand is what off goes back to")
        self.assertEqual([got[x][4] for x in ("start", "light", "strong", "off")], [BAND, OWN, BAND, OWN], "the user's own deband comes back")
        self.assertEqual(run("off", "mine.glsl")["1080p"], ["mine.glsl", "", "off", "off", OWN], "off touches nothing")

    @unittest.skipUnless(LUA, "needs luajit or lua on PATH")
    def test_none_takes_the_own_ones_out_too(self):
        got = self.run_script("none", "mine.glsl")
        self.assertEqual([got["start"], got["1080p"]], [["", "", "none", "none", OWN]] * 2)
        self.assertEqual(self.run_script("none", "")["1080p"], ["", "", "off", "off", OWN], "none of their own: that's Off")
        code = HARNESS[:HARNESS.index('show("start")')] + """
video({ w = 1920, h = 1080, gamma = "bt.1886" }) said["anime-hub-sharp"]("max")
table.insert(props["glsl-shaders"], "/x/player-glass.glsl")
free = "0" said["anime-hub-sharp"]("none") show("picked")
video({ w = 3840, h = 2160, gamma = "pq" }) show("hdr")
said["anime-hub-sharp"]("off") show("back")"""
        r = subprocess.run([LUA, "-", str(MPV / "player-sharp.lua"), "off", "mine.glsl"], input=code, capture_output=True, text=True, timeout=15)
        self.assertEqual([x.split("|")[1:5] for x in r.stdout.splitlines()], [
            ["player-glass.glsl", "", "none", "none"], ["player-glass.glsl", "HDR", "none", "none"], ["mine.glsl,player-glass.glsl", "HDR", "off", "off"]], r.stderr)

    @unittest.skipUnless(LUA, "needs luajit or lua on PATH")
    def test_no_room_when_it_starts(self):
        """mpv crashes when the graphics memory runs out, so a level needs room first."""
        starts = HARNESS[:HARNESS.index('show("start")')]
        for mb, want in ((9000, MAX), (2700, MAX), (2200, STRONG), (1600, MEDIUM), (1400, LIGHT), (1200, LEAST), (900, "")):
            code = starts + 'answer(true, { stdout = "%d" }) show("now")' % mb
            r = subprocess.run([LUA, "-", str(MPV / "player-sharp.lua"), "max", ""], input=code, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.stdout.split("|")[1:2], [want], (mb, r.stderr))
        # The user's own list out of mpv.conf crashes it just the same.
        mine = "/x/Anime4K_Restore_CNN_UL_2.glsl"
        for mb, want in ((9000, ["Restore_CNN_UL_2", "", "off", "off"]), (1600, [MEDIUM, "", "off", "mediummemory"])):
            code = starts + 'answer(true, { stdout = "%d" }) show("now")' % mb
            r = subprocess.run([LUA, "-", str(MPV / "player-sharp.lua"), "off", mine], input=code, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.stdout.split("|")[1:5], want, (mb, r.stderr))

    @unittest.skipUnless(LUA, "needs luajit or lua on PATH")
    def test_a_swap_without_room_opens_the_window_anew(self):
        """Both lists are there for a moment: that crashed mpv, too."""
        starts = HARNESS[:HARNESS.index('show("start")')]
        pick = 'said["anime-hub-sharp"]("%s") show("now") print(props.vo)'
        for vo, mb, to, want in (("gpu-next", 9000, "max", "gpu-next"), ("gpu-next", 1300, "max", "gpu-next,gpu"), ("gpu-next,gpu", 1300, "max", "gpu-next"),
                                 ("gpu", 1300, "max", "gpu,gpu-next"), ("null", 1300, "max", "null"), ("gpu-next", 1300, "strong", "gpu-next")):
            code = starts + f'props.vo = "{vo}" answer(true, {{ stdout = "9000" }}) free = "{mb}" ' + pick % to
            r = subprocess.run([LUA, "-", str(MPV / "player-sharp.lua"), "strong", ""], input=code, capture_output=True, text=True, timeout=15)
            now, after = r.stdout.splitlines()
            self.assertEqual((now.split("|")[1], after), (MAX if to == "max" else STRONG, want), (vo, mb, to, r.stderr))

    @unittest.skipUnless(LUA, "needs luajit or lua on PATH")
    def test_the_processor_decodes_when_that_makes_the_room(self):
        starts = HARNESS[:HARNESS.index('show("start")')]
        for mb, tall, want in ((9000, 1080, "auto-safe"), (2700, 1080, "no"), (2700, 2160, "auto-safe")):
            for order in ("answer(true, a) hook()", "hook() answer(true, a)"):
                code = starts + f"""local a = {{ stdout = "{mb}" }}
props["track-list"] = {{ {{ type = "video", ["demux-h"] = {tall} }} }} {order} print(props.hwdec)
props["track-list"][1]["demux-h"] = 2160 hook() print(props.hwdec)"""
                r = subprocess.run([LUA, "-", str(MPV / "player-sharp.lua"), "max", ""], input=code, capture_output=True, text=True, timeout=15)
                self.assertEqual(r.stdout.split(), [want, "auto-safe"], (mb, tall, order, r.stderr))

    @unittest.skipUnless(LUA, "needs luajit or lua on PATH")
    def test_a_level_too_heavy_for_the_card_steps_down(self):
        got = self.run_script("off", "mine.glsl")
        for same in ("fits", "once", "paused", "picked"):
            self.assertEqual(got[same], [MAX, "", "max", "max", BAND], same)
        self.assertEqual(got["card"], [MEDIUM, "", "max", "mediumslow", BAND], "Strong would take 72 ms: straight to Medium; the pick stays Max")
        self.assertEqual(got["again"], [LIGHT, "", "max", "lightslow", OWN])
        self.assertEqual(got["weak"], [LEAST, "", "max", "lightslow", OWN])
        self.assertEqual(got["none"], ["", "", "max", "noneslow", OWN], "nothing fits: no shaders, the user's own could be heavier still")
        self.assertEqual(got["next"], got["none"], "it stays that way in this window")
        self.assertEqual(got["full"], [STRONG, "", "max", "strongmemory", BAND], "a game has the rest: what the window gives back is enough for Strong")
        self.assertEqual(got["nothing left"], [LIGHT, "", "light", "light", OWN], "what the window has already is enough for it")
        self.assertEqual(got["speed"], [LEAST, "", "light", "lightslow", OWN], "twice the speed, half the time")


if __name__ == "__main__":
    unittest.main()
