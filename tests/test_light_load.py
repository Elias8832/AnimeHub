"""The second speed pass (2026-11-12): nothing looks different, less is sent
and less is drawn. The page's own files travel gzipped and stay in the
browser until they change; answers say HTTP/1.1, so a browser asks "has this
changed?" at all (Chrome never did of a 1.0 server); day-cached files answer
that with a bodiless 304; an idle page comes to rest (no shimmer
that nobody can see). The page side is pinned as source."""

import gzip
import re
import shutil
import unittest
import unittest.mock

from tests import support
from tests.test_speed import Isolated, ServerMixin
from tests.test_web import APP, CSS, HTML, run_js
from animehub import server, sync

WEB = support.ROOT / "web"
GZ = {"Accept-Encoding": "gzip, deflate, br"}


class PageFiles(Isolated, ServerMixin):
    def setUp(self):
        super().setUp()
        self.serve()

    def test_the_big_files_travel_gzipped(self):
        for name in ("app.js", "style.css"):
            raw = (WEB / name).read_bytes()
            code, headers, body = self.get("/" + name, GZ)
            self.assertEqual((code, headers["Content-Encoding"]), (200, "gzip"))
            self.assertEqual(gzip.decompress(body), raw)
            self.assertLess(len(body), len(raw) / 2)
            self.assertIn("Accept-Encoding", headers["Vary"])

    def test_a_browser_without_gzip_gets_the_file_as_it_is(self):
        code, headers, body = self.get("/app.js")
        self.assertEqual((code, body), (200, (WEB / "app.js").read_bytes()))
        self.assertNotIn("Content-Encoding", headers)

    def test_the_stamped_link_is_kept_for_good(self):
        """index.html's ?v= is the content's code (Decision 72): that link
        can never mean another file, so the browser keeps it."""
        code = server.asset_code((WEB / "app.js").read_bytes())
        self.assertIn(f"/app.js?v={code}", server.index_html().decode())
        self.assertEqual(self.get(f"/app.js?v={code}", GZ)[1]["Cache-Control"], "max-age=31536000, immutable")

    def test_any_other_link_asks_each_time(self):
        for path in ("/app.js", "/app.js?v=0000000000", "/style.css?v=auto", "/", "/sw.js"):
            self.assertEqual(self.get(path, GZ)[1]["Cache-Control"], "no-cache", path)

    def test_an_unchanged_file_is_a_304(self):
        for path in ("/app.js", "/style.css", "/", "/sw.js"):
            for accept in (GZ, {}):
                tag = self.get(path, accept)[1]["ETag"]
                code, headers, body = self.get(path, {**accept, "If-None-Match": tag})
                self.assertEqual((code, body, headers["ETag"]), (304, b"", tag), path)

    def test_a_changed_file_is_sent_again(self):
        tag = self.get("/app.js", GZ)[1]["ETag"]
        real = server.system.read_bytes
        with unittest.mock.patch.object(server.system, "read_bytes", side_effect=lambda p: real(p) + b"\n/* changed */"):
            code, headers, body = self.get("/app.js", {**GZ, "If-None-Match": tag})
        self.assertEqual(code, 200)
        self.assertNotEqual(headers["ETag"], tag)
        self.assertTrue(gzip.decompress(body).endswith(b"/* changed */"))

    def test_the_page_still_carries_its_stamps_when_gzipped(self):
        code, headers, body = self.get("/", GZ)
        self.assertEqual(gzip.decompress(body), server.index_html())

    def test_packed_copies_dont_pile_up(self):
        for n in range(30):
            server.packed("code%d" % n, b"x" * 2000)
        self.assertLessEqual(len(server._packed), 8)


class Http11(Isolated, ServerMixin):
    def setUp(self):
        super().setUp()
        self.serve()

    def raw(self, path):
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{server.config.PORT}\r\n\r\n".encode())
            data = b""
            while True:  # the server must end the answer itself: it closes
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        return data

    def test_answers_say_1_1_and_close(self):
        """Chrome takes an ETag only from an HTTP/1.1 answer. Each answer
        still closes its connection, so nothing waits on a kept-open one."""
        for path in ("/api/now", "/app.js", "/nope"):
            head = self.raw(path).split(b"\r\n\r\n", 1)[0].decode()
            self.assertTrue(head.startswith("HTTP/1.1 "), head[:40])
            self.assertIn("Connection: close", head)

    def test_the_phone_listener_too(self):
        self.assertEqual(server.RemoteHandler.protocol_version, "HTTP/1.1")


class DayCachedFiles(Isolated, ServerMixin):
    def setUp(self):
        super().setUp()
        self.serve()

    def test_a_font_is_a_304_after_its_day(self):
        code, headers, body = self.get("/fonts/hanken-grotesk-latin.woff2")
        self.assertEqual((code, headers["Cache-Control"]), (200, "max-age=86400"))
        self.assertEqual(body, (WEB / "fonts" / "hanken-grotesk-latin.woff2").read_bytes())
        again = self.get("/fonts/hanken-grotesk-latin.woff2", {"If-None-Match": headers["ETag"]})
        self.assertEqual((again[0], again[2], again[1]["Cache-Control"]), (304, b"", "max-age=86400"))

    def test_a_missing_one_is_still_a_404(self):
        self.assertEqual(self.get("/fonts/nope.woff2")[0], 404)
        self.assertEqual(self.get("/epimg/nope.jpg")[0], 404)


class EmptyQueue(Isolated):
    def test_nothing_queued_looks_nothing_up(self):
        with unittest.mock.patch.object(sync.anilist, "anilist_cache_stale") as cache:
            self.assertEqual(sync.outbox_items(), [])
        cache.assert_not_called()


class PagePins(unittest.TestCase):
    def test_the_library_is_asked_for_before_the_script(self):
        self.assertLess(HTML.index('window.libEarly=fetch("/api/library")'), HTML.index('src="/app.js?v=auto"'))
        self.assertIn("const early = window.libEarly;", APP)
        self.assertIn("window.libEarly = null;", APP)  # used once: later fetches ask the hub again

    def test_a_poster_off_the_screen_holds_its_shimmer(self):
        self.assertIn(".poster.shoff{animation-play-state:paused!important}", CSS)
        self.assertIn('e.animationName === "shimmer" && e.target.classList?.contains("poster")) shimIO.observe(e.target)', APP)
        self.assertIn('el.classList.toggle("shoff", !en.isIntersecting);', APP)
        self.assertIn('"shoff"', APP.split("const LIVE_CLASSES", 1)[1].split("\n", 1)[0])  # an in-place update keeps it
        # a loaded (or failed) picture drops the mark at once
        self.assertIn('t.parentElement.classList.remove("shoff");', APP)
        self.assertIn('t.parentElement.classList.remove("hasimg", "shoff");', APP)

    def test_the_art_holds_still(self):
        """The sharp art used to drift: the whole window was drawn again for as
        long as a show page was open. Its own layer keeps scrolling cheap."""
        art = re.search(r"^\.cv-art\{[^}]*\}", CSS, re.M)[0]
        self.assertNotIn("animation", art)
        self.assertIn("will-change:transform", art)
        self.assertNotIn("@keyframes drift", CSS)

    def test_strips_are_measured_together(self):
        body = APP.split("function strips(root = $(\"#app\")) {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("for (const mark of marks) mark();", body)
        self.assertEqual(body.count("marks.push(read());"), 2)

    def test_no_card_is_measured_while_no_key_picked_one(self):
        body = APP.split("function applyFocus() {", 1)[1]
        self.assertLess(body.index("if (fIdx < 0) return;"), body.index("focusables()"))


class TabSwitch(unittest.TestCase):
    """What a tab switch on a phone no longer does twice, or at all (TODO 224)."""

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_an_episode_is_found_without_walking_the_library_each_time(self):
        out = run_js("""
          const show = (id, eps) => ({ id, seasons: [{ episodes: eps.map((e) => ({ id: e })) }] });
          const a = { shows: [show("s1", ["e1", "e2"]), show("s2", ["e3", "e2"])], streams: [show("aid:9", ["stream:1"])] };
          S.data = a;
          const one = findEpContext("e2"), again = findEpContext("e2");
          const r = { first: one.s.id, same: one.ep === a.shows[0].seasons[0].episodes[1], fresh: one !== again,
                      stream: findEpContext("stream:1").s.id, miss: findEpContext("nope") };
          a.shows.push(show("s3", ["e9"]));            // a show added in place is seen
          r.added = findEpContext("e9")?.s.id;
          S.data = { shows: [show("s4", ["e1"])] };    // the next library answer replaces everything
          r.next = [findEpContext("e1").s.id, findEpContext("e3")];
          S.data = null;
          r.none = findEpContext("e1");
          return r;
        """)
        self.assertEqual(out, {"first": "s1", "same": True, "fresh": True, "stream": "aid:9", "miss": None,
                               "added": "s3", "next": ["s4", None], "none": None})

    def test_the_whole_page_restyles_before_it_is_measured(self):
        body = APP.split("function render(inPlace = false) {", 1)[1].split("\n}\n", 1)[0]
        marks = body.index("ambient(); pageMarks();")
        self.assertLess(body.index("app.innerHTML = html;"), marks)
        for measures in ("lazyBg();", '$$("#app [data-glide]").forEach(glide);', "strips();", "paintWall("):
            self.assertLess(marks, body.index(measures), measures)
        self.assertEqual(body.count("ambient()"), 1)

    def test_the_accent_on_a_touch_screen_asks_for_no_style(self):
        body = APP.split("function ambFade(to) {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('const from = !to || lean.on || reduceMotion() || mq("(pointer:coarse)") ? "" : getComputedStyle(root).getPropertyValue("--amb").trim();', body)
        self.assertEqual(body.count("getComputedStyle"), 1)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_a_slow_accent_fade_ends_early_and_marks_a_weak_pc(self):
        code = APP[APP.index("const LEAN_MS = "):APP.index("/* AniList's colour first (works in every browser)")] \
            + APP[APP.index("let ambStep = 0;"):APP.index("/* The phone's status bar (theme-color)")]
        out = run_js("""
          let clock = 0, cost = 0, tick = null, reads = 0;
          const set = [];
          const performance = { now: () => clock };
          const document = { documentElement: { classList: { add: () => {} },
            style: { setProperty: (k, v) => set.push(v), removeProperty: () => {} } } };
          const getComputedStyle = () => { reads++; clock += cost; return { getPropertyValue: () => "red" }; };
          const reduceMotion = () => false, mq = () => false;
          const setInterval = (f) => { tick = f; return 1; }, clearInterval = () => { tick = null; };
          """ + code + """
          const fade = () => { set.length = 0; ambFade("blue"); while (tick) tick(); return set.length; };
          const r = {};
          cost = 5; r.fast = [fade(), fade()];
          cost = 90; r.hiccup = fade(); cost = 5; r.after = [fade(), lean.on];
          cost = 90; r.slow = [fade(), fade(), fade()]; r.first = [lean.tier, lean.on];
          r.still = [fade(), fade(), fade()]; r.marked = [lean.tier, lean.on];
          reads = 0; r.weak = [fade(), reads];
          return r;
        """)
        self.assertEqual(out, {"fast": [5, 5], "hiccup": 2, "after": [5, False],
                               "slow": [2, 2, 2], "first": [1, False],   # Balanced comes first
                               "still": [2, 2, 2], "marked": [2, True], "weak": [1, 0]})

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_choppy_scrolling_marks_a_weak_pc(self):
        code = APP[APP.index("const LEAN_MS = "):APP.index("/* AniList's colour first (works in every browser)")]
        out = run_js("""
          let clock = 0, next = null; const marks = [];
          const performance = { now: () => clock };
          const document = { documentElement: { classList: { add: (c) => marks.push(c) } } };
          const requestAnimationFrame = (f) => { next = f; return 1; };
          """ + code + """
          const scroll = (times) => { scrollPace(); for (const ms of times) { clock += ms; const f = next; next = null; if (!f) return; f(clock); scrollPace(); } };
          const rest = () => { clock += 1000; const f = next; next = null; if (f) f(clock); };
          const r = {};
          scroll(Array(200).fill(17)); r.fast = [lean.on, !!next];
          rest(); r.asleep = !next;                       // nothing runs once the page stands still
          scroll([17, 90, 60, 17, 80, 17, 70]); rest(); r.hiccup = lean.on;
          scroll(Array(40).fill(17)); rest();
          scroll(Array(20).fill(50)); r.slow = [lean.on, marks];
          next = null; scrollPace(); r.done = !next;      // known: no more timing
          return r;
        """)
        self.assertEqual(out, {"fast": [False, True], "asleep": True, "hiccup": False,
                               "slow": [True, ["lean"]], "done": True})
        # the picture is there at once, with no fade to run
        self.assertIn(":root.lean .poster img:not(.ready){opacity:1;transform:none;visibility:hidden}", CSS)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_software_gpu_marks_lean_at_startup(self):
        code = APP[APP.index("const SOFT_GPU = "):APP.index("/* Resolved graphics-performance")]
        out = run_js("""
          let renderer = null, hasGl = true, lost = 0;
          const navigator = { userAgent: "Mozilla/5.0 Chrome/146.0 Safari/537.36" };
          const document = {
            createElement: () => ({
              getContext: () => !hasGl ? null : ({
                RENDERER: 1,
                getExtension: (n) => n === "WEBGL_debug_renderer_info" ? { UNMASKED_RENDERER_WEBGL: 2 } : { loseContext: () => lost++ },
                getParameter: (p) => p === 2 ? renderer : "WebKit WebGL",
              }),
            }),
          };
          """ + code + """
          const check = (r, gl = true) => { renderer = r; hasGl = gl; return detectSoftGpu(); };
          return {
            swiftshader: check("ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero) (0x0000C0DE)), SwiftShader driver)"),
            warp: check("ANGLE (Microsoft, Microsoft Basic Render Driver Direct3D11 vs_5_0 ps_5_0)"),
            llvmpipe: check("llvmpipe (LLVM 19.1.0, 256 bits)"),
            nogl: check("", false),
            rtx: check("ANGLE (NVIDIA, NVIDIA GeForce RTX 4070 Ti SUPER Direct3D11)"),
            igpu: check("ANGLE (AMD, AMD Radeon 610M Graphics)"),
            privacy: check(""),
            librewolf: (navigator.userAgent = "Mozilla/5.0 Gecko/20100101 Firefox/146.0", check("", false)),
            lost,
          };
        """)
        self.assertEqual(out, {
            "swiftshader": True, "warp": True, "llvmpipe": True, "nogl": True,
            "rtx": False, "igpu": False, "privacy": False, "librewolf": False, "lost": 6,
        })
        self.assertIn('if (!lean.on && !mq("(pointer:coarse)") && detectSoftGpu()) { lean.gpu = softGpuName; goLean("gpu"); }', APP)

    def test_lean_mode_disables_heavy_compositor_effects(self):
        self.assertIn(":root[data-p-glass=off],:root.lean{--glass:rgba(24,25,32,.95);--glass-h:rgba(38,40,49,.97);--glass-pop:#1b1c23}", CSS)
        self.assertIn(":root[data-p-glass=off] *,:root[data-p-glass=off] *::before,:root[data-p-glass=off] *::after{-webkit-backdrop-filter:none!important;backdrop-filter:none!important}", CSS)
        self.assertIn(":root[data-p-blur=off] .cv-grain,:root[data-p-blur=off] .cv-blur{display:none!important}", CSS)
        self.assertIn(":root[data-p-blur=off] body:not(.pg-fr):not(.pg-show) #canvas{display:none!important}", CSS)
        self.assertIn(":root[data-p-blur=off]:not([data-art=off]) body:not(.pg-fr):not(.pg-show){background-image:radial-gradient(", CSS)
        self.assertIn(":root[data-p-hover=off] .poster img{transition:none;transform:none}", CSS)
        self.assertIn(":root[data-p-anim=off] .lnav,:root[data-p-anim=off] .home2.wide .hstrip,:root[data-p-anim=off] .sp2 .eps.strip{-webkit-mask:none;mask:none}", CSS)

    @unittest.skipUnless(shutil.which("node"), "node not installed")

    def test_without_frosted_glass_menus_are_solid(self):
        """Fast mode takes the blur away: a see-through menu then shows the page through its text.
        Every surface's glass-off colour is solid and outranks each rule that gives it another one."""
        def spec(sel):  # (ids, classes, elements); :is()/:not() count as their strongest part, :where() as nothing
            total = [0, 0, 0]
            def group(m):
                if m[1] != "where":
                    for i, n in enumerate(max(spec(x) for x in split(m[2]))): total[i] += n
                return ""
            sel = re.sub(r"::[\w-]+", " x", sel)
            while re.search(r":(is|not|where|has)\(", sel):
                sel = re.sub(r":(is|not|where|has)\(((?:[^()]|\([^()]*\))*)\)", group, sel, count=1)
            total[0] += len(re.findall(r"#[\w-]+", sel))
            total[1] += len(re.findall(r"\.[\w-]+|\[[^\]]*\]|(?<!:):[\w-]+", sel))
            total[2] += len(re.findall(r"(?:^|[\s>+~])[a-z]\w*", re.sub(r"\[[^\]]*\]", "", sel)))
            return tuple(total)
        split = lambda s: [x.strip() for x in re.split(r",(?![^(]*\))", s) if x.strip()]
        css = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
        rules = [(sel, body) for sels, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css) for sel in split(sels)]
        paints = lambda body: re.search(r"(?:^|;)\s*background(?:-color)?:([^;]+)", body)
        for surface in ("#cm", "#ddm", "#keys", "#selbar", "#tside", ".pop", ".subpop", ".cal", ".rbar"):
            ends = re.compile(re.escape(surface) + r"(?![\w-])[^\s>+~]*$")  # the surface itself, not what's in it
            off = [(spec(s), paints(b)[1]) for s, b in rules if s.startswith(":root[data-p-glass=off]") and paints(b)
                   and (ends.search(s) or surface in split(s[s.find(":is(") + 4:-1]))]
            self.assertTrue(off, surface)
            best, colour = max(off)
            self.assertRegex(colour, r"^#[0-9a-f]{6}$", surface)
            for sel, body in rules:
                if ends.search(sel) and "::" not in sel and not re.search(r":(before|after)$", sel) and "data-p-glass" not in sel and paints(body):
                    self.assertGreater(best, spec(sel), f"{sel} shows through without frosted glass")

    def test_performance_settings_presets_and_overrides(self):
        """Settings -> Performance presets sync the four On/Off effect rows,
        Auto steps Quality -> Balanced -> Fast on stutter (or straight to Fast
        on software GPUs), and flipping one effect sets Custom or the matching preset."""
        looks = re.search(r"const LOOKS = .*", APP).group(0)
        perf_code = APP[APP.index("const PERF_KEYS = "):APP.index("if (!lean.on && !mq(")]
        out = run_js(looks + """
          const store = {};
          const lsGet = (k, d) => (k in store ? store[k] : d);
          const lsSet = (k, v) => { store[k] = v; };
          const lookGet = (k) => { let v = lsGet(k, LOOKS[k][0]); if (k === "perf" && v === "full") v = "quality"; return LOOKS[k].includes(v) ? v : LOOKS[k][0]; };
          const esc = (s) => String(s ?? "");
          const lean = { on: false, slow: 0, auto: false, tier: 0, reason: "", gpu: "" };
          const classes = new Set();
          const document = { documentElement: { dataset: {}, classList: { toggle: (c, on) => on ? classes.add(c) : classes.delete(c) } } };
          """ + perf_code + """
          const snap = () => { applyPerf(); return { ...perfState(), leanCls: classes.has("lean"), line: perfLine(), sum: perfSummary(), ds: { ...document.documentElement.dataset } }; };
          const r = {};
          r.autoClean = snap();
          lean.auto = true; lean.tier = 1; lean.reason = "slow";
          r.autoBalanced = snap();
          lean.tier = 2; lean.reason = "gpu"; lean.gpu = "SwiftShader";
          r.autoSoft = snap();
          perfSet("perf", "quality");
          r.qualityOverride = snap();
          perfSet("perf", "balanced");
          r.balanced = snap();
          perfSet("perf", "fast");
          perfSet("pblur", "on");
          r.customFromFast = snap();
          perfSet("pblur", "off");
          r.backToFast = snap();
          perfSet("perf", "quality");
          perfSet("pglass", "off");
          r.matchesBalanced = snap();
          store.perf = "full";
          r.legacyFull = snap();
          return r;
        """)
        self.assertEqual((out["autoClean"]["base"], out["autoClean"]["glass"], out["autoClean"]["blur"], out["autoClean"]["leanCls"]), ("quality", True, True, False))
        self.assertEqual((out["autoBalanced"]["base"], out["autoBalanced"]["glass"], out["autoBalanced"]["blur"], out["autoBalanced"]["hover"], out["autoBalanced"]["leanCls"]), ("balanced", False, True, True, False))
        self.assertIn("Balanced", out["autoBalanced"]["line"])
        self.assertEqual(out["autoBalanced"]["sum"], "auto · balanced")
        self.assertEqual((out["autoSoft"]["base"], out["autoSoft"]["glass"], out["autoSoft"]["blur"], out["autoSoft"]["hover"], out["autoSoft"]["anim"], out["autoSoft"]["leanCls"]), ("fast", False, False, False, False, True))
        self.assertIn("SwiftShader", out["autoSoft"]["line"])
        self.assertEqual((out["qualityOverride"]["glass"], out["qualityOverride"]["blur"], out["qualityOverride"]["hover"], out["qualityOverride"]["anim"], out["qualityOverride"]["leanCls"]), (True, True, True, True, False))
        self.assertEqual((out["balanced"]["glass"], out["balanced"]["blur"], out["balanced"]["hover"], out["balanced"]["anim"], out["balanced"]["leanCls"]), (False, True, True, True, False))
        self.assertEqual((out["customFromFast"]["pref"], out["customFromFast"]["glass"], out["customFromFast"]["blur"], out["customFromFast"]["hover"], out["customFromFast"]["leanCls"]), ("custom", False, True, False, True))
        self.assertEqual(out["backToFast"]["pref"], "fast")
        self.assertEqual(out["matchesBalanced"]["pref"], "balanced")
        self.assertEqual(out["legacyFull"]["pref"], "quality")
        self.assertIn("function tourPerf()", APP)
        self.assertIn('pick("Graphics mode", "tourperf", null, [["auto", "Auto"], ["quality", "Quality"], ["balanced", "Balanced"], ["fast", "Fast"]]', APP)

    def test_hidden_overlays_do_not_hold_compositor_layers(self):
        self.assertIn(".cv-art.out{will-change:auto}", CSS)
        toast = re.search(r"#toast\{[^}]+\}", CSS).group(0)
        self.assertNotIn("backdrop-filter", toast)
        self.assertIn("visibility:hidden", toast)
        self.assertIn("#toast.on{opacity:1;visibility:visible;transform:translateY(0) scale(1);-webkit-backdrop-filter:blur(20px) saturate(1.3);backdrop-filter:blur(20px) saturate(1.3);", CSS)
        totop = re.search(r"#totop\{[^}]+\}", CSS).group(0)
        self.assertNotIn("backdrop-filter", totop)
        self.assertIn("#totop.on{opacity:1;visibility:visible;transform:none;pointer-events:auto;backdrop-filter:blur(18px);", CSS)
        self.assertIn('if (S.view !== "fr" && !artDim.on) return;', APP)

    def test_cards_off_the_screen_are_skipped_on_a_pc(self):
        """Library and Browse alike. A card is drawn in full once first: the
        browser keeps its real height, so Back lands on the same show."""
        self.assertIn(":is(.lib2 .wall,.brwall) .card .pw{content-visibility:auto;", CSS)
        rule = CSS.split("@supports (overflow-clip-margin:content-box 40px){@media not (pointer:coarse){", 1)[1].split("\n}}", 1)[0]
        self.assertIn(".brwall)>.card{content-visibility:auto;contain-intrinsic-size:auto 151px auto 290px;overflow-clip-margin:content-box 40px}", rule)
        self.assertIn(".brwall)>.card.full{content-visibility:visible}", rule)
        wall = APP.split("function paintWall(", 1)[1].split("\n}\n", 1)[0]
        self.assertEqual(wall.count("wallLearn(w"), 5)  # each batch; the first screenful, down to where you were, a short wall; after a filter: its head

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_back_to_the_library_builds_down_to_where_you_were(self):
        """The wall is built in batches: with only the first one in, the page
        was too short to scroll back to a place further down."""
        code = APP[APP.index("function wallReach("):APP.index("function paintWall(")]
        out = run_js("const innerHeight = 700;" + code + """
          const w = { offsetHeight: 1800 }; // 36 cards: 50 px of page each
          const at = (y, total = 500) => { S.wallTo = y; return wallReach(w, 36, total); };
          return { top: at(0), near: at(100), far: at(10000), end: at(90000), short: at(10000, 30) };
        """)
        self.assertEqual(out["top"], 36)      # opening the tab stays quick
        self.assertEqual(out["near"], 36)
        self.assertGreater(out["far"] * 50, 10000 + 700)
        self.assertLess(out["far"], 300)      # and no more than it takes
        self.assertEqual(out["end"], 500)
        self.assertEqual(out["short"], 36)
        self.assertIn("S.wallTo = h.scroll || 0; S.navQuiet = !!quiet; render(stay); S.wallTo = 0;", APP)  # Back
        go = APP.split("function nav(view, fn, quiet) {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('(view === "library" && tabScroll.list === libAt())', go)      # another list starts at its top
        self.assertIn("S.wallTo = y; render(); S.wallTo = 0;", go)

    def test_a_finished_entrance_lets_go_of_the_cards(self):
        """"both" kept every card in a layer of its own for good."""
        for rule in (".wall.fade .card:nth-child(-n+36){animation:rise ", ".wall.fade .card:nth-child(-n+36) .prog i{animation:growx ", ".brrow.fade .card{animation:rise "):
            self.assertRegex(CSS.split(rule, 1)[1].split(";", 1)[0], r" backwards$")

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_browse_adds_the_next_page_without_drawing_the_first_again(self):
        code = APP[APP.index("function brGrow() {"):APP.index("function brGridHTML(st) {")]
        out = run_js("""
          let html = [], ph = 7, more = { firstElementChild: {}, remove() { more = null; } }, learnt = null;
          const wall = { dataset: { k: "all" }, getElementsByClassName: (c) => c === "brc" ? { length: html.length } : Array.from({ length: ph }, () => ({ remove() { ph--; } })),
            insertAdjacentHTML: (_, s) => { html.push(...(s.match(/<c\\d+>/g) || [])); ph += (s.match(/P/g) || []).length; } };
          const $ = (q) => q.endsWith("brwall") ? wall : more, fxOn = () => false;
          const brKey = (k) => k, brSpec = () => "all", brStatus = () => 0, brWatch = () => {}, BR_PH = "P", wallLearn = (w, n) => { learnt = n; };
          const brCards = (c, st, from) => c.items.slice(from).map((i) => `<c${i}>`).join("");
          """ + code + """
          const c = { items: [0, 1, 2], busy: true, has_next: true };
          S.view = "browse"; S.brc = { all: c };
          const r = {};
          r.empty = brGrow();                                             // the first page: drawn whole
          html = ["<c0>", "<c1>", "<c2>"];
          r.asked = [brGrow(), html.length, ph, more.firstElementChild.textContent];
          c.items.push(3, 4); c.busy = false; c.has_next = false;
          r.came = [brGrow(), html.join(""), ph, more, learnt];
          more = { firstElementChild: {} }; wall.dataset.k = "top"; r.other = brGrow();   // another list on screen
          wall.dataset.k = "all"; c.err = "busy"; r.failed = brGrow();                    // the message needs the page
          return r;
        """)
        self.assertEqual(out, {"empty": False, "asked": [True, 3, 7, "Loading…"],
                               "came": [True, "<c0><c1><c2><c3><c4>", 0, None, 3], "other": False, "failed": False})

    def test_recommendations_off_the_screen_are_skipped_on_touch(self):
        touch = CSS.split("@media (pointer:coarse){\n  html{transition:none}", 1)[1].split("\n}\n", 1)[0]
        self.assertIn(".hstrip.recs .rec:nth-child(n+4){content-visibility:auto;contain-intrinsic-size:auto 150px auto 120px;overflow-clip-margin:64px}", touch)
        # the card's width is its own, and the shadow (14 + 34 px) fits inside the 64 px margin
        self.assertIn(".rec{position:relative;flex:none;width:150px;", CSS)
        self.assertIn(".rec .rcv .poster{width:150px;border-radius:18px;box-shadow:0 14px 34px", CSS)

    def test_the_art_fades_without_being_redrawn(self):
        """A fade to an !important value can't be blended by the graphics
        chip: the whole background was drawn again on every frame of it
        (Home, and the show page on a phone). Nothing else sets the art's
        opacity above 0, so the rules win without the mark."""
        import re
        self.assertIn("body.pg-uph #canvas>i:not(.cv-grain){opacity:0}", CSS)
        self.assertIn("body.pg-sfr .cv-art{opacity:0}", CSS)
        for rule in re.findall(r"[^{}]*(?:#canvas|\.cv-)[^{}]*\{[^{}]*\}", CSS):
            self.assertNotRegex(rule, r"opacity:[^;}]*!important", rule)
        self.assertIn(".cv-blur,.cv-art{transition-duration:.5s}", CSS)  # the fade itself stays

    def test_the_blurred_art_is_blurred_once_per_picture_on_touch(self):
        """On a touch screen the blurred art is drawn once per picture into a
        small canvas in its layer; the screen only scales and fades it
        (Elias's phone: 30-100 ms frames on tab switches while the browser
        blurred it again at full sharpness). Soft keeps the old way: its look
        would change."""
        touch = CSS.split("@media (pointer:coarse){\n  html{transition:none}", 1)[1].split("\n}\n", 1)[0]
        # the old copy stays as it was: Soft uses it, and so does a browser without the canvas
        self.assertIn("  .cv-blur{inset:auto;left:50%;top:50%;width:34%;height:34%;transform:translate(-50%,-50%) scale(3.6);filter:blur(15px) saturate(1.5) brightness(.85)}", touch)
        self.assertIn("  :root[data-art=soft] .cv-blur{inset:auto;filter:blur(35px) saturate(1.3) brightness(.5)}", touch)
        # the canvas takes the same box, plus the blur's reach around it, and the same filter
        self.assertIn(":root:not([data-art=soft]) #canvas.cvc{--cvf:blur(15px) saturate(1.5) brightness(.85);--cvp:45px}", touch)
        layer = touch.split(":root:not([data-art=soft]) #canvas.cvc .cv-blur{", 1)[1].split("}", 1)[0]
        for part in ("inset:0", "transform:none", "filter:none", "background-image:none!important", "will-change:opacity"):
            self.assertIn(part, layer)
        copy = touch.split(":root:not([data-art=soft]) #canvas.cvc .cv-blur>canvas{", 1)[1].split("}", 1)[0]
        for part in ("display:block", "left:50%;top:50%", "width:calc(34% + 2*var(--cvp));height:calc(34% + 2*var(--cvp))",
                     "transform:translate(-50%,-50%) scale(3.6)"):
            self.assertIn(part, copy)
        self.assertIn(".cv-blur>canvas{display:none}", CSS)  # anywhere else
        # the show page's stronger blur, its reach 3x its radius
        self.assertIn("body.pg-sfr .cv-blur{filter:blur(28px) saturate(1.3) brightness(.55)}", CSS)
        self.assertIn("@media (pointer:coarse){:root:not([data-art=soft]) body.pg-sfr #canvas.cvc{--cvf:blur(28px) saturate(1.3) brightness(.55);--cvp:84px}}", CSS)
        # the picture is still set on the layer (Soft, the banner fix), and handed to the canvas
        self.assertIn('if (url) { off.style.backgroundImage = cssUrl(url); off.classList.remove("out"); cvPicture(off, url); }', APP)
        self.assertIn('if (mq("(pointer:coarse)") && typeof ResizeObserver === "function") {', APP)
        # the CSS is read a frame after the look changed, never while a page builds
        look = APP.split("function cvLook() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(look.index("if (mark === cvc.mark) return;"), look.index("requestAnimationFrame("))
        self.assertLess(look.index("requestAnimationFrame("), look.index("getComputedStyle("))
        self.assertIn("function paintCanvas(art = canvasArt()) {", APP)
        self.assertIn("  cvLook();\n  const mode = lookGet(\"art\");", APP)
        self.assertIn("  cvLook(); // and a show page on a phone blurs it more (pg-sfr)", APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_the_canvas_copy_fills_its_box_like_cover(self):
        import json, re, subprocess
        fns = "\n".join(re.search(r"^function %s\(.*?^\}" % n, APP, re.S | re.M).group(0) for n in ("cvPicture", "cvDraw"))
        src = """
const cvc = { on: true, f: "blur(15px) saturate(1.5) brightness(.85)", p: 45, mark: "" };
const pic = (u) => "/copy" + u;
const loads = [], drawn = [];
class Image { set src(v) { this.s = v; loads.push(this); } decode() { return new Promise((r) => { this.go = (w, h) => { this.naturalWidth = w; this.naturalHeight = h; r(); }; }); } }
let clears = 0, w = 300;
const c = { _w: 230, _h: 396, height: 150, get width() { return w; }, set width(v) { w = v; clears++; },
  getContext() { const x = { drawImage: (...a) => drawn.push({ f: x.filter, q: x.imageSmoothingQuality, size: [c.width, c.height], img: a[0].s, a: a.slice(1).map((n) => +n.toFixed(2)) }) }; return x; } };
const el = { firstElementChild: c };
%s
const tick = () => new Promise((r) => setTimeout(r));
(async () => {
  cvPicture(el, "/a.jpg");                 // load 0
  cvPicture(el, "/b.jpg");                 // load 1: a's answer comes too late
  const cleared = clears;
  loads[0].go(1000, 500); await tick();
  const afterLate = drawn.length;
  loads[1].go(1000, 500); await tick();
  cvPicture(el, "/b.jpg");                 // the same picture again: nothing
  const again = loads.length;
  cvc.f = "blur(28px) saturate(1.3) brightness(.55)"; cvc.p = 84; c._w = 308; c._h = 474;
  const before = clears; cvDraw(el);       // the look changes: drawn again, the old picture stays meanwhile
  const kept = clears === before;
  loads[2].go(460, 650); await tick();
  console.log(JSON.stringify({ src: loads.map((l) => l.s), cleared, afterLate, again, kept, drawn }));
})();
""" % fns
        out = subprocess.run(["node", "-"], input=src, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        r = json.loads(out.stdout)
        self.assertEqual(r["src"], ["/copy/a.jpg", "/copy/b.jpg", "/copy/b.jpg"])  # the phone's copy, as cssUrl uses
        self.assertEqual((r["cleared"], r["afterLate"], r["again"], r["kept"]), (2, 0, 2, True))
        one, two = r["drawn"]
        # 140x306 box (230x396 minus 45 each side), a 1000x500 picture: its middle 228.76 columns, all rows
        self.assertEqual(one, {"f": "blur(15px) saturate(1.5) brightness(.85)", "q": "high", "size": [230, 396], "img": "/copy/b.jpg",
                               "a": [385.62, 0, 228.76, 500, 45, 45, 140, 306]})
        # the show page's look, a poster: still the middle columns (the box is narrower than a poster)
        self.assertEqual(two, {"f": "blur(28px) saturate(1.3) brightness(.55)", "q": "high", "size": [308, 474], "img": "/copy/b.jpg",
                               "a": [81.31, 0, 297.39, 650, 84, 84, 140, 306]})

    def test_round2_frontend_hot_paths(self):
        """Indexed lookups, lazy wall slicing, cached scrollbar layout, and
        slower hidden-tab polling keep low-end machines responsive."""
        # O(1) show and spine-entry maps instead of O(n) linear scans
        self.assertIn("epIndex()?.byId.get(id)", APP)
        self.assertIn("function entryById(id)", APP)
        # paintWall renders only the first screenful synchronously even under reduced motion
        wall = APP[APP.index("function paintWall("):APP.index("/* ---------- detail ---------- */")]
        self.assertIn("const cards = wallBatch(m);", wall)
        self.assertIn('if (fade && !fx && cards.length > 36) w.textContent = "";', wall)
        self.assertIn('if ((fx || !w.firstChild) && cards.length > 36) {', wall)
        self.assertIn("if (scrolling && scrollY + innerHeight * 2.2 < document.documentElement.scrollHeight)", wall)
        # hidden tabs slow polling to 10s and wake immediately when visible again
        self.assertIn("document.hidden ? 10000 : 2000", APP)
        self.assertIn("if (!document.hidden) { pollSoon(0);", APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_sbar_skips_layout_reads_during_scroll(self):
        """Scroll ticks reuse cached track/document heights and only touch
        thumb height when it actually changes."""
        import json, subprocess
        start = APP.index("const sbState = ")
        end = APP.index("(() => {\n  const bar = $(\"#sbar\")", start)
        metrics_start = APP.index("function sbarMetrics(")
        metrics_end = APP.index("\n}\n", metrics_start) + 3
        src = """
let reads = 0, hWrites = 0, yWrites = 0, scrollY = 0;
const th = { style: { set height(v) { hWrites++; }, set transform(v) { yWrites++; } } };
const bar = {
  firstElementChild: th,
  get clientHeight() { reads++; return 800; },
  classList: { toggle() {}, add() {}, remove() {} },
};
const document = {
  documentElement: {
    get scrollHeight() { reads++; return 4000; },
    get clientHeight() { reads++; return 800; },
  },
};
const $ = (s) => (s === "#sbar" ? bar : null);
const requestAnimationFrame = (fn) => fn();
%s
%s
paintSbar(false, true);          // initial layout measure
const afterInit = { reads, hWrites, yWrites };
for (let i = 1; i <= 5; i++) {
  scrollY = i * 200;
  paintSbar(true, false);        // scroll ticks: zero layout reads, zero height writes
}
const afterScroll = { reads, hWrites, yWrites };
console.log(JSON.stringify({ afterInit, afterScroll }));
""" % (APP[metrics_start:metrics_end], APP[start:end])
        out = subprocess.run(["node", "-"], input=src, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        r = json.loads(out.stdout)
        self.assertEqual(r["afterInit"], {"reads": 3, "hWrites": 1, "yWrites": 1})
        self.assertEqual(r["afterScroll"], {"reads": 3, "hWrites": 1, "yWrites": 6})


if __name__ == "__main__":
    unittest.main()
