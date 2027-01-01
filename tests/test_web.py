"""TODO 48 / 60: the Decision 38 appearance + shell, the genre filter, the home airing
countdown and the Hiatus/Cancelled airing filters stay in the UI. The pure
parts of web/app.js (the @pure / @lists / @lib regions) run under node, and
so do the node:test scripts next to this file (*.cjs)."""

import json
import re
import shutil
import subprocess
import time
import unittest
from unittest import mock

from tests import support
from animehub import anilist

WEB = support.ROOT / "web"
APP = (WEB / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "style.css").read_text(encoding="utf-8")
HTML = (WEB / "index.html").read_text(encoding="utf-8")


def region(name):
    m = re.search(r"/\* @%s:start \*/(.*?)/\* @%s:end \*/" % (name, name), APP, re.S)
    assert m, name
    return m.group(1)


def run_js(body, store=None):
    """Evaluate `body` after the app's pure regions; returns its JSON output."""
    src = f"""
const store = {json.dumps(store or {})};
const lsGet = (k, d) => (k in store ? store[k] : d);
const S = {{ lib: {{ tab: "ALL", src: "all", fmt: "all", air: "all", year: "all", score: "all", sort: "updated", genres: [] }}, data: null }};
{region("pure")}
{region("lists")}
{region("lib")}
{region("crumbs")}
const dmgOpen = () => [];
const srcLocked = () => false;
Promise.resolve((() => {{ {body} }})()).then((r) => console.log(JSON.stringify(r)));
"""
    # Fed on stdin: as a `-e` argument the regions outgrow Windows' 32K command line.
    out = subprocess.run(["node", "-"], input=src, capture_output=True, text=True, encoding="utf-8", timeout=20)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


ENTRIES = [
    {"id": 1, "status": "CURRENT", "airing": "RELEASING", "genres": ["Action", "Drama"]},
    {"id": 2, "status": "CURRENT", "airing": "FINISHED", "genres": ["Action"]},
    {"id": 3, "status": "COMPLETED", "airing": "HIATUS", "genres": ["Drama"]},
    {"id": 4, "status": "PLANNING", "airing": "CANCELLED", "genres": []},
]


@unittest.skipUnless(shutil.which("node"), "node not installed")
class Frontend(unittest.TestCase):
    def filtered(self, **lib):
        return run_js(f"Object.assign(S.lib, {json.dumps(lib)});"
                      f"return libList({{ entries: {json.dumps(ENTRIES)} }}).map((e) => e.id).sort();")

    def test_genre_filter_needs_every_pick(self):
        self.assertEqual(self.filtered(genres=["Action"]), [1, 2])
        self.assertEqual(self.filtered(genres=["Action", "Drama"]), [1])
        self.assertEqual(self.filtered(genres=[]), [1, 2, 3, 4])

    def test_source_format_airing_take_several_picks(self):
        """Elias, 2026-11-12: two formats or two airing states at once; a show
        passes when it matches any pick. A single pick saved before still works."""
        self.assertEqual(self.filtered(air=["RELEASING", "HIATUS"]), [1, 3])
        self.assertEqual(self.filtered(air="FINISHED"), [2])
        self.assertEqual(self.filtered(air="all"), [1, 2, 3, 4])
        self.assertEqual(run_js("S.lib.fmt = ['TV', 'MOVIE']; return [fhas('fmt', 'TV'), fhas('fmt', 'OVA'), fval('fmt', FOPTS_T)];"
                                .replace("FOPTS_T", '[["all", "any"], ["TV", "TV"], ["MOVIE", "Movie"], ["OVA", "OVA"]]')),
                         [True, False, "TV, Movie"])
        self.assertEqual(run_js("S.lib.fmt = ['TV', 'MOVIE', 'OVA']; return fval('fmt', [['all', 'any']]);"), "3 picked")

    def test_phone_card_says_one_fact_for_its_list(self):
        """TODO 239: a phone card's line fits its list, from data only. Watching:
        what's next and how many are left (or behind, or the next airing);
        Planning: what it is; Completed: what and when; Dropped: where you stopped."""
        fact = lambda e, air=None: run_js(
            f"globalThis.airState = () => ({json.dumps(air or {})}); return phoneFact({json.dumps(e)});")
        self.assertEqual(fact({"status": "CURRENT", "progress": 4, "episodes": 12, "airing": "FINISHED"}), "E5 next · 8 left")
        self.assertEqual(fact({"status": "PAUSED", "progress": 6, "episodes": None}), "E7 next")
        self.assertEqual(fact({"status": "CURRENT", "progress": 12, "episodes": 12}), "all seen")
        airing = {"status": "CURRENT", "progress": 4, "episodes": 12, "airing": "RELEASING", "next_episode": {"number": 8, "in_seconds": 3600}}
        self.assertEqual(fact(airing, {"behind": 3, "next": {"ep": 8}}), "E5 next · 3 behind")
        self.assertEqual(fact(airing, {"behind": 0, "next": {"ep": 8}}), "E8 in 1h 0m")
        self.assertEqual(fact({"status": "PLANNING", "format": "TV", "episodes": 12}), "TV · 12 ep")
        self.assertEqual(fact({"status": "PLANNING", "format": "MOVIE", "episodes": 1}), "Movie")
        self.assertEqual(fact({"status": "PLANNING", "format": "ONA", "episodes": None}), "ONA")  # no count yet: none guessed
        self.assertEqual(fact({"status": "COMPLETED", "format": "TV", "year": 2019, "episodes": 12, "progress": 12}), "TV · 2019")
        self.assertEqual(fact({"status": "DROPPED", "progress": 3, "episodes": 12, "format": "TV"}), "stopped after E3")

    def test_genre_tray_counts_the_open_tab(self):
        m = json.dumps({"entries": ENTRIES})
        self.assertEqual(run_js(f"return genreCounts({m});"), [["Action", 2], ["Drama", 2]])
        self.assertEqual(run_js(f"S.lib.tab = 'CURRENT'; return genreCounts({m});"), [["Action", 2], ["Drama", 1]])

    def test_folder_crumbs_follow_the_os(self):
        """The folder picker's path buttons: from "/" on Linux, from the
        drive on Windows (TODO 74), each button walking to its folder."""
        crumbs = lambda path: run_js(
            f"return [...dirCrumbs({json.dumps(path)}).matchAll(/data-v=\"([^\"]*)\"|<b aria-current[^>]*>([^<]*)/g)]"
            ".map((m) => m[1] ?? '=' + m[2]);")
        self.assertEqual(crumbs("/home/max"), ["/", "/home", "=max"])
        self.assertEqual(crumbs(r"C:\Users\Max\Anime"), ["C:\\", r"C:\Users", r"C:\Users\Max", "=Anime"])
        self.assertEqual(crumbs("D:\\"), ["=D:"])

    def test_airing_filter_uses_anilist_values(self):
        self.assertEqual(run_js("return Object.keys(AIR);"),
                         ["RELEASING", "FINISHED", "NOT_YET_RELEASED", "HIATUS", "CANCELLED"])
        for air, ids in (("FINISHED", [2]), ("HIATUS", [3]), ("CANCELLED", [4])):
            self.assertEqual(self.filtered(air=air), ids, air)
        self.assertIn('air: [["all", "any"], ...Object.entries(AIR)] });', APP)

    def test_season_tab_counts_every_episode(self):
        # TODO 7: the tab shows the entry's size, not what's left to watch
        slots = json.dumps([{"watched": True}, {"watched": False}, {"watched": False}])
        self.assertEqual(run_js(f"return entryCount({{ episodes: 12, slots: {slots} }});"), 12)
        self.assertEqual(run_js(f"return entryCount({{ episodes: null, aired: 5, slots: {slots} }});"), 5)
        self.assertEqual(run_js(f"return entryCount({{ episodes: null, aired: 0, slots: {slots} }});"), 3)
        self.assertEqual(run_js("return entryCount({ episodes: 1, slots: [{ watched: false }] });"), 0)
        self.assertIn("const n = entryCount(x);", APP)
        self.assertNotIn("!y.watched).length", APP)

    def test_countdown(self):
        now = 1_700_000_000_000
        self.assertEqual(run_js(f"return fmtIn(airsIn({{ number: 5, at: {now // 1000 + 90000} }}, {now}));"), "1d 1h")
        self.assertEqual(run_js(f"return fmtIn(airsIn({{ number: 5, in_seconds: 600 }}, {now}));"), "10 min")
        self.assertLess(run_js(f"return airsIn({{ number: 5, at: {now // 1000 - 5} }}, {now});"), 0)
        self.assertIn('t - now > 0 ? pre + fmtIn((t - now) / 1000) : "out now"', APP)  # Home → This week (TODO 178; tests/home_hero.cjs)

    def test_appearance_prefs(self):
        # Decision 38 replaced the Decision 28 palettes with device preferences.
        self.assertEqual(run_js("return LOOKS;"), {"motion": ["full", "calm", "off", "always"], "art": ["full", "soft", "off"], "bar": ["tabs", "classic", "line", "capsule", "island"],
                                                    "fan": ["cascade", "fan", "wide", "peek"], "glow": ["on", "pictures", "bars", "off"],
                                                    "perf": ["auto", "quality", "balanced", "fast", "custom"], "pglass": ["on", "off"], "pblur": ["on", "off"],
                                                    "phover": ["on", "off"], "panim": ["on", "off"]})  # Playlist stacks (Decision 64); Glow (TODO 236); Performance (TODO 341)
        self.assertEqual(run_js("return lookGet('glow');"), "on")
        self.assertIn('d.dataset.glow=g("glow")||"on";', HTML)
        self.assertIn(':root:is([data-glow=bars],[data-glow=off]) .lib2 .card::before', CSS)
        self.assertEqual(run_js("return lookGet('fan');"), "cascade")  # Cascade is the default (Elias, 2026-11-13)
        self.assertEqual(run_js("return lookGet('fan');", {"fan": "peek"}), "peek")
        for fan in ("fan", "wide", "cascade", "peek"):
            self.assertIn('[data-plfan="%s"] .plbox:hover' % fan, CSS)
        self.assertEqual(run_js("return lookGet('bar');"), "tabs")  # Tabs is the default top bar
        self.assertEqual(run_js("return lookGet('bar');", {"bar": "island"}), "island")  # Settings → Appearance → Top bar
        self.assertIn('d.dataset.bar=g("bar")||"tabs";', HTML)
        for bar in ("tabs", "line", "capsule", "island"):
            self.assertIn(":root[data-bar=%s]" % bar, CSS)
        self.assertEqual(run_js("return lookGet('motion');", {"motion": "calm"}), "calm")
        self.assertEqual(run_js("return lookGet('motion');", {"motion": "nope"}), "full")
        self.assertEqual(run_js("return lookGet('motion');", {"motion": "always"}), "always")
        self.assertEqual(run_js("return lookGet('art');"), "full")
        self.assertEqual(run_js("return accentGet();"), "follow")
        self.assertEqual(run_js("return accentGet();", {"accent": "#9ccbe8"}), "#9ccbe8")
        self.assertEqual(run_js("return accentGet();", {"accent": "red"}), "follow")
        self.assertEqual(run_js("return grainGet();", {"grain": False}), False)
        self.assertNotIn("data-pal", CSS + HTML + APP)
        # Applied before the stylesheet loads: no flash of the wrong look.
        self.assertLess(HTML.index("dataset.motion"), HTML.index("style.css"))
        self.assertIn(":root[data-motion=off] *", CSS)
        self.assertIn(":root[data-art=off] .cv-blur", CSS)
        self.assertIn('pick("Accent colour", "look", "accent"', APP)  # ‹ value ›, saved by A.look (Decision 73)

    def test_accent_from_anilist_colour(self):
        # Privacy browsers block reading colours from images, so AniList's colour comes first.
        self.assertEqual(run_js("return hexAccent('#e4a15d');"), "hsl(30 72% 70%)")
        self.assertEqual(run_js("return hexAccent('#5d5d5d');"), None)  # grey: keep the default
        self.assertEqual(run_js("return hexAccent(null);"), None)
        self.assertIn("if (color) return set(hexAccent(color));", APP)
        self.assertIn("coverImage{extraLarge color}", (support.ROOT / "animehub" / "anilist.py").read_text(encoding="utf-8"))

    def test_mpv_accent_is_the_played_show(self):
        # Home's backdrop follows the up-next show; a Continue tile of another
        # show handed mpv the backdrop's colour instead of its own.
        self.assertIn("const accent = accentHex(ctx?.s);", APP)
        self.assertIn("hexAccent(showColor(show))", APP)

    def test_fonts_ship_with_the_app(self):
        # No network at runtime: every @font-face points at /fonts/, and the files are there.
        urls = re.findall(r"url\((/fonts/[^)]+)\)", CSS)
        self.assertTrue(urls)
        for u in urls:
            self.assertTrue((WEB / u.lstrip("/")).is_file(), u)
        self.assertNotIn("fonts.googleapis", CSS + HTML)
        for fam in ("Hanken Grotesk", "JetBrains Mono", "Barlow Condensed", "Anime Hub Digits"):
            self.assertIn(f'font-family:"{fam}"', CSS)
        for lic in ("OFL-hankengrotesk.txt", "OFL-jetbrainsmono.txt", "OFL-barlowcondensed.txt", "OFL-inter.txt"):
            self.assertTrue((WEB / "fonts" / lic).is_file(), lic)

    def test_number_font(self):
        # Settings → Appearance → Numbers (Decision 100): a digits-only family in front of the text font.
        out = run_js("""return [uiStack("default", "default"), uiStack("default", "text"), uiStack("default", "mono"),
            uiStack("serif", "default"), uiStack("system", "text"), uiStack("u:My.ttf", "u:Nums.ttf"),
            fontGet("num"), fontFace({id: "Nums.ttf", url: "/user-fonts/Nums.ttf"}, true)];""", {"font_num": "nope"})
        self.assertEqual(out[0], "")  # both default: the stylesheet's --ui (Inter's digits, Hanken's letters)
        self.assertEqual(out[1], '"Hanken Grotesk", system-ui, sans-serif')
        self.assertEqual(out[2], '"Anime Hub Digits Mono", "Hanken Grotesk", system-ui, sans-serif')
        self.assertTrue(out[3].startswith('"Anime Hub Digits", "Iowan Old Style"'))
        self.assertEqual(out[4], "system-ui, sans-serif")
        self.assertEqual(out[5], '"hubu-Nums_ttf-n", "hubu-My_ttf", "Hanken Grotesk", sans-serif')
        self.assertEqual(out[6], "default")  # an unknown pick falls back
        self.assertIn('font-family:"hubu-Nums_ttf-n"', out[7])
        self.assertIn("unicode-range:U+0030-0039", out[7])
        for fam in ("Anime Hub Digits", "Anime Hub Digits Mono", "Anime Hub Digits Condensed"):
            self.assertIn(f'font-family:"{fam}"', CSS)
        self.assertIn('--ui: "Anime Hub Digits", "Hanken Grotesk"', CSS)

    def test_shell(self):
        # The art canvas, the top bar (tabs, number keys, settings icon) and the status line.
        for el in ('id="canvas"', 'class="cv-blur"', 'class="cv-art"', 'id="status"', 'id="nr"', 'id="setb"'):
            self.assertIn(el, HTML)
        self.assertEqual(run_js("return 1;"), 1)
        self.assertIn("const TABS = [", APP)
        self.assertNotIn("<kbd>${i + 1}</kbd>", APP)  # no key hints in the top bar (TODO 236)
        self.assertIn("const tab = TABS[+e.key - 1];", APP)  # 1–4 still switch tabs
        self.assertIn('if (e.key === ",") { e.preventDefault(); A.go("settings"); return; }', APP)
        self.assertIn("function paintCanvas(art = canvasArt())", APP)
        self.assertIn('swapLayer("cv-art", mode === "full" ? art?.sharp : null);', APP)


class ShowPage(unittest.TestCase):
    """TODO 60 step 2 (Decision 38): the show page — your entry as a row
    (score · watched · status · ♥), Edit entry as a dialog, actions with
    their keys, rare ones behind ⋯, the episode strip."""
    def test_layout_and_keys(self):
        fran = APP[APP.index("function Fran() {"):APP.index("function frMore(")]
        for bit in ('id="entrystats"', 'id="entryacts"', 'data-a="frmore"', 'class="eps strip"', 'id="airline"', 'class="grp"'):
            self.assertIn(bit, fran)
        self.assertIn('data-a="edit"', APP[APP.index("function entryActs("):APP.index("function aheadLine(")])
        # Decision 66: no key hints on the buttons, the keys themselves stay.
        for key in ("if (e.key === \"d\" && hit('.cta [data-a=\"dlmany\"]')) return;", "if (e.key === \"W\" && hit('[data-a=\"frbulk\"]')) return;",
                    "hit('.cta [data-a=\"play\"]')) return;"):
            self.assertIn(key, APP)
        self.assertNotIn('class="banner"', fran)  # the canvas shows the art now
        self.assertIn("nxt: NextDlg, entry: EntryDlg, match: MatchDlg }[m.t]();", APP)
        self.assertIn("if (e.key === \"e\" && hit('[data-a=\"edit\"]')) return;", APP)
        self.assertIn('const entryHost = () => $("#entrybox") || $("#entrystats");', APP)

    def test_tile_keeps_art_node(self):
        # The art node lives inside .epa now; a watch patch must still keep it (no blanking).
        self.assertIn('const art = tile.querySelector(".epimg");', APP)
        self.assertIn('<div class="epa"><span class="epimg" data-bg=', APP)

    def test_more_menu_gates_airing_notifications(self):
        more = APP[APP.index("function frMore("):APP.index("function PinDlg(")]
        self.assertIn('const nRow = notifyCanShow(e, e.status) ? notifyRow(e.id, e) : "";', more)


class WholeScript(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_app_js_parses(self):
        # The other checks load regions of it; one bad line elsewhere blanks the app.
        out = subprocess.run(["node", "--check", str(support.ROOT / "web" / "app.js")], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_no_function_declared_twice(self):
        # A second top-level `function x` silently replaces the first everywhere:
        # mpv's hexAccent() did that to the show colour (AniList's hex → accent).
        names = re.findall(r"^(?:async )?function\*? ?(\w+)", APP, re.M)
        twice = sorted({n for n in names if names.count(n) > 1})
        self.assertEqual(twice, [])


class JournalKeys(unittest.TestCase):
    def test_streak_day_key_exists(self):
        # A rename took this away and the Journal hung on "Reading…", no error shown.
        self.assertRegex(APP, r"const dayKey = \(d\) =>")
        self.assertIn("dates.map(dayKey)", APP)

    def test_format_name_helper_exists(self):
        # An "unused code" cleanup took this away while a dozen views still called it:
        # Settings and other pages threw "fmtName is not defined" and some tabs stayed shut.
        self.assertRegex(APP, r"const fmtName = \(f\) =>")


class BrowseTab(unittest.TestCase):
    """TODO 260: AniList's catalog as a tab, in the Library's layout."""

    def test_five_lists_the_rest_are_sorts(self):
        # All-time popular and Top 100 were All anime in another order; Trending now stays a list (Elias)
        self.assertIn('const BR_LISTS = [["over", "Overview"], ["all", "All anime"], ["trending", "Trending now"], ["season", "This season"], ["next", "Next season"]];', APP)
        self.assertIn('const BR_OLD = { popular: "", top: "score" };', APP)  # an older save opens All anime in that order
        self.assertIn('const see = { trending: "trending", season: "season", top: "all:score" };', APP)
        self.assertIn('bs: S.view === "browse" ? S.br.sort : undefined,', APP)  # Back returns to the order you had

    def test_a_season_list_changes_with_its_filters(self):
        # Year and Season are the season list's own filters, not locked (Elias)
        self.assertIn('brRange("fyear", "Year", sea && [sea.year, sea.year]), brDrop("fseason", "Season", BR_SEASONS.map((s) => [s, cap(s)]), false, sea && [sea.season])', APP)
        self.assertIn('if (brSeasonList() && (k === "fyear" || k === "fseason")) return brSeaFiltered(k);', APP)
        self.assertIn("if (f.fseason && one) {", APP)  # one season of one year stays a season list; wider is All anime

    def test_a_range_takes_the_whole_track(self):
        # the 14px handles alone were too hard to catch: a press anywhere brings the nearer one (Library too)
        self.assertIn('const t = e.target.closest?.(".rng .rt");', APP)
        self.assertIn('d.ins[d.i].dispatchEvent(new Event("change", { bubbles: true }))', APP)
        self.assertIn(".rng .rt input::-webkit-slider-thumb{pointer-events:none}", CSS)
        self.assertIn(".brclr{margin:-6px 0 -6px auto;", CSS)  # Clear showing up doesn't push the sliders down

    def test_a_tab_between_library_and_journal(self):
        self.assertIn('["library", "Library"], ["browse", "Browse"], ["history", "Journal"]', APP)
        self.assertIn('browse: Browse,', APP)
        self.assertIn("#(library|browse|history|stats|year|settings|week)$", APP)  # #browse opens it

    def test_reads_the_catalog_route(self):
        self.assertIn('api("/api/catalog")', APP)
        self.assertIn('"/api/catalog?" + new URLSearchParams', APP)

    def test_a_card_says_your_list_first(self):
        """The list status leads the line under the poster, no Add button then; what kind of show it is waits for the pointer."""
        code = APP[APP.index("function brCard("):APP.index("/* The side list's filters")]
        out = run_js("""
          const aniMode = () => true, isPhone = () => false, poster = () => "", fmtName = (f) => f, statusLabel = () => "Planning", ico = () => "";
          """ + code + """
          const x = { id: 1, title: "A", format: "TV", year: 2020, genres: ["Action", "Drama", "Comedy", "Music"] };
          return [brCard(x, 0, { st: new Map([[1, "PLANNING"]]) }), brCard({ ...x, genres: [] }, 0, { st: new Map() })];""")
        self.assertIn('data-g="Planning · Action, Drama, Comedy"><b class="brst">Planning</b> · TV · 2020</div>', out[0])
        self.assertNotIn("badd", out[0])
        self.assertIn('<div class="m">TV · 2020</div>', out[1])
        self.assertIn('data-a="badd"', out[1])

    def test_a_retry_keeps_the_message_until_the_answer(self):
        """Try now works in place: no jump to ghosts and back when AniList still doesn't answer."""
        self.assertIn("if (!o?.data || o.again) return o?.err || o?.again ? brErr(", APP)
        self.assertIn("if (c.again || (!c.items.length && c.err)) body = brErr(c);", APP)

    def test_filters_fold_down_in_the_side_list(self):
        # the Library's own fold-down filters (fdrop), never a popup (Elias, Library polish)
        self.assertIn('return fdrop("br" + k, label,', APP)
        self.assertIn('<aside class="lnav brnav" data-glide="brnav">', APP)

    def test_a_failed_read_waits_for_try_again(self):
        # no retry loop: a failure stays until the button asks again
        self.assertIn("(!more && (c.page || c.err))", APP)
        self.assertIn("(o?.err && !o.data)", APP)

    def test_back_lands_where_you_were(self):
        self.assertIn('if (from !== "library" || view !== from) navKeep();', APP)
        self.assertIn('history.scrollRestoration = "manual"', APP)

    def test_browse_gaps_search_entities_show_extras_and_phone(self):
        # Search -> Browse (TODO 260)
        self.assertIn('data-a="brsearch"', APP)
        self.assertIn('function brOpenSearch(query)', APP)
        self.assertIn('id="brq"', APP)
        # Clickable voice actors, studios, genres, rankings & show-page extras
        self.assertIn('data-a="brperson"', APP)
        self.assertIn('data-a="brstudio"', APP)
        self.assertIn('data-a="brgenre"', APP)
        self.assertIn('data-a="brrank"', APP)
        self.assertIn('function aboutTrailer(mid)', APP)
        self.assertIn('function relatedHTML(p, e)', APP)
        self.assertIn('data-a="brsea"', APP)
        # Phone Browse bottom bar, sheets and responsive strips
        self.assertIn('function brBar()', APP)
        self.assertIn('function brFltSheet()', APP)
        self.assertIn('.brw.brphone .brrow', CSS)
        self.assertIn('.brw.brphone .wall.brwall', CSS)


class WeekSection(unittest.TestCase):
    def test_on_air_now_needs_a_stated_length(self):
        """"On air now" only while a stated episode length runs; no length, no claim."""
        code = APP[APP.index("const airLive = "):APP.index("const airTime = ")]
        self.assertEqual(run_js(code + """
          const x = (duration, start) => ({ t: 1e6, start, e: { duration } }), m = 60e3;
          return [airLive(x(24), 1e6), airLive(x(24), 1e6 + 23 * m), airLive(x(24), 1e6 + 24 * m), airLive(x(24), 1e6 - 1), airLive(x(null), 1e6 + m), airLive(x(24, true), 1e6 + m)];"""),
          [True, True, False, False, False, False])

    def test_a_failed_schedule_can_be_asked_again(self):
        """The first answer that fails is said on the page; an older schedule stays."""
        code = APP[APP.index("function loadSched() {"):APP.index("/* Date key")]
        run = lambda sched: run_js("""
          let next; const api = () => ({ then: (ok) => ({ catch: (no) => { try { ok({ error: "x" }); } catch (e) { no(e); } } }) }),
            render = () => {}, isPhone = () => false;
          S.view = "week"; S.sched = """ + sched + ";" + code + "loadSched(); return [S.sched.state, S.sched.items.length, S.schedBusy];")
        self.assertEqual(run("null"), ["failed", 0, False])
        self.assertEqual(run('{ state: "ready", items: [1] }'), ["ready", 1, False])

    def test_calendar_context_only_states_facts(self):
        self.assertIn('const airTag = (x) => (x.start || x.ep === 1 ? "Premiere" : x.ep && x.ep === x.e.episodes ? "Finale" : "");', APP)
        self.assertIn("const airSeen = (x) => !x.start && (x.e.progress || 0) >= x.ep;", APP)
        self.assertIn('"Month"], ["week", "Week"]', APP)

    def test_calendar_week_and_month_polish(self):
        """Empty days still read as days, today's rail marks now, one summary for both views."""
        self.assertIn('`<div class="airnone"><i></i></div>`', APP)  # a quiet empty slot, no plain text (a calendar mark drawn in CSS: sharp at 125 %)
        self.assertIn('<div class="airnow"><span>now ', APP)
        self.assertIn('<div class="sum airsum">${known ? sum : ""}', APP)  # month and week alike
        self.assertIn('l.length ? "has" : ""', APP)  # empty month days sit back
        self.assertIn('${l.length === 1 ? air1(l[0]) : ""}', APP)  # one show: name and time beside the poster
        self.assertIn("@container airts (max-width:150px){", (support.ROOT / "web" / "style.css").read_text(encoding="utf-8"))  # narrow days drop the text
        css = (support.ROOT / "web" / "style.css").read_text(encoding="utf-8")
        self.assertIn("@container (max-width:58px){.airt em{", css)  # no cut "Premiere" on small posters

    def test_calendar_quieter_polish(self):
        """TODO 208: the arrows stay put, past days step back, the day panel sits on the glow."""
        css = (support.ROOT / "web" / "style.css").read_text(encoding="utf-8")
        self.assertIn('<h1 class="hd"><span>${title}</span>${sizers}</h1>', APP)  # hidden widest titles keep its width
        self.assertIn(".airhead .hd>[aria-hidden]{visibility:hidden}", css)
        self.assertIn(".aird.is-past:not(.is-out,.is-sel,:hover){opacity:", css)
        self.assertIn(".aircol.is-past:not(:hover){opacity:", css)
        side = css.split(".airside{", 1)[1].split("}", 1)[0]
        self.assertNotIn("backdrop-filter", side)  # no box behind the panel
        self.assertIn('<span class="airnav"><button class="i" data-a="airgo" data-v="-1"', APP)  # ‹ Today › in one pill
        self.assertIn('<span class="airtabs" data-glide="airmode" role="group" aria-label="View">', APP)  # views look like the top bar's tabs
        self.assertIn(".airtabs button.on{color:var(--ink);background:var(--pick)}", css)

    def test_keys_sheet(self):
        """? opens a full-screen keys sheet (Decision 84): this page first, then everywhere, then the player."""
        self.assertIn('<div id="keys" role="dialog" aria-modal="true" aria-label="Keys" tabindex="-1"></div>', HTML)
        self.assertIn("#keys{position:fixed;inset:0;", CSS)
        self.assertIn('keyGroup(`here · ${esc(where)}`, here, " acc")', APP)
        # this page's keys come from the buttons really on screen, not a fixed list
        self.assertIn("const on = (sel) => { const b = $(`#app ${sel}`); return b && !b.disabled ? b : null; };", APP)
        # the player column shows your own mpv keys, as caps you press
        self.assertIn("[m.keys[a], m.keys2?.[a]].filter(Boolean).map((k) => keyCaps(mpvCaps(k)))", APP)
        self.assertIn('data-a="setgo" data-t="player"', APP)
        self.assertIn('if (inInput || S.menu === "keys") return;', APP)  # no moving around behind the sheet
        self.assertNotIn("keysPop", APP)

    def test_week_page_is_reachable_from_home(self):
        self.assertIn('data-a="go" data-v="week">${more ? `${more} more in the Calendar` : "Calendar"}', APP)

    def test_calendar_is_a_tab_everywhere(self):
        """Easy to miss behind a Home link, so it sits in both tab bars."""
        self.assertIn('["week", "Calendar"]];', APP)
        self.assertIn('["week", "Calendar", "cal"]];', APP)
        self.assertIn('["Home, Library, Browse, Journal, Calendar", ["1", "2", "3", "4", "5"]]', APP)
        self.assertIn('const order = ["home", "library", "history", "week"]', APP)
        self.assertIn('<b>See when your shows air</b>', APP)  # logged out: one clear way in
        self.assertNotIn('Connect AniList to see what airs next.', APP)


class Toast(unittest.TestCase):
    def test_loading_popup_stays_until_mpv_answers(self):
        self.assertIn('toast(`Loading ${now.show} · ${now.label}`, "busy")', APP)
        self.assertIn('if (k !== "busy") toast.h = setTimeout', APP)
        self.assertIn("loadToast(now);", APP)

    def test_play_answers_in_the_button_not_in_a_popup(self):
        """PC: an episode being looked for shows in the pressed button or tile; the popup is only for plays with neither on screen."""
        src = fn_src("play")
        self.assertIn('if (playSeen()) toastDone(); else toast(online ? `Finding', src)
        self.assertLess(src.index('playAns(id, "busy")'), src.index("markLoading(id)"))
        self.assertIn('if (!playSeen()) toast(`Loading ${now.show}', fn_src("loadToast"))
        seen = APP[APP.index("const playSeen ="):APP.index("\n", APP.index("const playSeen ="))]
        out = json.loads(subprocess.run(["node", "-e", """
let phone = false, at = [];
const innerHeight = 900, innerWidth = 1500, isPhone = () => phone, $$ = () => at.map(([left, top, w = 40]) => ({ getBoundingClientRect: () => ({ left, top, width: w, right: left + w, bottom: top + 40 }) }));
""" + seen + """
const say = (p, a) => { phone = p; at = a; return playSeen(); };
console.log(JSON.stringify([say(false, []), say(false, [[60, 400]]), say(false, [[60, 950]]), say(false, [[1600, 400]]), say(false, [[0, 0, 0]]), say(false, [[60, 950], [60, 400]]), say(true, [[60, 400]])]));
"""], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        self.assertEqual(out, [False, True, False, False, False, True, False])

    def test_play_button_answers_until_the_episode_is_up(self):
        """playAns: finding online, opening a file; done, an error and another pick give the button back."""
        a, z = APP.index("let playGo = null;"), APP.index("/* Home's arrows turn whole pages")
        out = json.loads(subprocess.run(["node", "-e", """
const S = { view: "fr", playBusy: false }, isPhone = () => false, plOn = () => false, fxOn = () => true, render = () => {}, pagePatch = () => said.push("patch");
let lastNowError = null, said = [], T = [];
const setTimeout = (f, ms) => { T.push([f, ms]); return T.length; }, clearTimeout = () => {}, playWord = (id) => id === "file" ? "Opening…" : "Finding…";
const btn = (v) => ({ dataset: { v }, closest: () => true, querySelector: (q) => (q.includes("span") ? {} : null) });
const all = [btn("stream:1:2"), btn("file")], $$ = () => all;
const btnState = (b, st, l) => { said.push([b.dataset.v, st, l || ""].join("|")); if (st === "idle") { delete b.dataset.st; b._was = null; } else { b.dataset.st = st; b._was = {}; } };
""" + APP[a:z] + """
const out = [], take = () => { out.push(said); said = []; }, run = (ms) => { const t = T; T = []; t.forEach(([f, n]) => { if (n === ms) f(); }); };
playAns("stream:1:2", "busy"); out.push(all[0]._run);
playGo.t0 -= 1000; // the ring has been seen
playAnsTick({ playing: true, episode_id: "stream:1:2", loading: true }); playAns("stream:1:2", "done"); // opened: its window is next
playAnsTick({ playing: true, episode_id: "stream:1:2", loading: true }); out.push(T.length); // the tick waits for it
playGo.done -= 5000; playAnsTick({ playing: true, episode_id: "stream:1:2", loading: false }); take();
run(300); run(320); out.push(all[0]._run); take();
playAns("file", "busy"); playAns("file", "done"); take(); out.push(T.map((t) => t[1] > 100 && t[1] <= 180)); T = []; // at once: the ring is seen first
playGo.t0 = 0; playGo.at = Date.now(); lastNowError = 7; playAnsTick({ error: "mpv exited" }); take(); run(1500);
said = []; T = []; lastNowError = 7; playAns("file", "busy"); playGo.at = Date.now(); playAnsTick({ error: "mpv exited" }); take(); // still the last one's error
playAns("stream:1:2", "busy"); take();
console.log(JSON.stringify(out));
"""], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        self.assertEqual(out, [True, 0, ["stream:1:2|busy|Finding…", "stream:1:2|done|Playing"], False, ["stream:1:2|idle|", "patch"],
                               ["file|busy|Opening…"], [True], ["file|err|Couldn't play"], ["file|busy|Opening…"], ["file|idle|", "stream:1:2|busy|Finding…"]])

    def test_play_button_follows_the_players_window(self):
        """playWatch: the tick once the episode is open, back once its window is there; what played until the click doesn't count."""
        out = json.loads(subprocess.run(["node", "-e", """
const S = { playBusy: true }; let playGo, said = [], steps = [];
const waitMs = async () => { S.playBusy = steps.length > 3; }, pollSoon = (ms) => said.push("poll" + ms), playAns = (id, st) => { said.push(st); if (st === "up") playGo = null; };
const api = async (u) => { said.push(u.split("step=")[1]); return { step: steps.shift() }; };
""" + fn_src("playWatch") + """
const run = async (l, busy) => { said = []; steps = l; S.playBusy = busy; await playWatch(playGo = { id: "a:1" }); return said.join(" "); };
(async () => console.log(JSON.stringify([await run(["wait", "open", "shown"], true), await run(["shown", "", "wait", "open", "shown"], true), await run(["open", "shown"], true), await run(["wait", ""], false)])))();
"""], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        self.assertEqual(out, [" wait done open up poll0", "   wait done open up poll0", " done open up poll0", " wait poll0"])

    def test_a_button_that_answers_needs_no_popup(self):
        """Seven buttons on the PC say it themselves (Decision 153); the popup stays with animations off, on phones and from menus."""
        self.assertIn("if (r.queued && !quiet) toast(", fn_src("dmgFix"))
        run = fn_src("dmgRun")  # Downloading → Cancel → Download again: each comes out of the one before, read before the tick is cleared
        self.assertLess(run.index("btnLook(b)"), run.index("btnOver(b)"))
        self.assertIn("btnTurn(", fn_src("dmgPatch"))
        self.assertIn("quiet && now", fn_src("dmgFix"))  # a VPN question in between: the button has moved on
        self.assertIn('if (!fxOn()) toast("Episode numbers saved")', APP)
        self.assertIn('fxOn() ? t?.closest?.(".pltools .btn") : null', APP)
        self.assertIn("!(job.told && here && !res?.queued)", fn_src("entryFlush"))
        self.assertIn("if (!b || !fxOn()) toast(`${here(true)} and ${acct()} match`)", APP)
        self.assertIn("fxOn() ? null : (v === \"dub\" ? \"Online episodes are dubbed now\"", APP)
        out = json.loads(subprocess.run(["node", "-e", """
let answer, said = [];
const S = {}, openAniUp = () => said.push("update"), openDlSetup = () => said.push("setup"), dlWhere = () => "here", vpnGate = (f) => f(), pollSoon = () => {}, api = async () => answer, toast = (m) => said.push(m);
""" + fn_src("download") + """
const run = async (a, quiet) => { answer = a; said = []; return [await download(1, ["1"], true, undefined, quiet) ?? null, said.join()]; };
(async () => console.log(JSON.stringify([await run({ queued: 2 }, true), await run({ queued: 2 }), await run({ queued: 0 }, true), await run({ error: "no" }, true), await run({ error: "x", dl_setup: 1 }, true)])))();
"""], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        self.assertEqual(out, [[True, ""], [True, "Downloading 2 episodes"], [True, "Already downloaded or downloading"], [False, "no"], [None, "setup"]])

    def test_a_failed_list_edit_goes_back(self):
        """The hub's unchanged answer redraws nothing, so "Edit" stayed although nothing was added."""
        self.assertEqual(fn_src("entryFlush").count("entryBack(job.mid)"), 2)
        self.assertIn("if (!entryPend && S.entry.res) entryDraw(S.entry.res);", fn_src("entryBack"))

    def test_status_line_omits_now_playing_chip(self):
        """The desktop bottom bar no longer shows a now-playing / loading chip (2026-12-30)."""
        src = fn_src("paintNav")
        self.assertNotIn('class="st np"', src)
        self.assertNotIn("nextChip(", APP)

    def test_first_play_explains_enter(self):
        self.assertIn('S.settings?.play_tip_done === false', APP)
        self.assertIn('tip: TipDlg', APP)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class BackgroundWork(unittest.TestCase):
    """TODO 320 (Elias: "if anything is currently being done, it should be
    shown"): the lists of a just-connected account and the art pass show on
    every page — a status-line chip on the PC, a pill at the top on a phone."""

    def work(self, body):
        start, end = APP.index("function workNow() {"), APP.index("function paintWork() {")
        src = f"""
const S = {{ view: "home" }};
const acct = () => "AniList";
const esc = (s) => String(s ?? "");
function listLoadState() {{ const l = S.lists?.loading; return {{ count: l?.total ? `${{l.done || 0}} / ${{l.total}}` : "", pct: l?.total ? Math.round((l.done * 100) / l.total) : null, tip: "t" }}; }}
const metaLoadState = () => ({{ tip: "art" }});
{APP[start:end]}
console.log(JSON.stringify((() => {{ {body} }})()));
"""
        out = subprocess.run(["node", "-"], input=src, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_what_is_running_is_named(self):
        self.assertIsNone(self.work("return workNow();"))
        w = self.work('S.lists = { loading: { step: "list", done: 120, total: 450 } }; return workNow();')
        self.assertEqual((w["what"], w["count"], w["pct"]), ("Reading AniList", "120 / 450", 27))
        self.assertEqual(self.work('S.lists = { loading: { step: "match" } }; return workNow().what;'), "Matching shows")
        self.assertEqual(self.work('S.listsAsked = Date.now(); return workNow().what;'), "Reading AniList")  # the connect's hint
        self.assertIsNone(self.work('S.listsAsked = Date.now() - 60e3; return workNow();'))
        w = self.work('S.metaNow = { running: true, pending: 3, total: 4, current: "Frieren" }; return workNow();')
        self.assertEqual((w["what"], w["count"]), ("Fetching art", "1 / 4"))
        self.assertIn("Frieren", w["tip"])
        self.assertIsNone(self.work('S.metaNow = { running: true, pending: 0, total: 4 }; return workNow();'))
        # The Library shows the full line itself: no second word there.
        self.assertEqual(self.work('S.lists = { loading: { step: "list" } }; S.view = "library"; return [workShown(), workChip()];'), [None, ""])
        self.assertIn('data-a="go" data-v="library"', self.work('S.lists = { loading: { step: "list" } }; return workChip();'))
        # Tools installation shows in the status line once you move past the tour (and hides on Settings/tour).
        ti_js = 'S.settings = { tools_install: { job: { state: "working", steps: [{ id: "scoop", name: "Scoop", state: "ok" }, { id: "git", name: "Git for Windows", state: "working", phase: "Downloading", detail: "PortableGit.7z.exe (66.5 MB)", percent: 50 }] } } };'
        w = self.work(ti_js + " return workNow();")
        self.assertEqual((w["k"], w["what"], w["count"], w["pct"]), ("tools", "Installing Git for Windows", "2 / 2", 75))
        self.assertIn("PortableGit.7z.exe (66.5 MB)", w["tip"])
        self.assertIn('data-a="setgo" data-t="data" data-v="Tools"', self.work(ti_js + " return workChip();"))
        self.assertIsNone(self.work(ti_js + ' S.view = "settings"; return workShown();'))
        self.assertIsNone(self.work(ti_js + ' S.modal = { t: "tour" }; return workShown();'))

    def test_tools_box_shows_step_progress_phase_detail_and_log(self):
        start, end = APP.index("const toolsPicked = "), APP.index("function tourTools(")
        src = f"""
const S = {{ toolSkip: {{}}, toolsLogOpen: false }};
const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const dotTxt = (t, c = "ok") => `<span class="chip"><i class="dot ${{c}}"></i>${{t}}</span>`;
const pkdo = (x) => `<div class="pk pkdo">${{x}}</div>`;
const srow = (a, b, c, cls = "") => `<div class="srow ${{cls}}"><div><b>${{a}}</b><p>${{b}}</p></div><span class="sline"></span><div class="ctl">${{c}}</div></div>`;
const pick = () => "";
const $ = () => null;
{APP[start:end]}
const s = {{ tools_install: {{ can: true, groups: [], job: {{
  state: "working", elapsed: 24,
  log: ["> scoop install git", "Downloading PortableGit.7z.exe (66.5 MB)..."],
  steps: [
    {{ id: "scoop", name: "Scoop", state: "ok", version: "0.5.2" }},
    {{ id: "git", name: "Git for Windows", state: "working", phase: "Downloading", detail: "PortableGit.7z.exe (66.5 MB)", percent: null }},
    {{ id: "mpv", name: "mpv", state: "wait" }}
  ]
}} }} }};
const closed = toolsBox(s, true);
S.toolsLogOpen = true;
const opened = toolsBox(s, true);
console.log(JSON.stringify({{ closed, opened }}));
"""
        out = subprocess.run(["node", "-"], input=src, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        res = json.loads(out.stdout)
        self.assertIn("Step 2 of 3", res["closed"])
        self.assertIn("0:24", res["closed"])
        self.assertIn("Downloading…", res["closed"])
        self.assertIn("PortableGit.7z.exe (66.5 MB)", res["closed"])
        self.assertIn("0.5.2", res["closed"])
        self.assertIn("Waiting", res["closed"])
        self.assertIn("Show output", res["closed"])
        self.assertNotIn('<pre class="tlog"', res["closed"])
        self.assertIn("Hide output", res["opened"])
        self.assertIn('<pre class="tlog"', res["opened"])
        self.assertIn("Downloading PortableGit.7z.exe (66.5 MB)...", res["opened"])

    def test_it_shows_on_every_page(self):
        self.assertIn('<button id="work" data-a="go" data-v="library"', HTML)
        self.assertIn("${vpnChip()}${workChip()}", APP)  # the PC's status line
        self.assertIn("paintNav(); paintWork();", APP)  # every render
        self.assertIn("S.metaNow = now.meta || null;", APP)  # every poll
        self.assertEqual(APP.count("S.listsAsked = Date.now();"), 1)
        self.assertIn("accountConnected(out, \"AniList\")", APP)  # manual token paste uses accountConnected too
        self.assertIn('S.ani?.connected && !S.lists?.loading ? `<span class="st done">', APP)  # not "synced" while it reads
        self.assertIn("#work.on{opacity:1", CSS)
        # The phone's pill: a ring that fills, and what it does beside it (Elias, 2026-12-16).
        self.assertIn('<svg class="wring" viewBox="0 0 16 16"', APP)
        self.assertIn('ring.lastElementChild.style.strokeDashoffset = w.pct == null ? "" : String(100 - Math.max(4, w.pct));', APP)
        self.assertIn("body:is(.rmt-open,.deck-open,.flt-open,.srch,.pp-open) #work{opacity:0", CSS)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class LibraryCards(unittest.TestCase):
    """TODO 128: each show gets its own card; franchises are a choice, and
    their cards sort by the entry they show."""
    ENTRIES = [{"id": 1, "franchise_id": 7, "title": "Chainsaw Man", "format": "TV", "score": 9, "updated": 5, "status": "COMPLETED"},
               {"id": 2, "franchise_id": 7, "title": "Reze Arc", "format": "MOVIE", "score": 10, "updated": 1, "status": "COMPLETED"},
               {"id": 3, "franchise_id": 8, "title": "Frieren", "format": "TV", "score": 9.5, "updated": 2, "status": "COMPLETED"}]

    def cards(self, group):
        return run_js(f"""
            S.data = {{ shows: [], spine: {{ entries: {json.dumps(self.ENTRIES)}, untracked: [] }} }};
            Object.assign(S.lib, {{ tab: "ALL", sort: "score", group: {json.dumps(group)} }});
            const m = libModel();
            return {{ cards: libList(m).map((e) => e.id), all: m.tabs.find((t) => t.k === "ALL").n }};""")

    def test_each_show_has_its_own_card(self):
        self.assertEqual(self.cards("all"), {"cards": [2, 3, 1], "all": 3})

    def test_franchise_card_sorts_by_the_entry_it_shows(self):
        # Chainsaw Man shows the series (9), so it can't sit before Frieren's 9.5.
        self.assertEqual(self.cards("fr"), {"cards": [3, 1], "all": 2})

    def test_average_score_sorts_and_filters(self):
        entries = [{"id": 1, "title": "A", "average": 70, "status": "CURRENT"},
                   {"id": 2, "title": "B", "average": 88, "status": "CURRENT"},
                   {"id": 3, "title": "No votes yet", "average": None, "status": "CURRENT"}]
        ids = lambda lib: run_js(f"""
            S.data = {{ shows: [], spine: {{ entries: {json.dumps(entries)}, untracked: [] }} }};
            Object.assign(S.lib, {{ tab: "ALL", group: "all" }}, {json.dumps(lib)});
            return libList(libModel()).map((e) => e.id);""")
        self.assertEqual(ids({"sort": "average"}), [2, 1, 3])  # no average goes last
        self.assertEqual(ids({"sort": "average", "average": [80, 100]}), [2])
        self.assertEqual(ids({"sort": "average", "average": [0, 75]}), [1])  # no average isn't a low one
        # The reverse button: lowest first, and no average still goes last.
        self.assertEqual(ids({"sort": "average", "average": "all", "rev": True}), [1, 2, 3])
        self.assertEqual(ids({"sort": "title", "rev": True}), [3, 2, 1])

    def test_popularity_sorts_and_formats(self):
        entries = [{"id": 1, "title": "A", "popularity": 120000, "status": "PLANNING"},
                   {"id": 2, "title": "B", "popularity": 950000, "status": "PLANNING"},
                   {"id": 3, "title": "No pop", "popularity": None, "status": "PLANNING"}]
        res = run_js(f"""
            S.data = {{ shows: [], spine: {{ entries: {json.dumps(entries)}, untracked: [] }} }};
            const ids = (lib) => {{ Object.assign(S.lib, {{ tab: "ALL", group: "all", rev: false }}, lib); return libList(libModel()).map((e) => e.id); }};
            return {{
                desc: ids({{ sort: "popularity" }}),
                asc: ids({{ sort: "popularity", rev: true }}),
                fmt: [850, 1000, 1540, 99950, 584123, 999500, 1240000].map(fmtPop),
            }};""")
        self.assertEqual(res["desc"], [2, 1, 3])  # most popular first, blanks last
        self.assertEqual(res["asc"], [1, 2, 3])  # least popular first, blanks still last
        self.assertEqual(res["fmt"], ["850", "1k", "1.5k", "100k", "584k", "1M", "1.2M"])
        self.assertIn('["popularity", "Popularity"]', APP)
        self.assertIn('popularity: ["Most popular first", "Least popular first"]', APP)

    def test_a_filter_change_moves_the_cards(self):
        """TODO 210: every filter, the sort and the reverse button move the wall
        to its new answer: what stays glides, what goes leaves (cardFlow, PC);
        phones replay the opening animation. A range moves as you drag."""
        flow = APP[APP.index("function cardFlow("):APP.index("function paintWall(")]
        self.assertIn("if (!fxOn() || !w?.isConnected) return paint();", flow)  # Motion off: just the answer
        self.assertNotIn('fill: "both"', flow)  # no card keeps a layer of its own (TODO 333)
        wall = APP.split("function paintWall(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('!mq("(pointer:coarse)")', wall.split("const flow = ", 1)[1].split(";", 1)[0])
        self.assertIn('rngFrame = setTimeout(() => { paintWall("live");', APP)
        self.assertIn("filt: (v, t) => { S.lib[t.dataset.k] = v; saveLib(); if (t.dataset.k === \"group\") { S.fadeNext = true; return render(); } paintWall(true);", APP)
        self.assertIn("srev: () => { S.lib.rev = !S.lib.rev; saveLib(); paintWall(true);", APP)
        self.assertIn('if (e.target.closest?.(".rng input")) { clearTimeout(rngFrame); saveLib(); if (e.target.closest(".fsheet")) return fltRepaint(); paintWall(true);', APP)
        self.assertNotIn("saveLib(); paintWall(); syncFilters();", APP)

    def test_a_side_list_filter_stays_open_and_clears_alone(self):
        """A repaint (a poll, another list) used to shut the filter you had open."""
        self.assertIn('open = lib && fltOpen.has(k) && isRail();', APP)
        self.assertIn('<button class="fdx" data-a="foff" data-v="${k}"', APP)
        self.assertIn("if (inRailFold(d)) { if (except !== null) foldGo(d, false); continue; }", APP)  # a click elsewhere isn't eaten for it
        self.assertIn(".fdx{display:none}", CSS)  # narrow windows and phones have their own ways


class Library(unittest.TestCase):
    """TODO 60 step 4: list tabs + side places, glass filter chips, poster
    cards with source/score tags, Needs a look match cards, calm hover art."""
    def test_library_shape(self):
        self.assertIn('l: "On disk only"', APP)
        self.assertIn('l: "Needs a look"', APP)
        self.assertIn('<button class="card mcard" style="--i:${Math.min(i, 24)}" data-a="mopen"', APP)
        self.assertIn('data-a="match" data-v="${esc(s.id)}"${m.busy ? " disabled" : ""}>${ph ? "" : ico("check")}<span>Yes, that\'s it</span>', APP)
        # The background waits for a rest on the poster; the accent follows at once.
        self.assertIn('accentFrom(art.blur, art.color);', APP)
        self.assertIn('}, 450) };', APP)


class LibrarySideList(unittest.TestCase):
    """Library polish (Elias picked mockup B, 2026-11-06): on a PC the lists,
    chores and genres sit in a side list; ranges hide behind chips; narrow
    windows and touch keep the tabs and the filter sheet."""
    def test_side_list(self):
        self.assertIn('<div class="libg">${isPhone() ? "" : libRail(m, sum, loading)}<div class="lmain">', APP)
        self.assertIn('head(`On ${here()}`)', APP)
        self.assertIn('data-a="rescan" title="Look for new files and fetch missing metadata">', APP)
        self.assertIn('${fdrop("year", cap("year"), frng("year"', APP)
        # the filters sit in the side list on a PC; genres open in place like them (Elias, 2026-11-08)
        self.assertIn('${rail ? "" : filterCtl()}', APP)
        self.assertIn('head("Filter") + `<div class="lflt"', APP)
        self.assertIn('return fdrop("genres", "Genres", `<div class="fchips lgen"', APP)
        # a genre picked in one place shows as picked in the other, and the row says how many
        self.assertIn('for (const b of $$(`[data-a=genre][data-v="${CSS.escape(v)}"]`))', APP)
        self.assertIn('gd.querySelector(".fdb b").textContent = genLabel();', APP)
        block = CSS[CSS.index("/* ───────── Library side list"):]
        self.assertIn("@media (min-width:1001px) and (not (pointer:coarse)){", block)
        # show/sort stay lit while their list is open, not by the focus a closing click leaves (Elias, 2026-11-07)
        self.assertIn('sel.closest(".fl")?.classList.add("ddon");', APP)
        self.assertIn('ddSel.closest(".fl")?.classList.toggle("ddon", false);', APP)
        self.assertIn(".lib2 .lmain .filters .fl.ddon{background:rgba(255,255,255,.06)}", block)
        self.assertNotIn(".lmain .filters .fl:focus-within", block)
        # a click in the side list neither replays the heading's rise nor scrolls the list back up
        self.assertIn(".lib2 .lmain .filters{padding:0;animation:none}", block)
        self.assertIn("#app.nav-in .lib2 .lmain .filters{animation:rise", block)
        self.assertIn("if (railTop) { const r = $(\".lnav\"); if (r) r.scrollTop = railTop; }", APP)
        # source / format / airing open in place as chips in the side list, no popup
        self.assertIn('const filterCtl = (cap = (t) => t) => { const o = FOPTS(); return `${fchoice("src", cap("source"), o.src, srcLocked())}', APP)
        # several can be picked (Elias, 2026-11-12); the list stays open on a phone too
        self.assertIn('const FMULTI = new Set(["src", "fmt", "air"]);', APP)
        self.assertIn('S.lib[k] = next.length ? next : "all";', APP)
        self.assertIn('(multi ? opts.filter(([v]) => v !== "all") : opts)', APP)  # nothing ticked = any, no "any" row
        self.assertIn('if (k === "group" || isPhone()) { fltRepaint(); return; }', APP)  # phones: the sheet stays on its page (TODO 239)
        self.assertIn(".lib2 .filters>.fdrop .fpanel{display:none;position:absolute;", CSS)
        self.assertIn('data-a="fpick" data-k="${k}"', APP)
        self.assertIn('<button class="fopt${on ? " on" : ""}"', APP)  # one option per row, not pills
        # the drop-down list: unified glass card (no redundant ddcap header), hung from a right-hand chip's right edge
        self.assertNotIn('<div class="ddcap">', APP)
        self.assertIn('if (right && !first) m.style.left = Math.max(10, box.right / z - m.offsetWidth) + "px";', APP)
        self.assertIn(".fdrop,.fpanel{display:contents}", block)  # the phone sheet shows the sliders themselves


class Journal(unittest.TestCase):
    """TODO 60 step 5: History + Stats are one page (Journal, key 3); the old
    #history / #stats links still open it."""
    def test_journal(self):
        self.assertIn('const TABS = [["home", "Home"], ["library", "Library"], ["browse", "Browse"], ["history", "Journal"], ["week", "Calendar"]];', APP)
        self.assertIn('const J_RANGES = [["7d", "This week"], ["1mo", "Month"], ["1y", "Year"], ["all", "All time"]];', APP)
        self.assertIn('if (!embed) return Hist();', APP)  # #stats lands on the Journal
        self.assertIn('<div class="jside">${most}${genres}${JMonth(all, c(), wait)}${st.side(c())}</div>', APP)  # all time in the same two columns
        self.assertIn('const VIEWS = ["home", "library", "browse", "history", "stats", "year", "settings", "week"];', APP)


class SearchPalette(unittest.TestCase):
    """TODO 60 step 6: one search for library, AniList, settings (switch
    right there) and commands; Settings show one section at a time."""
    def test_palette(self):
        self.assertIn('["VPN in the status line", "privacy", "vpn status icon", "vpn_icon"]', APP)
        self.assertIn('data-a="srsw" data-v="${key}"', APP)
        self.assertIn('if (S.menu === "sr" && keep != null) srRing(keep);', APP)  # touch: no keyboard ring until the arrows are used (TODO 238)
        # the palette opens centred with its own line; the top bar only holds the button
        self.assertIn('function openSearch() { if (S.menu !== "sr") { S.menu = "sr"; ovOpen("sr", () => A.srclose()); paintNav(); } q.focus(); }', APP)
        self.assertIn('if (e.key === "/" && !inInput) { e.preventDefault(); openSearch(); return; }', APP)
        self.assertIn('<div id="pal" role="dialog" aria-label="Search">', HTML)
        self.assertIn('<button class="search" id="srb" data-a="sropen"', HTML)
        self.assertIn('const tabs = setTabs().filter(([k]) => (k !== "phone" || !s.phone || s.android) && (k !== "notify" || !wifiPhone(s)))', APP)
        self.assertIn('<nav class="snav" aria-label="Settings sections"${isPhone() ? "" : \' data-glide="snav"\'}>${isPhone() ? "" : setSearch()}${tabs.map(', APP)
        self.assertIn("r.classList.add(\"flash\")", APP)


class SettingsLayout(unittest.TestCase):
    """Decision 61, re-sorted in 73: eleven plain sections, a find box on top."""
    def test_every_setting_points_at_a_section_that_exists(self):
        tabs = set(re.findall(r'\["(\w+)", "[^"]+", "(?:Watching|Your hub|Accounts|PC)"\]', APP))
        self.assertEqual(tabs, {"player", "subs", "skipping", "online", "appearance", "performance", "library", "notify", "privacy", "anilist", "phone", "data"})
        index = APP[APP.index("const SETTINGS_INDEX = ["):APP.index("const SET_TABS")]
        used = set(re.findall(r'\["[^"]+", "(\w+)", "', index))
        self.assertTrue(used)
        self.assertEqual(used - tabs, set())

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_a_value_steps_both_ways_and_opens_a_list(self):
        # Decision 73: ‹ value › — the arrows wrap around, the middle is a <select> (the app's own list).
        code = APP[APP.index("const PICK_DEF = "):APP.index("const onoff = ")]
        esc = re.search(r"const esc = .*", APP).group(0)
        js = esc + "\nconst S = {};\nconst ico = (n) => n;\n" + code + '\nconsole.log(pick("Motion", "look", "motion", [["full", "Full"], ["calm", "Calm"], ["off", "Off"]], "full"));'
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20).stdout
        self.assertIn('data-a="look" data-k="motion" data-v="off" aria-label="Motion: previous"', out)
        self.assertIn('data-a="look" data-k="motion" data-v="calm" aria-label="Motion: next"', out)
        self.assertIn('<select class="pkv" data-a="look" data-k="motion" aria-label="Motion">', out)
        self.assertIn('<option value="full" selected>Full</option>', out)
        # an On/Off value saves through the same switch path as before
        self.assertIn('advset: (v, t) => { if (S.settings) setToggle(t.dataset.k, v === "on"); }', APP)
        # the list hangs under the whole ‹ value ›
        self.assertIn('(sel.closest(".fl") || sel.closest(".pk") || sel).getBoundingClientRect()', APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_folder_picker_finds_as_you_type(self):
        # Decision 73: the Settings picker narrows its folders as you type and says how many it shows.
        code = APP[APP.index("const dirName = "):APP.index("function dirRows(p)")]
        js = code + '\nconst p = { dirs: [{ name: "Blue Box" }, { name: "Attack on Titan" }, { name: "Perfect Blue" }], q: " blue " };'
        js += '\nconsole.log(JSON.stringify([dirShown(p).map((d) => d.name), dirCount(p), dirCount({ dirs: p.dirs }), dirName("/mnt/Storage/Anime/"), dirName("C:\\\\Anime\\\\Shows")]));'
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20).stdout
        self.assertEqual(json.loads(out), [["Blue Box", "Perfect Blue"], "2 of 3 folders", "3 folders", "Anime", "Shows"])
        self.assertIn('if (ctx !== "tour") return DirPickBig(ctx, p);', APP)  # the tour keeps its small picker
        for key in ('e.key === "Escape"', 'e.key === "ArrowDown"', 'e.key === "Enter" && inQ', 'e.key === "Backspace" && (!inQ || !t.value)'):
            self.assertIn(key, APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_folder_picker_can_create_folder(self):
        # Tour and Settings folder pickers both offer inline New folder creation via /api/browse/mkdir.
        for fn in ("function DirPickBig(", "function DirPick("):
            start = APP.index(fn)
            chunk = APP[start:APP.index("\n}\n", start)]
            self.assertIn('data-a="dirnewopen"', chunk, fn)
            self.assertIn("${dirNewBar(ctx, p)}", chunk, fn)
        self.assertIn('api("/api/browse/mkdir", { parent: p.path, name: raw })', APP)
        self.assertIn('t.id?.startsWith("dpnew-")', APP)
        code = APP[APP.index("function dirPlaceMatch("):APP.index("function DirPickBig(")]
        js = code + '\nconsole.log(JSON.stringify([dirPlaceMatch("C:\\\\Users\\\\Elias", { path: "C:\\\\" }), dirPlaceMatch("D:\\\\Anime", { path: "C:\\\\" }), dirPlaceMatch("/mnt/Storage/Anime", { path: "/mnt" }), dirPlaceMatch("/mnt2/x", { path: "/mnt" })]));'
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20).stdout
        self.assertEqual(json.loads(out), [True, False, True, False])

    def test_every_indexed_setting_is_a_real_row(self):
        # The find box and the command line point at rows by name: a renamed row must be renamed here too.
        index = APP[APP.index("const SETTINGS_INDEX = ["):APP.index("const SET_TABS")]
        rest = APP.replace(index, "")
        for name in re.findall(r'\["([^"]+)", "\w+", "', index):
            self.assertTrue(f'"{name}"' in rest or f">{name}<" in rest, name)  # a row's name, a group heading or a button
        self.assertNotIn("Sync ratings", APP)  # a row for something not built yet

    def test_no_notice_names_an_old_section(self):
        for old in ("Settings → Playback", "/ Playback", "Settings → mpv", "Data &amp; setup", "Data & setup"):
            self.assertNotIn(old, APP)

    def test_changing_a_setting_keeps_the_page(self):
        # A plain render() rebuilt the page and replayed its entrance on every switch.
        self.assertEqual(re.findall(r'S\.settings = r;[^\n]*render\(\)', APP), [])
        for fn in ("setSave", "remotePaint", "hkSave"):
            self.assertNotIn("render()", fn_src(fn))
            self.assertIn("render(true)", fn_src(fn))

    def test_a_pick_shows_at_once_and_a_refused_one_goes_back(self):
        # Quick clicks add up while the hub is still writing, and only the last answer decides.
        code = re.search(r"const setWait = [\s\S]*?\n(?=const setCtl)", APP).group(0)
        out = node_js("""
const S = { view: "settings", settings: { mpv: { volume: "a" }, update: { channel: "stable" } } }, said = [], calls = [];
const render = () => {}, toast = (m) => said.push(m), setSaved = (k) => said.push("saved " + k), setShake = (k) => said.push("shake " + k);
const setPost = (b) => new Promise((ok) => calls.push((r) => { if (!r.error) S.settings = { mpv: { volume: "a" }, update: { channel: "stable" }, ...r }; ok(r); }));
""" + code + """
(async () => {
  const one = setSave({ mpv_volume: "b" }), two = setSave({ mpv_volume: "c" }), at = [S.settings.mpv.volume];
  calls[0]({ mpv: { volume: "b" } }); await one; at.push(S.settings.mpv.volume, said.length); // the older answer doesn't pull it back
  calls[1]({ error: "no" }); await two; at.push(S.settings.mpv.volume, ...said.splice(0)); // refused: what the hub has
  const three = setSave({ update_channel: "unstable" }); at.push(S.settings.update.channel);
  calls[2]({ update: { channel: "unstable" } }); await three; at.push(S.settings.update.channel, ...said);
  console.log(JSON.stringify(at));
})();""")
        self.assertEqual(out, ["c", "c", 0, "b", "no", "shake mpv_volume", "unstable", "unstable", "saved update_channel"])

    def test_taking_something_away_asks_twice_or_can_be_undone(self):
        for act in ("rmtdel", "fontdel", "aniout"):
            i = APP.index(f"  {act}: async (v, t) => {{")
            self.assertIn("askTwice(t, ", APP[i:i + 400], act)
        for fn in ("extraRemove", "profileRun", "hkSave"):
            self.assertIn("toastUndo(", fn_src(fn), fn)

    def test_the_phone_keeps_its_plain_buttons(self):
        code = re.search(r"const actBtn = [\s\S]*?const pcTxt = .*", APP).group(0)
        out = node_js("let ph = true; const isPhone = () => ph, ico = (n) => `<svg ${n}>`, esc = String;\n" + code + """
const a = [actBtn("rescan", "refresh", "Rescan"), pcTxt("pc", "phone")]; ph = false;
console.log(JSON.stringify([...a, actBtn("rescan", "refresh", "Rescan"), pcTxt("pc", "phone")]));""")
        self.assertEqual(out, ['<button class="btn" data-a="rescan">Rescan</button>', "phone",
                               '<button class="btn" data-a="rescan"><svg refresh><span>Rescan</span></button>', "pc"])

    def test_a_switch_flips_from_what_it_shows(self):
        # mpv_marks lives in s.mpv.marks, so !S.settings[key] could only ever turn it on.
        self.assertIn('const on = t.getAttribute("aria-checked") !== "true";', APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_find_box(self):
        self.assertIn('id="setq"', APP)
        self.assertIn('if (e.key === "/" && !inInput && $("#setq"))', APP)
        # every word must match, in any order
        code = re.search(r"const setHit = .*", APP).group(0)
        out = subprocess.run(["node", "-e", code + 'console.log(JSON.stringify([setHit(["vpn","warn"],"Warn without VPN"),setHit(["vpn","zzz"],"Warn without VPN")]))'], capture_output=True, text=True, timeout=20)
        self.assertEqual(json.loads(out.stdout), [True, False])

    def test_a_found_setting_jumps_to_its_place(self):
        # TODO 316: every found row gets an arrow to the same row in its own section,
        # found by its place there (two rows can share a name), its fold opened, flashed.
        self.assertIn('box.querySelectorAll(".srow").forEach((r, i) => { r.dataset.si = i; });', APP)
        self.assertIn('data-a="setjump" data-v="${k}" data-i="${r.dataset.si}"', APP)
        self.assertIn("setClear(); S.setTab = v; S.setFlash = +t.dataset.i;", APP)
        self.assertIn('typeof t === "number" ? $$("#app .scol .srow")[t]', APP)
        self.assertIn('(S.setFlash || S.setFlash === 0)', APP)  # the first row is place 0
        self.assertIn(".set2 [data-sec=find] .srow>.sjump{", CSS)


class UsageNotices(unittest.TestCase):
    def test_hidden_buttons_stay_hidden(self):
        # .btn's display beat [hidden]: the remote showed Skip opening all episode (TODO 99).
        self.assertIn(".btn[hidden]{display:none}", CSS)

    def test_every_settings_section_opens_the_same(self):
        # TODO 105: one entrance on the section; none on rows, which only some sections have.
        self.assertIn('$("#app .scol")?.remove()', APP)
        self.assertNotIn("#app.nav-in .srow", CSS)

    def test_connect_asks_before_marking_watched(self):
        # TODO 117, Decision 48.
        self.assertIn("mark_watched: S.rec.mark && recEps() > 0", APP)


class Polish(unittest.TestCase):
    """Elias's notes on the redesign (2026-10-24)."""
    def test_dropdowns_use_the_apps_list(self):
        self.assertIn('<div id="ddm" role="listbox"></div>', HTML)
        self.assertIn('sel.dispatchEvent(new Event("change", { bubbles: true }));', APP)  # actions stay on the <select>

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_match_card_lengths(self):
        """The files' own lengths (played, else measured); "each" only when every file is known and agrees."""
        fn = re.search(r"function lensText\(eps\) \{.*?\n\}\n", APP, re.S).group(0)
        out = run_js(fn + """return [lensText([{duration: 1440}, {length: 1430}]), lensText([{length: 1440}, {}]),
            lensText([{length: 1320}, {length: 1440}]), lensText([{length: 6300}]), lensText([{}, {}])];""")
        self.assertEqual(out, ["24 min each", "24 min", "22–24 min", "1 h 45 min", ""])
        for spot in ("minsOf(ep.duration || ep.length)", "minsOf(x.duration || x.length, e.duration)", "const len = ep.duration || ep.length"):
            self.assertIn(spot, APP)

    def test_show_page_has_no_studio_line(self):
        """Decision 66 (Elias, 2026-11-04: the page looked overloaded): the
        Studio · On lists · Favourites line of Decision 10 is gone."""
        self.assertNotIn("mediafacts", APP)
        self.assertNotIn(".mfacts", CSS)

    def test_show_page_says_all_on_disk(self):
        self.assertIn('allDisk ? (local.length === 1 ? "on disk" : `all ${local.length} on disk`)', APP)

    def test_show_page_blurs_its_banner(self):
        self.assertIn("blur: e?.banner || p?.banner || e?.poster || p?.poster", APP)

    def test_range_value_sits_after_the_track(self):
        # A pill sizes to its value; the slider stays put under the finger.
        self.assertIn('<div class="rt">${inp(0, a, "from")}${inp(1, b, "to")}</div><b class="rv">', APP)
        self.assertIn("field-sizing:content", CSS)

    def test_library_hover_skips_the_colour_fade(self):
        self.assertIn('document.documentElement.classList.add("amb-now")', APP)
        self.assertIn("html.amb-now{transition:none}", CSS)

    def test_episode_menu(self):
        self.assertIn('res ? `Resume at ${fmtTime(ep.position)}` : "Play", "↵"', APP)
        self.assertIn('cmRow("playstart", id, "undo", "Play from the start", "B")', APP)
        self.assertIn('cmRow("srcfix", "", "search", local ? "Wrong online episodes?" : "Wrong episode?")', APP)
        self.assertIn("if (fromStart) body.from_start = true;", APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_episode_menu_disk_and_online_labels(self):
        """A slot on disk + online names the language on both online rows and
        clarifies that Wrong online episodes? fixes the online match, not disk."""
        cm_items = re.search(r"function cmItems\([^)]*\) \{.*?\n\}\n", APP, re.S).group(0)
        out = run_js("""
            const S = { data: {}, sel: null, settings: {} };
            const resumable = (ep) => !!ep.duration && ep.position / ep.duration > 0.01 && (!ep.watched || ep.position / ep.duration < 0.92);
            const fmtTime = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
            const esc = (s) => String(s);
            const selKey = () => "fr:1";
            const cmOther = () => "";
            const dlWhere = () => "local";
            const dmgOf = () => null;
            const cmRow = (a, v, icon, label, key = "", extra = "", attrs = "") => ({ a, v, icon, label, key, attrs });
        """ + cm_items.replace('.map((g) => g.join("")).join(\'<div class="sep"></div>\')', '.flat().filter((r) => typeof r === "object")') + """
            const ep = { watched: true, position: 945, duration: 1485 };
            return {
                diskDub: cmItems({ id: "loc:11", ep, files: [{ label: "default" }], verId: "loc:11", online: true, onlineId: "stream:1:11", mode: "dub", other: "sub", local: true, dl: false, fix: true }),
                diskSub: cmItems({ id: "loc:11", ep, files: [{ label: "default" }], verId: "loc:11", online: true, onlineId: "stream:1:11", mode: "sub", other: "dub", local: true, dl: false, fix: true }),
                onlineOnly: cmItems({ id: "stream:1:11", ep, files: [], verId: null, online: true, onlineId: "stream:1:11", mode: "dub", other: "sub", local: false, dl: true, fix: true }),
            };
        """)
        labels = lambda rows: [(r["label"], r["key"], r["a"], r["attrs"]) for r in rows]
        self.assertIn(("Play dubbed online", "O", "playmode", 'data-m="dub"'), labels(out["diskDub"]))
        self.assertIn(("Play subbed online", "A", "playmode", 'data-m="sub"'), labels(out["diskDub"]))
        self.assertIn(("Wrong online episodes?", "", "srcfix", ""), labels(out["diskDub"]))
        self.assertIn(("Play subbed online", "O", "playmode", 'data-m="sub"'), labels(out["diskSub"]))
        self.assertIn(("Play dubbed online", "A", "playmode", 'data-m="dub"'), labels(out["diskSub"]))
        self.assertNotIn("Play online", [r["label"] for r in out["diskDub"]])
        self.assertIn(("Play subbed", "A", "playmode", 'data-m="sub"'), labels(out["onlineOnly"]))
        self.assertIn(("Wrong episode?", "", "srcfix", ""), labels(out["onlineOnly"]))

    def test_rewatch_tiles_show_the_stop_point(self):
        self.assertIn("(!ep.watched || ep.position / ep.duration < 0.92)", APP)  # mirrors player.resume_args
        self.assertIn("watched: done && !part", APP)
        self.assertEqual(APP.count('done && !part ? "watched" : ""'), 2)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_episode_menu_watched_and_progress_states(self):
        """A watched episode paused halfway behaves as in-progress in the menu:
        Mark as watched (clears the stop point back to watched) + Reset progress
        (unwatches), never Mark as unwatched; a finished episode hides Reset progress."""
        cm_items = re.search(r"function cmItems\([^)]*\) \{.*?\n\}\n", APP, re.S).group(0)
        out = run_js("""
            const S = { data: {}, sel: null, settings: {} };
            const resumable = (ep) => !!ep.duration && ep.position / ep.duration > 0.01 && (!ep.watched || ep.position / ep.duration < 0.92);
            const fmtTime = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
            const esc = (s) => String(s);
            const selKey = () => "fr:1";
            const cmOther = () => "";
            const dlWhere = () => "local";
            const dmgOf = () => null;
            const cmRow = (a, v, icon, label, key = "", extra = "", attrs = "") => ({ a, v, icon, label, key, attrs });
        """ + cm_items.replace('.map((g) => g.join("")).join(\'<div class="sep"></div>\')', '.flat().filter((r) => typeof r === "object")') + """
            const call = (ep, extra = {}) => cmItems({ id: "loc:1", ep, files: [{ label: "default" }], verId: "loc:1", online: false, onlineId: null, mode: "sub", other: "dub", local: true, dl: false, fix: false, ...extra });
            return {
                watchedHalf: call({ watched: true, position: 685, duration: 1485 }),
                watchedDone: call({ watched: true, position: 1485, duration: 1485 }),
                watchedZero: call({ watched: true, position: 0, duration: 1485 }),
                unwatchedHalf: call({ watched: false, position: 685, duration: 1485 }),
                unwatchedZero: call({ watched: false, position: 0, duration: 1485 }),
                rewatchPending: call({ watched: true, position: 0, duration: 1485 }, { watched: false }),
            };
        """)
        labels = lambda rows: [(r["label"], r["a"], r["attrs"]) for r in rows]
        self.assertIn(("Resume at 11:25", "playep", ""), labels(out["watchedHalf"]))
        self.assertIn(("Mark as watched", "mark", 'data-w="true" data-warn="1"'), labels(out["watchedHalf"]))
        self.assertIn(("Reset progress", "reset", 'data-warn="1"'), labels(out["watchedHalf"]))
        self.assertNotIn("Mark as unwatched", [r["label"] for r in out["watchedHalf"]])
        for key in ("watchedDone", "watchedZero"):
            self.assertIn(("Mark as unwatched", "mark", 'data-w="false" data-warn="1"'), labels(out[key]))
            self.assertNotIn("Reset progress", [r["label"] for r in out[key]])
            self.assertNotIn("Mark as watched", [r["label"] for r in out[key]])
        self.assertIn(("Mark as watched", "mark", 'data-w="true" data-warn="1"'), labels(out["unwatchedHalf"]))
        self.assertIn(("Reset progress", "reset", 'data-warn="1"'), labels(out["unwatchedHalf"]))
        self.assertIn(("Mark as watched", "mark", 'data-w="true" data-warn="1"'), labels(out["unwatchedZero"]))
        self.assertNotIn("Reset progress", [r["label"] for r in out["unwatchedZero"]])
        self.assertIn(("Mark as watched", "mark", 'data-w="true" data-warn="1"'), labels(out["rewatchPending"]))
        self.assertNotIn("Reset progress", [r["label"] for r in out["rewatchPending"]])

    def test_downloads_list(self):
        # TODO 312 / Decision 116: the pop-up keeps Clear finished, adds Retry and Play
        self.assertIn('<button class="dqa" data-a="dlclear">Clear finished</button>', APP)
        self.assertIn('data-a="dlretry"', APP)
        self.assertIn('data-a="dlplay"', APP)
        self.assertNotIn('data-a="dlopen"', APP)
        # the running numbers are patched in place, not rebuilt every poll
        self.assertIn('.replaceAll("@DW@", dn.w).replaceAll("@DN@", dn.n).replaceAll("@DM@", esc(dn.m))', APP)
        # a finished download plays its own file, not the online copy
        play = APP[APP.index("  dlplay: (v) => {"):APP.index("  dlretry:")]
        self.assertIn("eps.find((x) => !streamEp(x)) || eps[0]", play)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_downloads_popup_rows(self):
        code = APP[APP.index("const dlKey = "):APP.index("/* What changed since the last paint")]
        stub = """
const S = { data: { stream_ready: true, spine: { entries: [{ id: 1, title: "Air", banner: "b1", poster: "p1", color: "#50aee4" }, { id: 2, title: "Film", format: "MOVIE" }, { id: 3, title: "Old" }] } } };
let JOBS = [];
const dlJobs = () => JOBS, dlWhere = () => "local", esc = (x) => String(x), ico = (n, c) => `<i class="${c || n}"></i>`, cssUrl = (u) => `url(${u})`;
const showById = () => null, allShows = () => [], colorOfId = () => null, accentGet = () => "follow", hexAccent = (c) => c && "hsl(1 2% 3%)", mq = () => false, isPhone = () => false, epCode = (sea, ep) => "E" + ep.number, streamEp = (ep) => ep.id.startsWith("stream:");
let NEXT = [];
const keepWatching = () => NEXT.map((id) => ({ s: { title: "Air", poster: "p1" }, t: { ep: { id, number: 4 }, sea: {} } }));
"""
        run = """
const j = (id, mid, token, status, extra = {}) => ({ id, media_id: mid, token, status, show: ["", "Air", "Film", "Old"][mid], percent: 0, ...extra });
const out = {};
JOBS = [j(1, 3, "2", "done"), j(2, 2, "1", "failed", { error: "No links" }), j(3, 1, "3", "running", { percent: 46.6, size: "412 MiB", eta: "02:13" }), j(4, 1, "4", "queued"), j(5, 1, "5", "cancelled"), j(6, 3, "1", "done")];
out.busy = dlPop(); out.nums = dlNums(dlView().lead);
JOBS = [j(1, 2, "1", "failed", { error: "No links" }), j(2, 2, "1", "queued")];
out.retried = dlView().list.map((x) => x.id);
JOBS = [j(1, 3, "2", "done")]; out.allDone = dlPop();
JOBS = []; out.empty = dlPop();
NEXT = ["stream:1:4", "file9"]; out.next = dlPop(); NEXT = [];
JOBS = [j(10, 1, "1", "running", { percent: 12 }), j(11, 1, "2", "queued"), j(12, 1, "3", "queued"), j(13, 1, "4", "queued"), j(14, 1, "5", "queued"), j(15, 1, "6", "failed", { error: "No links" })];
out.manyFolded = dlPop();
dlFold.set(1, false);
out.manyExpanded = dlPop();
console.log(JSON.stringify(out));
"""
        out = node_js(stub + code + run)
        busy = out["busy"]
        # the running one is the head, never a row too
        self.assertIn('<span class="dqc">Now · Episode 3</span><h3>Air</h3>', busy)
        self.assertNotIn('data-k="1:3"></div>', busy)
        self.assertEqual(busy.count('class="dqr'), 4)
        # cancelled ones are gone; shows still downloading come first, then the newest finished
        self.assertNotIn("Episode 5", busy)
        self.assertLess(busy.index('data-g="1"'), busy.index('data-g="3"'))
        self.assertLess(busy.index('data-g="3"'), busy.index('data-g="2"'))  # Old finished last (job 6)
        self.assertIn('data-a="dlretry" data-v="2:1"', busy)
        self.assertIn('<small class="why">No links</small>', busy)
        self.assertIn('>Movie<', busy)  # a film's one episode
        self.assertIn('data-a="dlplay" data-v="3:2"', busy)
        self.assertIn("<small>2 episodes</small>", busy)
        self.assertIn('style="--acc:hsl(1 2% 3%)"', busy)  # the running show's colour
        self.assertEqual(out["nums"], {"w": 46.6, "n": 46, "m": "412 MiB · 02:13 left"})
        # a retry replaces its failure: one row per episode
        self.assertEqual(out["retried"], [2])
        # nothing running: the big title; nothing at all: say so
        self.assertIn("<h2>Downloads</h2>", out["allDone"])
        self.assertIn('data-a="dlclear"', out["allDone"])
        self.assertIn("Nothing downloading.", out["empty"])
        self.assertNotIn('data-a="dlclear"', out["empty"])
        # ... and offers the next online episodes to keep; one that is a file already isn't offered
        self.assertEqual(out["next"].count("dqr nxt"), 1)
        self.assertIn('data-a="dlmany" data-v="1" data-eps="["4"]"', out["next"])
        # > 3 episodes in one show start collapsed with a status summary; tapping expands all rows
        self.assertIn('class="dqg folded" data-g="1"', out["manyFolded"])
        self.assertIn('data-a="dlfold" data-v="1" aria-expanded="false"', out["manyFolded"])
        self.assertIn('<small class="bad">1 failed · 4 waiting</small>', out["manyFolded"])
        self.assertEqual(out["manyFolded"].count('class="dqr'), 0)
        self.assertIn('aria-expanded="true"', out["manyExpanded"])
        self.assertIn("<small>5 episodes</small>", out["manyExpanded"])
        self.assertEqual(out["manyExpanded"].count('class="dqr'), 5)
        self.assertIn('data-a="dlcancelmany" data-v="11,12,13,14"><span>Cancel 4 waiting</span></button>', out["manyExpanded"])
        self.assertIn('data-a="dlcancelall"><span>Cancel all</span></button>', out["manyFolded"])
        self.assertNotIn('data-a="dlcancelall"', out["allDone"])

    def test_cancel_all_asks_once_in_place(self):
        # it throws away half-downloaded files: the PC's button turns into the question, a second click does it
        code = APP[APP.index("  dlcancelall: "):APP.index("/* A finished download plays")]
        out = node_js(fn_src("dlSure") + """
const cls = new Set(), said = [], ran = [];
const t = { textContent: "Cancel all", isConnected: true, classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c) } };
const dlView = () => ({ list: [{ id: 1, live: 1 }, { id: 2, live: 1 }, { id: 3 }] }), dlLive = (j) => j.live, lblRoll = (b, x) => said.push(x), setTimeout = () => {};
let phone = false; const isPhone = () => phone;
const A = {""" + code + """ dlcancelmany: (v) => ran.push(v) };
A.dlcancelall("", t); const first = ran.length; A.dlcancelall("", t);
cls.clear(); phone = true; A.dlcancelall("", t);
console.log(JSON.stringify({ first, said, ran }));""")
        self.assertEqual(out, {"first": 0, "said": ["Stop 2 downloads?"], "ran": ["1,2", "1,2"]})

    def test_command_keys_match_the_tabs(self):
        # Journal and Calendar still said 3 and 4 after Browse became the third tab
        tabs = [n for _, n in re.findall(r'\["(\w+)", "(\w+)"\]', re.search(r"const TABS = (.*);", APP).group(1))]
        shown = dict(re.findall(r'\["Go to (\w+)", [^\]]*?"(\d)"[,\]]', APP))
        self.assertEqual(shown, {n: str(i + 1) for i, n in enumerate(tabs)})

    def test_journal(self):
        # built on AniList activity when connected (what you watched anywhere), else this device
        self.assertIn('api("/api/journal")', APP)
        self.assertIn('"watched episode": "watch", "rewatched episode": "watch", completed: "finish"', APP)
        self.assertIn('if (e.kind === "watch" && g && g.kind === "watch" && g.day === key && g.key === e.key) { g.more.push(e); continue; }', APP)
        self.assertIn('${jBars(bars, "days")}', APP)  # the band's day bars, as before
        self.assertIn('const eps = kind === "watch" && a.from != null ? a.to - a.from + 1 : 0;', APP)  # only what AniList says, never estimated
        self.assertNotIn("e.mins", APP)
        self.assertIn('<div class="tlg">', APP)  # history as a two-column grid (uses the width)
        self.assertIn("const T = jTotals()", APP)  # an AniList journal first: the big numbers are your AniList totals
        self.assertIn("#status:before{", CSS)  # the bar isn't a backdrop root: its pop-ups blur what's behind them
        self.assertIn("align-items:center}", CSS.split(".jr2 .tabs button{", 1)[1].split("\n", 1)[0])

    def test_library_hover_fades_in_steps(self):
        self.assertIn("if (root.classList.contains(\"amb-now\")) return ambFade(c);", APP)

    def test_tour_lets_you_pick_the_player(self):
        """Every look the hub offers has a drawing in the tour, and the phone
        page's filter still points at the phone page."""
        from animehub import settings
        for look in settings.PLAYER_LOOKS:
            self.assertIn(f"  {look}: () => `<div class=\"lkv {look}\">", APP)
        self.assertIn('["Pick your player", "", tourLooks(s)]', APP)
        self.assertIn("pages.filter((_, i) => i !== 5)", APP)
        self.assertIn('{ mpv_design: "on", mpv_look: v }', APP)
        # Elias (v0.5 Windows pass): no fullscreen/smooth page in the tour; Settings → mpv keeps both
        self.assertNotIn("tourMpv(", APP)
        self.assertNotIn('["Your mpv settings"', APP)

    def test_motion_always_ignores_the_system(self):
        """Elias (v0.5 Windows pass): Windows had Animation effects off, so
        nothing moved. Motion "Always" moves anyway: every reduced-motion rule
        and reduceMotion() leave it alone."""
        import re
        blocks = re.findall(r"@media \(prefers-reduced-motion:reduce\)\{(.*?)\}\}", CSS)
        self.assertEqual(len(blocks), 10)
        for block in blocks:
            for rule in block.split("}"):
                for sel in rule.split("{")[0].split(","):
                    if sel.strip():
                        self.assertTrue(sel.strip().startswith(":root:not([data-motion=always]) "), sel)
        self.assertIn('return m === "off" || (m !== "always" && matchMedia("(prefers-reduced-motion:reduce)").matches);', APP)
        self.assertEqual(APP.count("prefers-reduced-motion"), 2)  # reduceMotion() and the Motion row's words
        self.assertIn('["off", "Off"], ["always", "Always"]], "Motion")', APP)

    def test_tour_picks_the_banner_look(self):
        """Elias: Sharper banners in the tour is Off, Natural or Digital art, one pick."""
        fn = APP[APP.index("function tourTools("):APP.index("function tourFound(")]
        self.assertIn('pick("Sharper banners", "tourup", null, [["off", "Off"], ["natural", "Natural"], ["digital", "Digital art"]]', fn)
        self.assertIn('v === "off" ? { upscale_banners: false } : { upscale_banners: true, upscale_style: v }', APP)

    def test_tour_folder_says_what_it_found(self):
        """An empty folder isn't "a problem" (Elias, v0.5 Windows pass), and the
        state is read again after the library was: right after a pick it
        still said "unconfigured"."""
        fn = APP[APP.index("function folderLine("):APP.index("function tourLooks(")]
        self.assertIn('"No shows in it yet. New ones show up by themselves."', fn)
        self.assertIn('if (st !== "ok") return "Looking in this folder…";', fn)
        self.assertIn('${eps} episode${eps === 1 ? "" : "s"}', fn)  # "1 episodes" (v0.5 cold run)
        self.assertNotIn("There is a problem with this folder", APP)
        self.assertIn('srow("Library folder", folderLine(s, n, eps),', APP)
        self.assertIn('srow("Your files", folderLine(s, n),', APP)  # the Android tour
        for name in ("async function dirSet(", "async function extraAdd("):
            body = APP[APP.index(name):APP.index("\n}\n", APP.index(name))]
            self.assertLess(body.index("await refreshAndWatch();"), body.rindex("await loadSettings();"))

    def test_wide_settings_centring_leaves_dialogs_alone(self):
        """From 2400 px the Settings page centres; a dialog's body is .set2 too
        and shrank to its rows, centred (the tour on QHD at 100 %)."""
        self.assertIn("@media (min-width:2400px){\n  .set2:not(.dlb){max-width:1248px;margin-inline:auto}\n}", CSS)

    def test_a_pick_in_mark_what_you_watched_does_not_reload_it(self):
        """TODO 319: a pick, "all:" or the On/Off switch changed the whole
        dialog (rows rose in again, the list jumped to the top); it updates
        in place now. On a phone it never says "This PC"."""
        paint = APP.split("function paintModal(", 1)[1].split("\nfunction ", 1)[0]
        self.assertIn('m.t === "rec") && !focus) dlgPicks(dlg, () => morphHTML(dlg, body));', paint)
        for act in ("recset", "recall", "recmark"):
            self.assertRegex(APP, act + r": \([^)]*\) => \{[^\n]*paintModal\(\); \}")
        rec = APP.split("function Rec()", 1)[1].split("\nfunction ", 1)[0]
        self.assertNotIn("This PC", rec)
        self.assertNotIn("this PC", rec)
        self.assertNotIn("this pc", rec)
        self.assertIn('S.settings?.android ? (cap ? "This phone" : "this phone")', APP)

    def test_a_tour_setting_does_not_reload_the_dialog(self):
        """A switch or card updates in place; only a new page animates."""
        self.assertIn('if ((m.t === "tour" || m.t === "aniup" || m.t === "dlsetup" || m.t === "rec") && !focus) dlgPicks(dlg, () => morphHTML(dlg, body));', APP)
        self.assertIn("tourback: () => { S.tour.step--; paintModal(true); }", APP)
        self.assertIn("if (T.step < tourBlocks().length - 1) { T.step++; return paintModal(true); }", APP)

    def test_android_settings_have_no_pc_parts(self):
        """Decision 88: no mpv, library folder, desktop updates or tools on Android."""
        # a paired Wi-Fi phone leaves the same PC parts out (TODO 313 X3-3)
        self.assertIn("if (s.android || wifiPhone(s)) return here + rc + (isPhone() ? \"\" : skipGroup(s)); // the Android app has no mpv", APP)  # here: Play button, once paired (TODO 263)
        self.assertIn("noMpv = s.android || wifiPhone(s)", APP)
        self.assertIn('${noMpv ? "" : `<div class="group"><h3>Subtitle look</h3>', APP)
        self.assertIn('s.android || wifiPhone(s) ? "" : srow("Mark openings and endings"', APP)
        self.assertIn('return `<div class="group"><h3>Termux</h3>', APP[APP.index("if (s.android) {\n    if (s.dl_ready"):])
        self.assertIn('<div class="group dlset"><h3>Downloads</h3>${srow("Download to", dlDesc', APP)  # TODO 249/250: this phone, or the paired PC
        self.assertIn('library: s.android && !s.files_ok ? g("Your files", filesAsk())', APP)
        self.assertIn('DirPick("settings") + (s.android || wifiPhone(s) ? "" : lengthRow(s))', APP)  # no mpv to measure with
        self.assertIn('data: s.android ? g("Updates", updateRows(s))', APP)  # updates in the app (Decision 88)
        self.assertIn("if (S.settings?.android) { location.href = url; return; }", APP)

    def test_the_android_tour(self):
        """Decision 88: no folder, mpv or phone remote pages; Termux setup instead."""
        fn = APP[APP.index("function tourAndroid("):APP.index("function Tour() {")]
        self.assertIn("${termuxBox(s)}", fn)
        self.assertIn("tourSearch(),", fn)
        for pc_only in ("tourTools(", "tourLooks(", "bgRows("):
            self.assertNotIn(pc_only, fn)
        # own files: optional, and only after Android's file access
        self.assertIn('`<div class="path">${libPath("tour", s)}${dirBtn("tour")}</div>`, "wide") + DirPick("tour") : filesAsk()}', fn)
        self.assertIn(": filesAsk()}", fn)
        self.assertIn("if (s.android) return tourAndroid(T, s, a);", APP)

    def test_a_tour_pick_shows_before_it_saves(self):
        """The outline moves on click; a failed save puts the old pick back."""
        fn = APP[APP.index("function tourSave("):APP.index("function finishTour(")]
        self.assertLess(fn.index("apply(S.settings.mpv); paintModal();"), fn.index("setPost(body)"))
        self.assertIn("S.settings = was; paintModal();", fn)
        self.assertIn('t.setAttribute("aria-checked", String(on)); setToggle(v, on);', APP)

    def test_a_new_tour_page_eases_to_its_size(self):
        self.assertIn('dlg.animate([{ width: w0 + "px", height: h0 + "px" }, { width: w1 + "px", height: h1 + "px" }]', APP)

    def test_tour_explains_search(self):
        """Its own page, before the last one, and the phone page keeps its slot."""
        self.assertIn("    tourSearch(),\n    [\"You're set\",", APP)
        pages = APP[APP.index("  return tourPages(["):APP.index("tourSearch(),\n")]
        self.assertEqual(pages.count('\n    ["'), 6)  # TODO 226: a page is [title, note, body]
        self.assertTrue(pages.rstrip().endswith("tourPerf(),"))
        self.assertIn("${bgRows(s)}`],\n    tourPerf(),", pages)

    def test_tour_lists_what_it_found(self):
        self.assertIn('<div class="group"><h3>Found</h3>${tourFound(s, a, n, ok)}</div>', APP)
        self.assertIn('`mpv${s.mpv_version ? " " + s.mpv_version : ""} found`', APP)

    def test_tour_summary_shows_a_running_tool_install(self):
        """Page 4 says "you can keep going": the last page says Installing, not Not found."""
        fn = APP[APP.index("function toolJobRow("):APP.index("function tourFound(")]
        self.assertIn('j.state === "working" && (st === "wait" || st === "working")', fn)
        self.assertIn('dotTxt("Installing…", "live")', fn)
        self.assertIn('toolJobRow(s, "mpv", "Player") || row(', APP)
        self.assertIn('toolJobRow(s, "ani-cli", "Online episodes") || (aniState(s).broken && ', APP)

    def test_home_recommendations(self):
        self.assertIn('api("/api/recommendations")', APP)
        self.assertIn('<h2>Recommended for you</h2>', APP)
        self.assertIn('entrySave(+v, { status: "PLANNING" })', APP)


class Discovery(unittest.TestCase):
    """TODO 11 (Decision 9): one search bar over library + AniList; a hit off
    the lists opens its page, which says so and offers the add."""
    def test_search_and_add(self):
        self.assertIn('api("/api/match-candidates", { query: mine, fuzzy: true })', APP)  # AniList half of the search bar
        self.assertIn("catpick: (v) => {", APP)
        self.assertIn("openFranchise(x.id)", APP)
        self.assertIn("Not on your list yet.", APP)
        self.assertIn('eadd: (v, t) => { t.disabled = true; entryPatch({ status: "PLANNING" });', APP)


class NextSource(unittest.TestCase):
    """TODO 10: the autoplay prompt warns before crossing disk → online;
    the VPN chip follows /api/now's live status, not only reloads."""
    def test_next_prompt_and_live_vpn(self):
        self.assertIn("next: now.next", APP)
        self.assertIn("S.data.vpn = now.vpn;", APP)
        self.assertIn("S.data?.vpn, workShown()]);", APP)  # a VPN change repaints the nav (and background work, TODO 320)
        self.assertIn('addEventListener("focus", () => pollSoon(0));', APP)
        self.assertIn("if (now.next_prompt) maybeNextPrompt(now.next_prompt);", APP)
        self.assertIn('escBtn("nxstop", "Stop here") + go', APP)
        self.assertIn('<button class="btn pri" data-a="nxgo">${noVpn ? "Stream anyway" : "Continue"}', APP)
        self.assertIn('skpBtns("nxgo", "nxno"', APP)  # with AniSkip on: Use / Without AniSkip (D39)
        self.assertIn('if (vpnMoved && now.vpn.active && S.modal?.t === "nxt") vpnThen(A.nxgo);', APP)  # starts by itself once a VPN is up
        self.assertIn("play(id, 0, undefined, true, undefined, true)", APP)  # the popup already showed the VPN state (also the AniSkip yes, D39)
        self.assertIn("const errKey = now.error ? (now.error_id ?? now.error) : null;", APP)
        self.assertIn('toast(now.error, "err")', APP)


class NextAiringAt(unittest.TestCase):
    def test_cache_keeps_airing_at(self):
        media = {"id": 7, "status": "RELEASING", "averageScore": 81, "popularity": 250000, "episodes": 12,
                 "format": "TV", "genres": ["Drama"], "startDate": {"year": 2026}, "title": {"english": "X"},
                 "nextAiringEpisode": {"episode": 5, "timeUntilAiring": 3600, "airingAt": 1_800_000_000}}
        data = {"data": {"User": {"name": "u", "statistics": {"anime": {"episodesWatched": 0, "minutesWatched": 0,
                                                                         "meanScore": 0, "count": 1}}},
                         "MediaListCollection": {"lists": [{"entries": [{"status": "CURRENT", "progress": 4,
                                                                         "media": media}]}]}}}
        cache = anilist.config.ANILIST_CACHE
        cache.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(cache.unlink, missing_ok=True)
        with mock.patch.object(anilist, "load_anilist_username", return_value="u"), \
             mock.patch.object(anilist, "service", return_value="anilist"), \
             mock.patch.object(anilist, "anilist_request", return_value=data):
            out = anilist.anilist_user_data(force=True)
        self.assertEqual(out["entries"][0]["next_episode"], {"number": 5, "in_seconds": 3600, "at": 1_800_000_000})
        self.assertEqual(out["entries"][0]["genres"], ["Drama"])
        self.assertEqual(out["entries"][0]["average"], 81)
        self.assertEqual(out["entries"][0]["popularity"], 250000)
        # An older list cache whose entries lack popularity is not treated as fresh, so it refreshes right away.
        cache.write_text(json.dumps({"user": {"name": "u"}, "entries": [{"id": 7, "average": 81}], "_ts": time.time()}),
                         encoding="utf-8")
        self.assertIsNone(anilist._list_cache_fresh("anilist"))


@unittest.skipUnless(shutil.which("node"), "node not installed")
class NodeChecks(unittest.TestCase):
    """The node:test scripts next to this file (*.cjs: home hero, episode
    tiles, shell zoom) — one subtest per script, so a new .cjs needs no
    wrapper."""
    def test_scripts(self):
        scripts = sorted((support.ROOT / "tests").glob("*.cjs"))
        self.assertTrue(scripts, "no .cjs checks found")
        for script in scripts:
            with self.subTest(script=script.name):
                out = subprocess.run(["node", "--test", str(script)], capture_output=True, text=True, encoding="utf-8", timeout=30)
                self.assertEqual(out.returncode, 0, out.stdout + out.stderr)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class DeviceMarks(unittest.TestCase):
    """TODO 166: episode ticks are this device's own; AniList being further
    along is a small offer on the show page, not a setting."""
    def ahead(self, f, slots, pending=False, fmt="TV", service="AniList"):
        a = APP.index("function aheadLine(")
        code = APP[a:APP.index("\n}\n", a) + 3]
        js = ('const esc = (x) => String(x); const ico = (n) => `<i data-ico="${n}"></i>`;'
              + "const acct = () => %s;" % json.dumps(service) + code + 'console.log(JSON.stringify(aheadLine('
              + json.dumps(f) + "," + json.dumps(pending) + "," + json.dumps({"format": fmt, "slots": slots}) + ")))")
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def slots(self, watched, n=6):
        return [{"number": i, "watched": i <= watched, "local": {"id": f"f{i}"} if i != 5 else None,
                 "online": None} for i in range(1, n + 1)]

    def test_offers_the_episodes_anilist_is_ahead_by(self):
        out = self.ahead({"progress": 4}, self.slots(1))
        self.assertIn("AniList is at ep 4", out)
        self.assertIn('data-v="[2,3,4]"', out)
        self.assertIn('class="lnk" data-a="frahead"', out)  # Decision 67: the line's own link, in the accent
        self.assertIn("catch up to ep 4", out)

    def test_an_episode_with_no_source_is_left_out(self):
        self.assertIn('data-v="[4,6]"', self.ahead({"progress": 6}, self.slots(3)))

    def test_quiet_when_in_step_or_not_from_anilist(self):
        self.assertEqual(self.ahead({"progress": 3}, self.slots(3)), "")
        self.assertEqual(self.ahead({"progress": 0}, self.slots(0)), "")
        self.assertEqual(self.ahead({"progress": 4, "local": True}, self.slots(0)), "")
        self.assertEqual(self.ahead({"progress": 4}, self.slots(0), pending=True), "")

    def test_movie(self):
        out = self.ahead({"progress": 1}, self.slots(0, 1), fmt="MOVIE")
        self.assertIn("watched on AniList", out)

    def test_lists_reload_the_page_when_they_arrive(self):
        """Decision 75 (Elias: switching left "still loading" up until a
        manual reload): /api/now's list stamp reloads the page, and the
        library's note shows the steps with a bar."""
        self.assertIn("if (!now.playing) listsWatch(now.lists);", APP)

    def load_state(self, loading, service="mal"):
        fn = re.search(r"function listLoadState\(\) \{.*?\n\}\n", APP, re.S).group(0)
        return run_js(f"S.ani = {{ service: {json.dumps(service)} }}; S.lists = {{ loading: {json.dumps(loading)} }};\n{fn}\nreturn listLoadState();")

    def test_list_loading_line_shows_the_real_count(self):
        """TODO 191 (Elias picked mockup A): while the lists load, the side
        list holds their place with a quiet line — the real count, no guesses."""
        t = self.load_state({"step": "match", "done": 100, "total": 200})
        self.assertEqual((t["what"], t["count"], t["pct"]), ("matching shows", "100 / 200", 50))
        self.assertIn("MyAnimeList", t["tip"])
        t = self.load_state({"step": "list", "done": None, "total": None}, service="anilist")
        self.assertEqual((t["what"], t["count"], t["pct"]), ("reading list", "", None))
        self.assertEqual(self.load_state(None)["what"], "loading")

    def test_list_loading_sits_where_the_lists_land(self):
        """TODO 191: placeholder rows in the side list, not a box over the page."""
        self.assertIn('<div class="lghost"', APP)
        self.assertNotIn("note-bar listnote", APP)
        self.assertIn("for (const n of $$(\".lload:not(.mload)\")) loadPatch(n, listLoadState());", APP)
        self.assertIn(".lnav>button[data-land]", CSS)

    def meta_state(self, d):
        fn = re.search(r"function metaLoadState\(d = S.data\) \{.*?\n\}\n", APP, re.S).group(0)
        return run_js(f"{fn}\nreturn metaLoadState({json.dumps(d)});")

    def test_metadata_line_shows_the_real_count(self):
        """TODO 199 (Elias: same as the lists' line): the metadata pass shows
        done / total with a bar, and the show it is on under the bar."""
        t = self.meta_state({"meta_pending": 1, "meta_total": 4, "meta_current": "Mugen Train"})
        self.assertEqual((t["count"], t["pct"], t["now"]), ("3 / 4", 75, "Mugen Train"))
        t = self.meta_state({"meta_pending": 2})  # an older hub without the total
        self.assertEqual((t["count"], t["pct"]), ("0 / 2", 0))

    def test_metadata_line_sits_in_the_side_list(self):
        """TODO 199: no bar over the page; on the PC it is the line under the
        side list's title, whose room is always there."""
        self.assertNotIn("note-bar metanote", APP)
        self.assertIn('<h1 class="hd">Library</h1>${scanLine()}</div>', APP)  # nothing comes or goes: the side list never jumps (Elias)
        self.assertNotIn("libRail(m, sum, loading, fetching)", APP)
        self.assertIn('<div class="lload mload inl">', APP)

    def scan(self, body):
        code = APP[APP.index("function scanView() {"):APP.index("const SCAN_TIP")] + re.search(r"async function libScan\(\) \{.*?\n\}\n", APP, re.S).group(0)
        return run_js("""
          const epTotal = (x) => x.n, here = () => "the PC", scanNote = () => null, fxOn = () => false, isRail = () => true;
          const metaLoadState = (d = S.data) => ({ now: d.meta_current, count: "1 / 4", pct: 25, tip: "t" });
          const seen = [], toast = () => {}, $ = () => ({}), sleep = async () => {}, scanPaint = () => seen.push(scanView().text);
          let after = 10, up = true; const libCounts = (f) => f(), reload = async () => { S.data = { shows: [{ n: after }] }; };
          const refreshAndWatch = async () => up, api = async () => ({});
          S.view = "library"; S.scan = null; S.data = { shows: [{ n: 10 }] };
          """ + code + "return (async () => {" + body + "})();")

    def test_rescan_says_what_it_found(self):
        """The line under the title goes: count, looking, the result, the new
        count. A figure is only ever the difference of two real counts."""
        out = self.scan("""
          const run = async (n, ok = true) => { after = n; up = ok; seen.length = 0; await libScan(); return [...seen]; };
          return [await run(12), await run(12), await run(11), await run(11, false)];""")
        self.assertEqual(out[0], ["Looking for new files", "2 new episodes", "<b>12</b> episodes on the PC"])
        self.assertEqual(out[1][1], "Nothing new")
        self.assertEqual(out[2][1], "1 episode gone")
        self.assertEqual(out[3][1], "Couldn't reach the hub")

    def test_the_metadata_pass_uses_the_same_line(self):
        self.assertEqual(self.scan("""S.data = { shows: [], meta_running: true, meta_pending: 3, meta_current: "Mugen Train" };
          const v = scanView(); return [v.st, v.text, v.count, v.pct];"""), ["busy", "Mugen Train", "1 / 4", 25])

    def test_names_the_account_service(self):
        """Decision 75: with MyAnimeList as the account, the line names it."""
        self.assertIn("MyAnimeList is at ep 4", self.ahead({"progress": 4}, self.slots(1), service="MyAnimeList"))

    def test_movie_button(self):
        self.assertIn("mark watched here", self.ahead({"progress": 1}, self.slots(0, 1), fmt="MOVIE"))

    def test_watched_marks_setting_is_gone(self):
        self.assertNotIn("Watched marks from AniList", APP)
        self.assertNotIn("apply_anilist_watched", (support.ROOT / "animehub" / "library.py").read_text(encoding="utf-8"))

    def test_one_word_for_where_data_lives(self):
        # TODO 166: "on this PC" / "from AniList", not device/local variants.
        for old in ("this device", "kept local", "keep local", "keep it local", "Local wins", "local watch state", "<span>Local</span>"):
            self.assertNotIn(old, APP)

    def test_history_is_always_this_device(self):
        self.assertIn('<span>${own || !more ? `on ${here()}` : `from ${acct()}`}</span>', fn_src("HistStrip"))  # a picked day may also have the account's
        self.assertIn("const hev = jDevEvents()", APP)

    def test_android_says_phone_not_pc(self):
        # The Android app's library said "On this PC" while art loaded (Elias, 2026-12-16, TODO 320):
        # the app says "this phone"; everywhere else "the PC", never "this PC" (the screen may be a phone).
        self.assertIn('const here = (cap) => (S.settings?.android ? (cap ? "This phone" : "this phone") : cap ? "The PC" : "the PC");', APP)
        self.assertIn('if (m.cold || !cur) return [`On ${here()}`, S.data.shows.length];', APP)
        self.assertIn('loadLine(metaLoadState(), inline && here(true), row)', APP)  # the art/metadata line
        self.assertIn('t[2] === "PC" && s.android ? [t[0], t[1], "This phone"]', APP)  # Settings' System group
        for old in ("font that's on this PC", "stays on this PC", "reaching this PC", "reach this PC now", "sync with this PC", "This PC isn't"):
            self.assertNotIn(old, APP)
        for old in ('"On this PC"', '"Keep on this PC only"', '"saved on this PC"', "Saved on this PC only", "<span>on this PC</span>",
                    'inline && "This PC"'):
            self.assertNotIn(old, APP)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ShowPagePolish(unittest.TestCase):
    """The show page rating pass (2026-11-04): movie facts, one entry with
    no tab, season tabs on one row, specials named and matched."""
    def fn(self, name):
        a = APP.index(f"function {name}(")
        return APP[a:APP.index("\n}\n", a) + 3]

    def guess(self, page, other):
        a = APP.index("const subDir = ")
        js = (APP[a:APP.index("\n", a) + 1] + self.fn("otherGuess")
              + f"const g = otherGuess({json.dumps(page)}, {json.dumps(other)}); console.log(JSON.stringify(g && g.id));")
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def other(self, sub, n=3):
        return {"episodes": [{"rel": f"Attack on Titan/Specials/{sub}E0{i}.mp4"} for i in range(1, n + 1)]}

    def test_specials_subfolder_names_one_entry(self):
        page = {"entries": [
            {"id": 1, "label": "Season 1", "format_label": "TV", "episodes": 25, "slots": []},
            {"id": 2, "label": "OVA", "format_label": "OVA", "episodes": 3, "slots": []},
            {"id": 3, "label": "Lost Girls", "format_label": "OVA", "episodes": 3, "slots": []}]}
        self.assertEqual(self.guess(page, self.other("OVA/")), 2)  # the label wins over two OVA formats
        self.assertIsNone(self.guess(page, self.other("")))  # no subfolder: no guess
        self.assertIsNone(self.guess(page, self.other("OVA/", 2)))  # the count must fit
        del page["entries"][1]
        self.assertIsNone(self.guess(page, {"episodes": [{"rel": "A/Specials/Extras/E01.mp4"}]}))

    def fran(self):
        a = APP.index("function Fran()")
        return APP[a:APP.index("\n}\n", a)]

    def test_movie_states_its_length(self):
        body = self.fran()
        self.assertIn('movie ? (e.duration ? `${e.duration} min` : "")', body)
        self.assertIn('episode${e.episodes === 1 ? "" : "s"}', body)
        self.assertIn('p.entries.length < 2 || byOrder ? ""', body)  # one entry: a heading, no lone tab

    def test_watch_order_picks_the_season(self):
        """Decision 66: the seasons showed twice (tabs and the watch order);
        the watch order picks, tabs only when it can't reach every entry."""
        body = self.fran()
        self.assertIn("p.entries.every((x) => ordIds.has(x.id))", body)
        self.assertNotIn('data-a="frorder"', body)  # the season dropdown replaced the "watch order" link
        self.assertIn('$("#app .frpage > .eps-head")?.scrollIntoView(', APP)
        self.assertNotIn("${kb(", body[body.index('<div class="cta">'):])  # no key hints on the buttons

    def test_season_heading_is_a_dropdown(self):
        """Decision 66 (2026-11-08): the episode row's heading opens a list of
        every entry in watch order; the real select lies invisible over it."""
        body = self.fran()
        self.assertIn("byOrder ? frPick(p, e)", body)
        a = APP.index("function frPick(")
        pick = APP[a:APP.index("\n}\n", a)]
        self.assertIn('<select data-a="frsel" aria-label="Season">', pick)
        self.assertIn('<span aria-hidden="true">${esc(e.label)}</span>', pick)
        self.assertIn("(at.get(a.id) ?? 1e9) - (at.get(b.id) ?? 1e9)", pick)  # watch order first
        self.assertIn('o.dataset.r ? `<small class="r">', APP)  # the count on the right of the app's own list
        self.assertIn(".frpick select{position:absolute;inset:0;width:100%;height:100%;opacity:0", CSS)
        self.assertNotIn(".frpick select option", CSS)  # an option's own font made Chrome cut the name ("Seas…")

    def test_dropdown_rides_along_and_fits(self):
        """Elias (2026-11-08): the list closed on scroll, and Attack on Titan's
        15 entries squashed the rows and ran off the screen."""
        self.assertIn("if (ddSel.isConnected) ddPos(ddSel, $(\"#ddm\")); else ddClose(false);", APP)
        self.assertIn("maxHeight: Math.max(120, Math.min(340, room / z))", APP)
        self.assertIn("#ddm button{flex:none;", CSS)  # rows keep their height; the list scrolls
        self.assertIn("#ddm.open{display:flex;overscroll-behavior:contain;", CSS)

    def test_season_tabs_stay_one_row(self):
        self.assertIn(".sp2 .rels{flex-wrap:nowrap;max-width:100%;overflow-x:auto", CSS)
        self.assertIn('root.querySelectorAll(".sp2 .rels")', APP)

    def test_art_dims_when_scrolled(self):
        self.assertIn("body.pg-fr .cv-wash:after{opacity:var(--sd,0)}", CSS)  # Decision 67: fades with the scroll
        self.assertIn('w.style.setProperty("--sd", S.view === "fr"', APP)
        self.assertIn("strips(); artDim();", APP)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class ShowPageRedo(unittest.TestCase):
    """Decision 67: the show page redo — top line, your list as a line + bar,
    Play and one action pill, About at the end."""
    def run_fn(self, name, call, pre=""):
        a = APP.index(f"function {name}(")
        js = ('const esc = (x) => String(x); const ico = (n) => `<i data-ico="${n}"></i>`; const S = { view: "fr" };'
              'const statusLabel = (s) => ({ CURRENT: "Watching", COMPLETED: "Completed", PLANNING: "Planning" })[s] || s;'
              + pre + APP[a:APP.index("\n}\n", a) + 3] + f"console.log(JSON.stringify({call}));")
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_actions_follow_the_entry(self):
        pc, phone = "const isPhone = () => false;", "const isPhone = () => true;"
        off = self.run_fn("entryActs", 'entryActs({ status: null }, false)', pc)
        self.assertIn('data-a="eadd"', off)
        self.assertIn("Add to Planning", off)
        self.assertNotIn('data-a="edit"', off)
        self.assertIn("<span>Planning</span>", self.run_fn("entryActs", 'entryActs({ status: null }, false)', phone))  # the phone's row of short words (TODO 177)
        on = self.run_fn("entryActs", 'entryActs({ status: "CURRENT", favourite: true }, false)', pc)
        self.assertIn('data-a="edit"', on)
        self.assertNotIn('data-a="efav"', on)  # Elias 2026-11-08: no heart on the page; it lives in the editor
        self.assertIn('data-a="edit"', self.run_fn("entryActs", "entryActs(null, false)", pc))  # before the read: Edit

    def test_favourite_pill(self):
        """The heart is a pill that says what it is (Elias picked B's pill in A's place, 2026-11-11)."""
        a = APP.index("const favWord")
        js = ('const icoL = (n) => `<i data-ico="${n}"></i>`;' + APP[a:APP.index("function favSet", a)]
              + 'console.log(JSON.stringify([favPill(true, \'data-a="efav"\'), favPill(false, \'id="dn-fav"\')]));')
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        on, off = json.loads(out.stdout)
        self.assertIn('class="heart on"', on)
        self.assertIn('aria-pressed="true"', on)
        self.assertIn("<span>Favourite</span>", on)
        self.assertIn('data-a="efav"', on)
        self.assertIn("<span>Add to favourites</span>", off)
        self.assertIn('aria-pressed="false"', off)
        self.assertIn("favPill(false, 'id=\"dn-fav\" data-a=\"dnfav\"')", APP)  # the "you finished" dialog uses it too

    def test_completion_dialog_continue_button(self):
        """Completion popup shows Continue (updating to Save & continue once rated)
        when a playable next season exists, and omits it when the sequel isn't playable."""
        a = APP.index("function doneNext(")
        b = APP.index("/* The overlay is built once per dialog", a)
        snippet = APP[a:b]
        js = (
            'const esc = (s) => String(s ?? "");'
            'const isPhone = () => false, isMal = () => false;'
            'const ico = (n) => `<i data-ico="${n}"></i>`;'
            'const kb = (k) => `<kbd>${k}</kbd>`;'
            'const fmtName = (f) => f;'
            'const acct = () => "AniList", here = () => "this PC";'
            'const dlArt = () => null;'
            'const dlHead = (t, s, a, c) => `<head>${c}${t}|${s}</head>`;'
            'const dlBody = (x) => `<body>${x}</body>`;'
            'const dlFoot = (l, r) => `<footer><left>${l}</left><right>${r}</right></footer>`;'
            'const srow = (t, s, c) => `<row>${t}|${s}|${c}</row>`;'
            'const favPill = () => "<fav/>";'
            'const scoreSlider = () => "<slider/>";'
            'const pkdo = (x) => x;'
            'const dotTxt = (x) => `<dot>${x}</dot>`;'
            'const frMemo = new Map();'
            'const S = { ani: { connected: true }, data: { spine: { entries: [{ id: 100, episodes: 14, format: "TV" }] } }, modal: null };'
            + snippet +
            'S.modal = { t: "done", c: { media_id: 100, count: 1, title: "Show S1", next: { id: "ep-s2-1", source: "local", media_id: 200, title: "Show S2", label: "Season 2", format_label: "TV", number: 1 } } };'
            'const withNext = Done();'
            'S.modal.touched = true;'
            'const touched = Done();'
            'frMemo.set(100, { entries: [{ id: 100, group: "main", slots: [] }, { id: 200, group: "main", title: "Show S2", label: "Season 2", format_label: "TV", slots: [] }] });'
            'S.modal = { t: "done", c: { media_id: 100, count: 1, title: "Show S1" } };'
            'const unaired = Done();'
            'console.log(JSON.stringify({ withNext, touched, unaired }));'
        )
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        res = json.loads(out.stdout)
        self.assertIn('data-a="dncont"', res["withNext"])
        self.assertIn("<span>Continue with Season 2</span>", res["withNext"])
        self.assertIn("TV · E1 · on disk", res["withNext"])
        self.assertIn("<span>Save & continue with Season 2</span>", res["touched"])
        self.assertNotIn('data-a="dncont"', res["unaired"])
        self.assertIn("Show S2|TV|", res["unaired"])
        self.assertIn("if (r.completed && PP.sleep !== \"end\")", APP)
        done = APP[APP.index("async function maybeCompletion("):]
        self.assertLess(done.index("if (PP.id) return;"), done.index("lastCompletionKey = key;"))  # a poll never opens it over the phone player
        self.assertIn(".ssl .rt input{pointer-events:auto}", CSS)

    def test_tenths_score_slider(self):
        """Decimal 10-point: pills plus a slider in tenths, so 1.7 can be scored (Elias 2026-11-10)."""
        pre = ('const scoreTxt = (v) => v >= 10 ? "10" : v ? (Math.round(v * 10) / 10).toFixed(1) : "–";'
               'const sslFill = (v) => v ? `${Math.round(((v - 1) / 9) * 10000) / 100}%` : "0%";')
        sl = lambda sc: self.run_fn("scoreSlider", f'scoreSlider("escore", {sc})', pre)
        out = sl(1.7)
        self.assertIn('step="0.1"', out)
        self.assertIn('min="1" max="10"', out)  # 1 sits under pill 1, 10 under pill 10
        self.assertIn('value="1.7"', out)
        self.assertIn("--b:7.78%", out)  # the filled part of the track
        self.assertIn("--b:100%", sl(10))
        self.assertIn('<b class="ssv">1.7</b>', out)
        self.assertIn('<b class="ssv">8.0</b>', sl(8))
        self.assertIn('<b class="ssv">–</b>', sl(0))  # no score yet
        self.assertIn('scoreSlider("escore", f.score)', APP)  # the editor shows it
        self.assertIn('scoreSlider("dnfine", 0)', APP)  # and the "you finished" dialog
        self.assertNotIn("unless a .5 is set", APP)  # a .5 no longer swaps the pills for a number field

    def stats(self, f, fe, tablet=True):
        pre = ("const frEntry = () => (" + json.dumps(fe) + "); const showById = () => null; const epTotal = () => 0; const epWatched = () => 0;"
               "const shortDay = (v) => v;"
               f"function aheadLine() {{ return ''; }} const isPhone = () => false; const isTabletP = () => {str(tablet).lower()};")
        return self.run_fn("entryStats", "entryStats(" + json.dumps(f) + ", false)", pre)

    def test_your_list_line_and_bar(self):
        fe = {"episodes": 12, "slots": [{"watched": False}] * 12}
        out = self.stats({"status": "CURRENT", "score": 8, "progress": 5, "started_at": "2026-10-11", "media": {"episodes": 12}}, fe)
        self.assertIn('<button class="mline" data-a="edit"', out)
        self.assertIn("<b>watching</b>", out)
        self.assertIn("since 2026-10-11", out)
        self.assertEqual(out.count('class="s"'), 5)  # portrait tablets: Home's ticks up to 40 episodes
        self.assertIn("5/12", out)
        pc = self.stats({"status": "CURRENT", "progress": 5, "media": {"episodes": 12}}, fe, tablet=False)
        self.assertIn('<span class="tline"><i style="width:41.7%">', pc)  # PC and phones: one plain bar like Home's banner (TODO 236)
        self.assertIn("5/12", pc)
        long = self.stats({"status": "CURRENT", "progress": 20, "media": {"episodes": 148}}, {"episodes": 148, "slots": []})
        self.assertIn('class="tline"', long)
        movie = self.stats({"status": "PLANNING", "progress": 0, "media": {"episodes": 1}}, {"episodes": 1, "slots": []})
        self.assertNotIn("tbar", movie)  # no "0/1" bar for a movie
        off = self.stats({"status": None}, {"episodes": 1, "slots": []})
        self.assertIn("not on your list yet", off)
        self.assertIn('data-a="eadd"', off)  # phones: the action pill is hidden, the add stays

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_progress_bar_node_survives_repaints_and_updates(self):
        """Background polls, frLoad ticks, downloads, and entry updates must not
        recreate #entrystats' progress bar node and restart its growx/tick animation."""
        self.assertIn("span.tline i{display:block;height:100%;border-radius:3px;background:var(--accent);animation:growx .6s .15s var(--ease) both;transform-origin:left;transition:width .35s var(--ease)}", CSS)
        self.assertIn("#app span.tline i,#app .ticks i{animation:none!important}", CSS)
        self.assertIn("else if (pj !== prev) frRepaint();", APP)
        # Extract morphNode/morphChildren/morphHTML + entryStats/entryActs/entryPaint
        morph_src = APP[APP.index("const LIVE_CLASSES ="):APP.index("/* A Settings section")]
        entry_src = APP[APP.index("function entryStats("):APP.index("function entryDraw(")]
        script = r"""
const assert = require("node:assert/strict");
class AttrList {
  constructor(map) { this._m = map; }
  *[Symbol.iterator]() { for (const [name, value] of this._m) yield { name, value }; }
}
class ClassList {
  constructor(el) { this.el = el; }
  _set() { return new Set((this.el._attrs.get("class") || "").split(/\s+/).filter(Boolean)); }
  contains(c) { return this._set().has(c); }
}
class Node {
  constructor(type, name, text = "") {
    this.nodeType = type; this.nodeName = name; this.tagName = name;
    this.nodeValue = text; this.childNodes = []; this.parentNode = null;
    this._attrs = new Map(); this.attributes = new AttrList(this._attrs);
    this.classList = new ClassList(this);
    this.dataset = new Proxy({}, {
      get: (_, k) => this._attrs.get("data-" + k),
      set: (_, k, v) => { this._attrs.set("data-" + k, String(v)); return true; },
    });
  }
  get id() { return this._attrs.get("id") || ""; }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map((c) => c.textContent).join(""); }
  querySelector(sel) { return this.find((n) => n.nodeType === 1 && n.classList.contains(sel.slice(1))); } // one class is all entryPaint asks for
  get firstChild() { return this.childNodes[0] || null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.childNodes.indexOf(this);
    return i >= 0 ? this.parentNode.childNodes[i + 1] || null : null;
  }
  hasAttribute(k) { return this._attrs.has(k); }
  getAttribute(k) { return this._attrs.has(k) ? this._attrs.get(k) : null; }
  setAttribute(k, v) { this._attrs.set(k, String(v)); }
  removeAttribute(k) { this._attrs.delete(k); }
  appendChild(c) {
    if (c.parentNode) c.parentNode.removeChild(c);
    c.parentNode = this; this.childNodes.push(c); return c;
  }
  insertBefore(c, ref) {
    if (c.parentNode) c.parentNode.removeChild(c);
    c.parentNode = this;
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    if (i < 0) this.childNodes.push(c); else this.childNodes.splice(i, 0, c);
    return c;
  }
  removeChild(c) {
    const i = this.childNodes.indexOf(c);
    if (i >= 0) { this.childNodes.splice(i, 1); c.parentNode = null; }
    return c;
  }
  find(pred) {
    for (const c of this.childNodes) {
      if (pred(c)) return c;
      const d = c.find?.(pred);
      if (d) return d;
    }
    return null;
  }
  findAll(pred, out = []) {
    for (const c of this.childNodes) {
      if (pred(c)) out.push(c);
      c.findAll?.(pred, out);
    }
    return out;
  }
}
function parseFragment(html) {
  const root = new Node(11, "#fragment"), stack = [root];
  const re = /<\/([a-z0-9]+)>|<([a-z0-9]+)([^>]*)>|([^<]+)/gi;
  let m;
  while ((m = re.exec(html))) {
    if (m[1]) { if (stack.length > 1) stack.pop(); }
    else if (m[2]) {
      const el = new Node(1, m[2].toUpperCase());
      const ar = /([a-z0-9:-]+)(?:="([^"]*)")?/gi;
      let am;
      while ((am = ar.exec(m[3] || ""))) el.setAttribute(am[1], am[2] ?? "");
      stack[stack.length - 1].appendChild(el);
      if (!/^(INPUT|IMG|BR|HR)$/i.test(m[2])) stack.push(el);
    } else if (m[4]) {
      stack[stack.length - 1].appendChild(new Node(3, "#text", m[4]));
    }
  }
  return root;
}
const document = {
  createElement: () => ({ set innerHTML(h) { this.content = parseFragment(h); } }),
  activeElement: null,
};
const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const ico = (n) => `<svg data-i="${n}"></svg>`;
const statusLabel = (s) => ({ CURRENT: "Watching", COMPLETED: "Completed", REPEATING: "Rewatching", PLANNING: "Planning" }[s] || s);
const acct = () => "AniList";
const reduceMotion = () => false;
let tablet = false;
const isPhone = () => false, isTabletP = () => tablet;
let fe = { id: 161645, episodes: 24, rewatch: { done: [1,2,3,4,5,6,7,8] }, slots: Array.from({ length: 24 }, (_, i) => ({ number: i + 1, watched: true, local: { id: "ep" + i } })) };
const S = { view: "fr", data: { rewatches: {} }, entry: { mid: 161645, svc: null } };
const frEntry = () => fe, showById = () => null, epTotal = () => 0, epWatched = () => 0;
const btnFx = (root, paint) => paint(), shortDay = (v) => v, rolls = [], cntRoll = (el, was) => rolls.push(was + " > " + el.textContent);
const st = new Node(1, "DIV"), acts = new Node(1, "SPAN");
st.setAttribute("id", "entrystats"); acts.setAttribute("id", "entryacts");
const $ = (sel) => sel === "#entrystats" ? st : sel === "#app #entryacts" ? acts : null;
""" + morph_src + "\n" + entry_src + r"""
const f = { status: "COMPLETED", score: 9, progress: 24, media: { episodes: 24 } };
entryPaint(f, false);
const bar1 = st.find((n) => n.nodeType === 1 && n.nodeName === "I" && n.parentNode?.classList.contains("tline"));
assert.ok(bar1, "first paint creates span.tline > i");
assert.equal(bar1.getAttribute("style"), "width:33.3%");

// 1. Background poll / frRepaint with identical state: exact same node, no DOM work
entryPaint(f, false);
const bar2 = st.find((n) => n.nodeType === 1 && n.nodeName === "I" && n.parentNode?.classList.contains("tline"));
assert.strictEqual(bar2, bar1, "identical repaint keeps the exact same bar element");

// 2. Score / pending / progress update: bar node is still reused, width updates in place
fe.rewatch.done.push(9);
entryPaint({ ...f, score: 10 }, true);
const bar3 = st.find((n) => n.nodeType === 1 && n.nodeName === "I" && n.parentNode?.classList.contains("tline"));
assert.strictEqual(bar3, bar1, "progress and score update reuses the same bar element instead of restarting growx");
assert.equal(bar3.getAttribute("style"), "width:37.5%");
assert.deepEqual(rolls, ["8/24 > 9/24"], "only a changed count rolls");

// 3. Portrait tablet ticks: updating progress reuses all tick nodes
tablet = true;
st.childNodes = []; st._html = undefined;
entryPaint(f, false);
const ticks1 = st.findAll((n) => n.nodeType === 1 && n.nodeName === "I" && n.parentNode?.classList.contains("ticks"));
assert.equal(ticks1.length, 24);
fe.rewatch.done.push(10);
entryPaint(f, false);
const ticks2 = st.findAll((n) => n.nodeType === 1 && n.nodeName === "I" && n.parentNode?.classList.contains("ticks"));
assert.equal(ticks2.length, 24);
for (let i = 0; i < 24; i++) assert.strictEqual(ticks2[i], ticks1[i], "tick " + i + " node reused");
assert.equal(ticks2[9].getAttribute("class"), "s");
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_page_answers_every_click(self):
        """TODO 338: the summary, dates and buttons of the PC show page; phones keep theirs."""
        js = lambda phone, call: json.loads(subprocess.run(["node", "-e",
            f"const isPhone = () => {phone}, reduceMotion = () => false, esc = (x) => String(x), document = {{ addEventListener() {{}} }};"
            + APP[APP.index("const knob = "):APP.index("function frDescFit(")]
            + APP[APP.index("function shortDay("):APP.index('/* "5/12"')]
            + f"console.log(JSON.stringify({call}));"], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        txt = '"A mage walks. (Source: Crunchyroll)"'
        pc = js("false", f"descBox({txt})")
        self.assertIn(">A mage walks.</p>", pc)  # who wrote it isn't part of the story
        self.assertIn('class="dmore"', pc)
        self.assertEqual(js("true", f"descBox({txt})"), '<p class="desc" data-a="descx">A mage walks. (Source: Crunchyroll)</p>')
        self.assertEqual(js("true", 'shortDay("2026-10-17")'), "2026-10-17")
        self.assertNotIn("2020-", js("false", 'shortDay("2020-10-17")'))
        self.assertIn("2020", js("false", 'shortDay("2020-10-17")'))  # another year says so
        self.assertEqual(js("false", 'shortDay("soon")'), "soon")
        self.assertEqual(js("true", 'knob("ssrc")'), "")

    def test_small_icons_are_sharp_and_answer(self):
        """A PC draws its small icons on the 16 grid; a click plays the icon's own movement, whatever the button does."""
        src = APP[APP.index("const ICONS = {"):APP.index("/* Lucide icons")] + APP[APP.index("const ICON_ACT ="):APP.index("const drawIn =")]
        run = lambda pc: json.loads(subprocess.run(["node", "-e", f"globalThis.matchMedia = () => ({{ matches: {pc} }});" + src
            + 'console.log(JSON.stringify([ico("trash"), ico("rew"), icoL("trash"), Object.keys(ICON16).filter((n) => !ICONS[n]), Object.keys(ICON_MOVE).filter((n) => !ICON16[n])]));'],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        bin_, rew, large, unknown, still = run("true")
        self.assertIn('viewBox="0 0 16 16"', bin_)
        self.assertIn('class="lid"', bin_)  # the part that opens
        for x in (rew, large, run("false")[0]):  # not drawn for 16 px, 20 px and up, touch screens
            self.assertIn('viewBox="0 0 24 24"', x)
        self.assertEqual((unknown, still), ([], []))
        acts = APP[APP.index("const ICON_MOVE ="):APP.index("const drawIn =")]
        for n in ("play", "download", "edit", "dots", "trash", "refresh"):
            self.assertIn(n + ":", acts)

    def test_a_click_moves_every_icon_from_the_pose_it_is_in(self):
        """Each icon with a movement plays it, on parts it really has, added to its hover pose (no jump in or out)."""
        src = APP[APP.index("const ICONS = {"):APP.index("/* Lucide icons")] + APP[APP.index("const ICON_ACT ="):APP.index('document.addEventListener("click", (e) => { const b = e.target.closest?.("button,a"); if (b && !b.disabled')]
        out = json.loads(subprocess.run(["node", "-e", "globalThis.matchMedia = () => ({ matches: true }); const EZ = '';" + src + """
const bad = [];
for (const n of Object.keys(ICON_MOVE)) {
  const html = ico(n), ran = [], el = (c) => ({ c, animate: (f, o) => ran.push([f, o]), getTotalLength: () => 9 });
  const kids = [...html.matchAll(/<(path|rect|circle)([^>]*)>/g)].map((m) => el(/class="([^"]*)"/.exec(m[2])?.[1] || ""));
  const svg = { ...el(""), children: kids, getAttribute: () => /class="([^"]*)"/.exec(html)[1], querySelector: (q) => kids.find((k) => k.c.split(" ").includes(q.slice(1))) || null, querySelectorAll: () => kids };
  iconAct({ dataset: {}, querySelector: () => svg });
  const move = ran.filter(([f]) => f.some((x) => x.transform));
  if (!move.length) bad.push(n + " stands still");
  if (move.some(([f, o]) => o.composite !== "add" || f.some((x) => /undefined|NaN/.test(x.transform)))) bad.push(n + " jumps");
  if (move.some(([f]) => f.some((x) => x.offset != null && !(x.offset > 0 && x.offset < 1)))) bad.push(n + " has a bad offset");
}
console.log(JSON.stringify(bad));"""], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        self.assertEqual(out, [])

    def test_a_saved_setting_ticks_in_the_arrow_that_was_pressed(self):
        """Not beside the row's line: in the pressed ‹ or ›, once the stepping stopped; a key row lights its key."""
        src = APP[APP.index("function rowTick("):APP.index("/* For a screen reader; the tick says")]
        out = json.loads(subprocess.run(["node", "-e", """
let pkWay = null, fx = true; const fxOn = () => fx, setSay = () => {}, ico = () => "", drawIn = () => {}, fxOut = (n) => n.remove(), T = []; let made = [];
globalThis.setTimeout = (f, ms) => (T.push([f, ms]), T.length); globalThis.clearTimeout = (i) => { if (i) T[i - 1] = null; };
globalThis.document = { createElement: () => ({ setAttribute() {}, classList: { add(c) { this.off = c; } }, remove() { made = made.filter((x) => x !== this); } }) };
const arrow = (d) => ({ dataset: { a: "spref", k: "vol", d }, isConnected: true, matches: () => true, append(t) { made.push(Object.assign(t, { at: d })); } });
const l = arrow("-1"), r = arrow("1"), row = { querySelectorAll: (q) => q.startsWith(".svd") ? made.slice() : q.includes('"-1"') ? [l] : [r], querySelector: (q) => q.includes('"1"') ? r : null };
const run = () => { const t = T.splice(0).filter(Boolean); t.forEach(([f]) => f()); return t.map((x) => x[1]); }, res = [];
pkWay = { a: "spref", k: "vol", d: -1, at: Date.now() }; rowTick(row); res.push(made.length); const w = run(); res.push(w[0] > 0, made.map((x) => x.at)); run(); res.push(made.length);
pkWay = null; rowTick(row); run(); res.push(made.map((x) => x.at));
console.log(JSON.stringify(res));
""".replace("const run", src + "\nconst run")], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        self.assertEqual(out, [0, True, ["-1"], 0, ["1"]])

    def test_a_button_lives_through_its_job(self):
        """btnRun: working, then done or back again; the answer comes through, a second click does nothing."""
        src = APP[APP.index("async function btnRun("):APP.index("/* The summary at the top")]
        out = json.loads(subprocess.run(["node", "-e", """
const seen = [], fxOn = () => false, waitMs = () => Promise.resolve();
const btnState = (b, st, l) => { seen.push(st + (l ? ":" + l : "")); if (st === "idle") delete b.dataset.st; else b.dataset.st = st; };
""" + src + """
(async () => {
  const b = { dataset: {} }, o = { busy: "Deleting…", done: "Deleted" }, out = [];
  const one = btnRun(b, async () => ({ ok: 1 }), o), two = await btnRun(b, async () => { throw 1; }, o);
  out.push(await one, two === undefined, seen.splice(0));
  delete b.dataset.st; out.push(await btnRun(b, async () => ({ error: "no" }), o)); await new Promise((r) => setTimeout(r, 5)); out.push(seen.splice(0));
  await btnRun({ dataset: {} }, async () => { throw new Error("gone"); }).catch((e) => out.push(e.message));
  console.log(JSON.stringify(out));
})();"""], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        self.assertEqual(out, [{"ok": 1}, True, ["busy:Deleting…", "done:Deleted"], {"error": "no"}, ["busy:Deleting…", "err", "idle"], "gone"])

    def test_button_return_to_idle_keeps_width_and_no_wrap(self):
        """btnState(idle): swap icon and roll label back before dropping minWidth/data-st so shorter done labels never squeeze the original words."""
        src = APP[APP.index("const LOOPS ="):APP.index("async function btnRun(")]
        out = json.loads(subprocess.run(["node", "-e", """
const EZ = "ease", fxOn = () => true, fxOut = () => {}, drawIn = () => {}, ico = (k) => `<svg class="ico i-${k}"></svg>`;
const widths = { "Check now": 125, "Checking…": 122, "Checked": 109 };
const anims = [], swaps = [];
const tx = { textContent: "Check now", offsetLeft: 36, animate() {} };
const ic = { outerHTML: '<svg class="ico i-refresh"></svg>', getAttribute: () => "ico i-refresh", getBoundingClientRect: () => ({ left: 12, top: 9, width: 16, height: 16 }), replaceWith() {} };
const b = {
  isConnected: true, dataset: {}, style: { minWidth: "" },
  classList: { remove() {}, add() {} },
  setAttribute() {}, append() {},
  getBoundingClientRect: () => ({ left: 0, top: 0, width: b.offsetWidth, height: 34 }),
  get offsetWidth() { return Math.max(widths[tx.textContent] || 100, parseInt(this.style.minWidth, 10) || 0); },
  querySelector: (q) => q.includes(">span") ? tx : ic,
  querySelectorAll: () => [],
  animate(frames) { anims.push(frames); },
};
globalThis.document = {
  createElement: (tag) => tag === "template"
    ? { set innerHTML(h) { this.content = { firstElementChild: { animate() {} } }; } }
    : { className: "", style: {}, setAttribute() {}, append() {} },
};
""" + src.replace("function icoSwap(b, html, draw) {", "function icoSwap(b, html, draw) { swaps.push({ st: b.dataset.st || '', mw: b.style.minWidth, html });") + """
btnState(b, "busy", "Checking…");
btnState(b, "done", "Checked");
btnState(b, "idle");
console.log(JSON.stringify({ anims, idleSwap: swaps[swaps.length - 1], text: tx.textContent, st: b.dataset.st || "", mw: b.style.minWidth }));
"""], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        self.assertEqual(out, {"anims": [], "idleSwap": {"st": "done", "mw": "125px", "html": '<svg class="ico i-refresh"></svg>'}, "text": "Check now", "st": "", "mw": ""})
        self.assertIn(".btn[data-st]{justify-content:flex-start;white-space:nowrap}", CSS)
        self.assertIn(".set2 .btn{gap:8px;height:34px;padding:0 12px;border-radius:10px;background:none;box-shadow:none;backdrop-filter:none;font:500 15.5px var(--ui);color:var(--ink);white-space:nowrap}", CSS)

    def test_button_state_transitions_keep_spin_color_and_settings_ring(self):
        """btnState/icoSwap/lblRoll: seamless spin angle, outgoing colors preserved, independent scale, and tight checkmark ring in Settings."""
        src = APP[APP.index("const LOOPS ="):APP.index("async function btnRun(")]
        out = json.loads(subprocess.run(["node", "-e", """
const EZ = "ease", fxOn = () => true, drawIn = () => {}, ico = (k) => `<svg class="ico i-${k}"></svg>`;
const fxCalls = [], nowAnims = [], oldAnims = [], appended = [], cancelled = [];
const fxOut = (n, frames, duration, delay) => fxCalls.push({ cls: n.className, color: n.style.color || "", frames, duration, delay });
const mkIcon = (cls) => ({
  outerHTML: `<svg class="ico ${cls}"></svg>`,
  classList: { contains: (c) => cls.split(" ").includes(c) },
  getAttribute: () => `ico ${cls}`,
  style: { props: {}, setProperty(k, v) { this.props[k] = v; } },
  getBoundingClientRect: () => ({ left: b.dataset.st === "busy" ? 34 : b.dataset.st === "done" ? 40 : 12, top: 9, width: 16, height: 16 }),
  getAnimations: () => [{ animationName: "", cancel() { cancelled.push("waapi"); } }, { animationName: "spin", cancel() { cancelled.push("css"); } }],
  animate(frames) { oldAnims.push(frames); },
  replaceWith(n) { curIc = n; },
});
let curIc = mkIcon("i-refresh");
const tx = { textContent: "Check for updates", offsetLeft: 36, animate() {} };
const b = {
  isConnected: true, dataset: {}, style: { minWidth: "" },
  classList: { remove() {}, add() {} },
  setAttribute() {},
  closest: (s) => s === ".set2" ? {} : null,
  append(n) { appended.push(n); },
  getBoundingClientRect: () => ({ left: 0, top: 0, width: 176, height: 34 }),
  get offsetWidth() { return 176; },
  querySelector: (q) => q.includes(">span") ? tx : curIc,
  querySelectorAll: () => [],
  animate() {},
};
globalThis.DOMMatrix = class { constructor(t) { const m = /rotate\\(([-\\d.]+)deg\\)/.exec(t); const r = (m ? +m[1] : 0) * Math.PI / 180; this.a = Math.cos(r); this.b = Math.sin(r); } };
globalThis.getComputedStyle = (el) => {
  if (el === tx) return { color: b.dataset.st === "done" ? "rgb(110, 212, 138)" : "rgb(243, 243, 241)" };
  if (el === curIc) return { color: b.dataset.st === "done" ? "rgb(110, 212, 138)" : "rgb(154, 155, 164)", transform: b.dataset.st === "busy" ? "rotate(120deg)" : "rotate(60deg)", width: "16px", height: "16px" };
  return { color: "" };
};
globalThis.document = {
  createElement: (tag) => tag === "template"
    ? { set innerHTML(h) { const m = /i-\\w+/.exec(h); const ic = mkIcon(m ? m[0] : ""); ic.animate = (frames) => nowAnims.push(frames); this.content = { firstElementChild: ic }; } }
    : { className: "", style: {}, setAttribute() {}, append(c) { this.child = c; } },
};
""" + src + """
btnState(b, "busy", "Checking…");
const spin0 = curIc.style.props["--spin0"];
btnState(b, "done", "Checked");
btnState(b, "idle");
const ringEl = appended.find((n) => n.className.includes("fxr"));
console.log(JSON.stringify({
  spin0,
  cancelled,
  oldAnims,
  nowScaleUsesIndependentProp: nowAnims.every((f) => "scale" in f[0] && !("transform" in f[0])),
  ringCall: fxCalls.find((c) => c.cls.includes("fxr")),
  ringStyle: ringEl?.style?.cssText || "",
  doneLabelColorKept: fxCalls.filter((c) => c.cls.includes("fxt")).map((c) => c.color),
  doneIconColorKept: appended.filter((n) => n.className.includes("fxi")).map((n) => n.child?.style?.color || ""),
}));
"""], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True).stdout)
        self.assertEqual(out["spin0"], "60deg")
        self.assertEqual(out["cancelled"], ["waapi"])
        self.assertEqual(out["oldAnims"], [
            [{"translate": "-22px 0"}, {"translate": "0px 0"}],
            [{"transform": "rotate(120deg)"}, {"transform": "rotate(175deg)"}],
        ])
        self.assertTrue(out["nowScaleUsesIndependentProp"])
        self.assertEqual(out["ringCall"]["delay"], 210)
        self.assertIn("left:40px;", out["ringStyle"])
        self.assertEqual(out["doneLabelColorKept"], ["rgb(243, 243, 241)", "rgb(243, 243, 241)", "rgb(110, 212, 138)"])
        self.assertEqual(out["doneIconColorKept"], ["rgb(154, 155, 164)", "rgb(110, 212, 138)"])
        self.assertIn(".set2 .btn[data-st]{justify-content:center}", CSS)
        self.assertIn(".set2 .btn[data-st=done]{animation:none}", CSS)
        self.assertIn(".fxr{position:absolute;border-radius:50%;box-shadow:0 0 0 1.5px var(--ok);opacity:0;pointer-events:none}", CSS)
        self.assertIn("button[data-st],.btn[data-st]{cursor:default}", CSS)
        self.assertIn('done: "Up to date", hold: 1400, turns: (x) => !!x?.found', APP)
        self.assertIn('if (!b || !fxOn() || r.error) toast(', APP)
        self.assertIn('typeof o.done === "function" ? o.done(r) : o.done', APP)
        self.assertIn('done: (x) => (x?.caught_up ? `Caught up ${x.caught_up}` : "Up to date")', APP)
        self.assertIn('if (!onBtn || !fxOn()) toast("Rescanning + fetching metadata…");', APP)
        self.assertIn('if (!fxOn()) toast(name, undefined, "Added to Planning");', APP)
        self.assertIn('if (!fxOn()) toast(name || "Added", undefined, "Added to Planning");', APP)
        self.assertIn('if (errOnBtn && shortErr) toastDone(); else toast(res.error, "err");', APP)
        self.assertIn('if (!b || !fxOn()) toast("Episodes updated");', APP)
        self.assertIn('if (!b || !fxOn()) toast(r.count === 1 ? "Subtitle added" : `${r.count} subtitles added`);', APP)

    def test_button_change_animates_and_cleans_up(self):
        """btnFx: only what changed moves, nothing moves on phones, and a repaint keeps what is leaving."""
        fx = APP[APP.index("const fxOut ="):APP.index("/* The summary at the top")]
        self.assertIn('if (!root || !fxOn() || !root.closest(".sp2,.setmain")) return paint();', fx)
        self.assertIn("if (!icNew && !txNew)", fx)
        self.assertIn('b.querySelectorAll(":scope>.fxo").forEach((n) => n.remove());', fx)
        self.assertIn('n.classList.contains("fxo")', APP[APP.index("const liveOnly"):APP.index("function morphAttrs")])
        for c in ("tickin", "tickout", "pickin", "selin", "selout"):
            self.assertIn(f'"{c}"', APP.split("const LIVE_CLASSES", 1)[1].split("\n", 1)[0])
        self.assertIn('const fxOn = () => !isPhone() && !reduceMotion() && document.documentElement.dataset.pAnim !== "off";', APP.replace('const EZ = "cubic-bezier(.32,.72,0,1)", fxOn', "const fxOn"))
        self.assertNotIn("showlab", APP + CSS)  # the tuning panel is gone
        self.assertNotIn("data-sp-", CSS)

    def test_about_and_top_line(self):
        a = APP.index("function Fran()")
        fran = APP[a:APP.index("\nfunction frOrder(", a)]
        self.assertIn('<span class="fmt">', fran)
        self.assertIn('class="alk"', fran)
        self.assertIn("${frAbout(e)}", fran)
        self.assertIn('<div class="fold">', fran)
        self.assertIn('const al = $("#aboutlive");', APP)
        self.assertIn(".frpage .fold{min-height:calc(100vh - 160px)}", CSS)
        self.assertNotIn(".st2", CSS)  # the old stats row is gone


class TabEntrances(unittest.TestCase):
    """Home, Library and Settings build in like the Journal (Elias, 2026-11-04)."""

    def test_entrances_leave_nothing_behind(self):
        block = CSS[CSS.index("/* Home · Library · Settings build in"):CSS.index("/* ───", CSS.index("/* Home · Library · Settings build in"))]
        # hover zooms and fixed children need no transform left after the entrance
        self.assertNotIn(" both}", block.replace(".settings.scol{animation:soft .25s var(--ease) both}", ""))
        for part in (".upn .upa{animation:artIn", ":is(.hc,.twb,.twr,.rec,.rc)", ".snav>*", ".scol.setin>.group>"):
            self.assertIn(part, block)

    def test_settings_section_builds_in_once(self):
        # in-place updates keep the class until the build-in ends; a search never builds in
        self.assertIn('"setin"', APP.split("const LIVE_CLASSES", 1)[1].split("\n", 1)[0])
        enter = APP[APP.index("function setEnter()"):APP.index("const viewKey")]
        self.assertIn('c.dataset.sec !== "find"', enter)
        self.assertIn('!mq("(pointer:coarse)")', enter)  # Decision 44: no per-row entrances on touch
        self.assertIn("setEnter();", APP[APP.index("function render("):APP.index("paintPortals();\n}")])

    def test_library_bars_finish_their_fill(self):
        # the later batches of cards used to drop .fade at 650 ms and cut the bars mid-fill
        wall = APP[APP.index("function paintWall("):APP.index("/* ---------- detail ---------- */")]
        self.assertNotIn('classList.remove("fade")', wall)
        self.assertIn(".wall.fade .card:nth-child(-n+36){", CSS)  # only the first screenful animates

    def test_show_page_builds_in(self):
        for part in ("#app.nav-in :is(.frpage,.sp2) .eps-head{", "#app.nav-in .frorder>.ot{", "#app.nav-in .sp2>.about{"):
            self.assertIn(part, CSS)

    def test_calendar_builds_in(self):
        self.assertIn('style="--i:${Math.floor(i / 7) + i % 7}"', APP)  # month: a wave from the top left
        self.assertIn('class="aircol${k === tk ? " is-today" : k < tk ? " is-past" : ""}" style="--i:${i}"', APP)
        for part in ("#app.nav-in .aird{", "#app.nav-in .aircol{", "#app.nav-in .airside{", "#app.nav-in .tline .tli{"):
            self.assertIn(part, CSS)
        self.assertNotIn("#app.nav-in .airside>", CSS)  # a click on a day swaps its cards at once

    def test_journal_builds_in(self):
        """Elias, 2026-11-20: the Journal's opening wasn't on par: cards popped in, bars crawled for ~2.4 s."""
        for part in ("#app.nav-in .jr2 .jband>.n{", "#app.nav-in .jr2 .jcols .jcard{", "#app.nav-in .jr2 .heat :is(i:not(.glide),.d){", "#app.nav-in .jr2 .tl .ev{"):
            self.assertIn(part, CSS)
        # a chart's wave lasts as long whatever its number of bars: by place (--t), not by index × step
        self.assertIn("--t:${items.length > 1 ?", APP)
        self.assertNotIn("animation-delay:calc(var(--i) * 40ms + .15s)", CSS)
        self.assertIn('style="--c:${', APP)  # every card has its place in the wave
        self.assertIn("jCount();", APP[APP.index("function render("):APP.index("paintPortals();\n}")])
        count = APP[APP.index("function jCount()"):APP.index("/* The phone Journal's two tabs slide")]
        self.assertIn('mq("(pointer:coarse)")', count)  # Decision 44: no entrances on touch
        self.assertIn("t.data !== last", count)  # a redraw mid-count keeps its own text
        # a range switch redraws in place, so kept bars glide instead of all regrowing
        self.assertIn('lsSet("histRange", v); render(true);', APP)


class NoPageWideHas(unittest.TestCase):
    def test_no_body_has_rules(self):
        """TODO 213: a body:has(...) rule made every change on the page
        re-check the whole page's styles (~300 ms of a phone's Library
        switch). The page's state goes on <body> as pg-* classes instead,
        set by pageMarks() in app.js."""
        self.assertNotRegex(CSS, r"(^|[\s,}])(body|html|:root):has\(")
        for cls in re.findall(r"body\.(pg-[a-z]+)", CSS):
            self.assertIn(f'["{cls}", ', APP, cls)


class PopupFrame(unittest.TestCase):
    """TODO 226: the pop-ups are built from Settings' parts (Decision 73):
    a head with art or a glow, Settings rows, quiet buttons with ›, and the
    "change this" notes point at where the switch lives now."""
    def test_popups_use_the_settings_frame(self):
        for t in ("vpn", "skp", "nxt", "tip", "up", "where", "src", "pin", "ani", "mal", "tour", "pln", "fonts", "done"):
            self.assertIn(f'"{t}"', APP[APP.index("const DL2 = new Set(["):APP.index("function vpnGate(")])
        self.assertIn('DL2.has(m.t) ? "dl2" : ""', APP)
        self.assertIn(":is(.dl2,.match,.entry) .actions .btn::after{content:\"›\"", CSS)
        self.assertIn(":is(.dl2,.match,.entry) .actions .btn.pri{color:var(--accent-hi)", CSS)  # the main button is accent text, not a pill

    def test_vpn_notes_point_at_privacy(self):
        """D73 moved the ask-without-a-VPN switches to Privacy & VPN; the pop-ups said Online / Skipping."""
        self.assertIn('setLink("privacy", "Online episodes and downloads", setTabName("privacy"))', APP)  # Online & VPN on a PC
        self.assertIn('setLink("privacy", "AniSkip", setTabName("privacy"))', APP)
        self.assertNotIn("switch this off in Settings → Online episodes", APP)
        self.assertNotIn("switch this off in Settings → Skipping", APP)
        self.assertIn("setgo: (v, t) => { const tab = t.dataset.t; if (S.modal) closeModal();", APP)

    def test_vpn_is_a_settings_row(self):
        self.assertNotIn("vpnWait", APP)
        self.assertIn('srow("VPN", "", pkdo(dotTxt("Off", "live"))) + vpnList([...pts, "Turn a VPN on to start automatically"])', APP)
        self.assertIn('<b>Streaming site</b> sees ${ip}', APP)
        self.assertIn('<b>AniSkip</b> sees ${ip}', APP)
        self.assertIn('<ul class="vpn-pts">', APP)
        self.assertIn('.dl2 .vpn-pts{', CSS)
        self.assertIn('if (vpnMoved && S.modal?.t === "nxt") paintModal();', APP)  # still repainted live while the prompt is open

    def test_part_two(self):
        """The tour, playlists, fonts, the connect check and You finished: no
        switches or choice cards left, ‹ On › and Pick › like Settings."""
        self.assertIn('m.t === "rec" ? "recon dl2"', APP)
        self.assertIn('pick("Mark watched here", "recmark", null, [["1", "On"], ["0", "Off"]]', APP)
        self.assertIn('pick("Player layout", "tourlook", null,', APP)
        self.assertIn('pick(`Install ${g.name}`, "toolpick", g.id, [["on", "Install"], ["off", "Skip"]]', APP)
        self.assertIn('onoff("auto_progress_sync", "Send watched episodes", s.auto_progress_sync, !a.connected)', APP)
        self.assertNotIn('<button class="choice', APP)  # the old cards
        self.assertNotIn('class="sum2', APP)
        self.assertIn(".pkprev .lkv{width:280px", CSS)  # the player drawing has a size (it collapsed in Settings too)
        self.assertIn('T.choice === svc ? " pri" : ""}" data-a="tourconnect" data-v="${svc}"', APP)  # page 3's pick decides the last page's button

    def test_tour_offers_myanimelist(self):
        """Elias: the tour's account page offers MyAnimeList next to AniList (Decision 75)."""
        fn = APP[APP.index("const tourPickAcct ="):APP.index("const tourSwitches =")]
        for v in ('["anilist", "AniList",', '["mal", "MyAnimeList",', '["skip", "Skip for now",'):
            self.assertIn(v, fn)
        self.assertEqual(APP.count('["Connect an account?", ""'), 2)  # PC and Android
        self.assertNotIn("Connect AniList?", APP)
        self.assertIn('openModal({ t: v === "mal" ? "mal" : "ani" })', APP)  # the last page's Connect opens the picked one
        # Elias: logged in already, it still showed only AniList; now both services, Connect for the other
        self.assertIn("const tourPickAcct = (T, a, skipLine) => a.connected ? tourSvcRows(a)", APP)
        self.assertIn("if (a.connected) return tourSvcRows(a);", APP)

    def test_no_text_twice(self):
        """Elias: label + placeholder + help said the same thing; notes that add nothing are gone."""
        fn = APP[APP.index("function PlNameDlg() {"):APP.index("/* The icon picker:")]
        self.assertIn('placeholder="Name" aria-label="Name"', fn)
        self.assertNotIn('srow("Name"', fn)
        self.assertIn("@property --glow", CSS)  # a picked colour fades over
        self.assertIn("transition:--glow .6s", CSS)
        self.assertNotIn('"kept on this pc"', APP)
        self.assertNotIn("of ${b.length}`", APP)  # the step bar already counts

    def test_part_three(self):
        """Elias picked Edit, Remember the season before, Add shows and Which show is this (TODO 226)."""
        self.assertIn('m.t === "recap" || m.t === "plfd" ? m.t + " dl2"', APP)
        rc = APP[APP.index("function RecapDlg() {"):APP.index("const ppVideo =")]
        self.assertIn("dlHead(`Remember ${esc(p.label)}?`", rc)
        self.assertIn('data-a="recapoff">Don’t show this again</button>`, escBtn()', rc)
        self.assertNotIn("rcpf", APP + CSS)
        self.assertIn('dlHead("Add shows", plFindSum(p)', APP)
        self.assertIn('dotTxt("Added") : "Add<b>›</b>"', APP)
        self.assertIn(':is(.dl2,.match,.entry) .actions .btn.pri', CSS)
        self.assertNotIn('<span class="cap">your entry</span>', APP)
        self.assertNotIn("AniList has nothing under that name", APP)  # the field and the footer say it


class ContextMenuPolish(unittest.TestCase):
    """Tight Context Card across every right-click & #cm menu (2026-11-22)."""

    def test_shared_card_header_and_gliding_highlight(self):
        for fn in ("function cmHead(", "function cmMoveHl(", "function cmFire(", "function plMenuPatchRow(", "function cmRollFoot("):
            self.assertIn(fn, APP)
        # Every menu routes through cmShow with ARIA roles, UI-font keycaps, and backwards-only row entrance
        self.assertIn('m.setAttribute("role", "menu")', APP)
        self.assertIn('m.setAttribute("role", "dialog")', APP)
        self.assertIn('role="menuitem"', APP)
        self.assertIn("font:500 12px/1 var(--ui);color:rgba(243,243,241,.6)", CSS)  # plain letters in the UI font: O and 0 stay distinct
        self.assertIn("animation:cmRowIn .15s cubic-bezier(.22,1,.36,1) backwards", CSS)  # never blocks :active scale
        self.assertIn("z-index:35;", CSS)  # desktop #cm sits below modal .overlay (40); 61 only while no dialog is open (above the toast)
        self.assertIn("#cm .plseg-gl{", CSS)  # gliding segment pill in Layout popover
        self.assertIn('<div class="plml-in" id="plml-in"></div>', APP)  # persistent .cmhl across filter keystrokes
        self.assertNotIn("cm-target", CSS + APP)  # no accent ring outline on menu triggers or right-clicked tiles
        self.assertNotIn("--cm-ring", CSS + APP)
        self.assertIn('.ep[data-a=playep], .ep[data-a=unavail]', APP)  # unavailable episodes right-click too

    def test_add_to_playlist_goes_back(self):
        """Elias: "If you hit Add to Playlist you can't go back from there." The
        arrow, Esc, the left key and a phone's back return to the menu it came from."""
        self.assertIn('data-a="plmback" aria-label="Back"', APP)
        self.assertIn('ovOpen("cm", () => { if (!plMenuBack()) cmHide(); })', APP)
        self.assertIn('(e.key === "Escape" || (e.key === "ArrowLeft" && !$("#plmq")?.value)) && plMenuBack(true)', APP)
        hide = APP[APP.index("function cmHide("):]
        self.assertIn("plMenu.back = null;", hide[:hide.index("\n}\n")])  # closed: the next one starts fresh

    def test_option_3_thumbnail_card(self):
        # Elias picked mockup 3 (2026-11-22): the first A's thumbnail card, sized for a mouse
        self.assertIn("#cm .cmha.still{width:80px;height:45px}", CSS)
        self.assertIn("position:relative;z-index:1;height:34px;padding:0 9px;gap:9px;border-radius:8px;", CSS)  # 30px felt small (feel panel)
        self.assertIn("font:650 15px/1.2 var(--ui);color:var(--ink)", CSS)  # header title
        self.assertIn("width:272px;padding:5px;border-radius:14px;", CSS)
        self.assertIn("background:none;box-shadow:none;", CSS)  # keys are plain letters, no boxes

    def test_tight_for_mouse_and_keyboard(self):
        # The menu's corner sits at the pointer, as on every desktop (Elias, feel panel 2026-11-22)
        self.assertIn("Math.min(flipY ? py - h - yGap : py + yGap, botMax - h)", APP)
        self.assertNotIn("hOff", APP)
        self.assertNotIn("cmlab", APP + CSS)  # the temporary feel panel is gone
        # Only a keyboard opening lights a row; a mouse lights one after it moves
        self.assertIn('if (ddPtr !== "touch" && kb) m.querySelector(".mi")?.classList.add("sel");', APP)
        self.assertIn("if (r && cmShow.still)", APP)
        # Esc puts focus back on the tile only after a keyboard opening
        self.assertIn("if (restoreFocus && cmShow.kb) {", APP)
        # Close waits for its animation instead of a same-length timer
        self.assertIn('m.addEventListener("animationend", onEnd);', APP)
        # Destructive rows answer Delete / Backspace
        self.assertIn('e.key === "Delete" || e.key === "Backspace" ? "DEL"', APP)
        self.assertIn('"Remove from Home", "Del"', APP)
        # Add to another playlist grows out of the row menu; filtering resizes smoothly
        self.assertIn("cmShow(m, x, y, targetEl, cmAccent(item.color), exactPos, from);", APP)
        self.assertIn("cmMenuGrow.a = m.animate(", APP)
        # Layout switch never wraps; no repeated card on Layout or the show page ⋯
        self.assertIn("if (next) { next.focus(); cmFire(next); }", APP)
        self.assertNotIn('eyebrow: "Layout"', APP)
        # Very subtle: no icon spins or tilts, no accent fill on the primary highlight


class ArrowButtonsPolish(unittest.TestCase):
    """Soft filled squircle arrows across Home, Show, Browse, Calendar and the date picker (2026-11-22)."""

    def test_soft_squircle_arrows_everywhere(self):
        # One .arr: no outline circles, no double borders, both arrows the same (no grey disc on > alone)
        self.assertIn(".arr{width:34px;height:34px;border:0;border-radius:10px;background:rgba(255,255,255,.06);box-shadow:none;", CSS)
        self.assertNotIn('.sp2 .eps-head .ctl .arr[data-d="1"]{background:rgba(255,255,255,.1)}', CSS)
        self.assertNotIn(".home2.wide .hsec .arr:disabled{opacity:0", CSS)
        self.assertNotIn(".hsec .arr{width:32px;height:32px;border-radius:999px;", CSS)
        # Directional hover nudge and press response on .arr, Calendar .airnav, and date picker
        # (one rule for every arrow: a second one on the svg made > move further than <)
        self.assertIn(">.i-chevr>*{transform:translateX(1.5px)}", CSS)
        self.assertIn(">.i-chevl>*{transform:translateX(-1.5px)}", CSS)
        self.assertNotRegex(CSS, r"\.(arr|pka|cal-h button|airnav \.i)[^{}]*:(hover|active)[^{}]*\.ico\{transform")
        self.assertIn(".airnav{display:inline-flex;align-items:center;gap:2px;height:34px}", CSS)
        # Browse season and Calendar titles slide in the step direction (including return via Today & async repaint)
        self.assertIn("S.br.stepDir = +v; S.br.stepAt = performance.now();", APP)
        self.assertIn("airgo: (v) => airTurn(+v, ", APP)
        self.assertIn("if (tgt !== cur) return airTurn(tgt > cur ? 1 : -1, go);", APP)
        self.assertIn(".airp2>.airold{position:absolute;", CSS)  # the leaving page stands where it stood: .airwk's own position must not win
        self.assertIn("@keyframes stepInR{from{opacity:.45;transform:translateX(8px)}}", CSS)  # never blinks out on fast clicks
        self.assertIn(".sp2 .eps-head .ctl .arr{color:rgba(243,243,241,.92);background:var(--glass);", CSS)  # readable on bright art
        # Date picker: fixed 6-row height (0px jump), 34px targets, in-place month patch preserves focus
        self.assertIn(".cal-g{grid-auto-rows:32px;min-height:202px;align-content:start}", CSS)
        self.assertIn(".cal-h button{width:34px;height:34px;border-radius:10px;", CSS)
        self.assertIn('n.classList?.contains("pka") ? "pka|" + n.dataset.d', APP)
        self.assertNotIn(".cm-i-close{transform:rotate", CSS)
        self.assertNotIn("#cm .cmhl.pri{", CSS)
        # No bare .warn callout rule leaking a curved border-left onto #cm .cmhl.warn
        self.assertNotRegex(CSS, r"(?m)^\.warn\{")
        # Caution hover applies consistently to state-clearing/unpinning rows too
        self.assertIn('data-w="${!done}" data-warn="1"', APP)
        self.assertIn('p.pinned ? \'data-warn="1"\' : ""', APP)


class ScrollbarPolish(unittest.TestCase):
    """Floating overlay scrollbar on desktop and arrow-free inner scrollbars."""

    def test_chromium_webkit_scrollbars_are_not_overridden_by_standard_thin(self):
        # In Chromium 121+, scrollbar-width:thin disables ::-webkit-scrollbar and draws native arrows.
        # Every scrollbar-width:thin must stay inside the Firefox-only @supports block.
        without_supports = re.sub(r"@supports not selector\(::-webkit-scrollbar\)\{[^}]*\{[^}]*\}\}", "", CSS)
        self.assertNotIn("scrollbar-width:thin", without_supports)
        self.assertIn("@supports not selector(::-webkit-scrollbar){", CSS)
        self.assertIn("::-webkit-scrollbar-button{display:none;width:0;height:0}", CSS)
        self.assertIn("background-clip:content-box", CSS)

    def test_desktop_overlay_scrollbar_markup_and_rules(self):
        self.assertIn('<div id="sbar" aria-hidden="true"><i></i></div>', HTML)
        self.assertIn("@media not (pointer:coarse){", CSS)
        self.assertIn("html{scrollbar-width:none}html::-webkit-scrollbar{display:none}", CSS)
        self.assertIn("#sbar{display:block;position:fixed;right:0;top:74px;bottom:48px;", CSS)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_overlay_scrollbar_metrics(self):
        fn = re.search(r"function sbarMetrics\([^)]*\) \{.*?\n\}\n", APP, re.S).group(0)
        out = run_js(fn + """return [
            sbarMetrics(900, 900, 0, 800),
            sbarMetrics(2000, 1000, 0, 800),
            sbarMetrics(2000, 1000, 500, 800),
            sbarMetrics(2000, 1000, 1000, 800),
            sbarMetrics(50000, 1000, 49000, 800),
            sbarMetrics(2000, 1000, 0, 20),
        ];""")
        self.assertEqual(out[0], {"show": False, "h": 0, "y": 0})
        self.assertEqual(out[1], {"show": True, "h": 400, "y": 0})
        self.assertEqual(out[2], {"show": True, "h": 400, "y": 200})
        self.assertEqual(out[3], {"show": True, "h": 400, "y": 400})
        self.assertEqual(out[4], {"show": True, "h": 36, "y": 764})  # min thumb height clamped
        self.assertEqual(out[5], {"show": True, "h": 20, "y": 0})    # never taller than track



class DropdownMenuPolish(unittest.TestCase):
    """Unified Glass Card across every desktop #ddm dropdown (2026-11-22)."""

    def test_glass_card_gliding_highlight_and_scroll_fades(self):
        for fn in ("function ddScrollFade(", "function ddMoveHl(", "function ddOpen(", "function ddClose(", "function ddPick("):
            self.assertIn(fn, APP)
        # Matches #cm glass surface, tight 34px rows, capped width, thin scrollbar & deep fades, no left bar
        self.assertIn("max-width:min(320px,calc(100vw - 20px));", CSS)
        self.assertIn("#ddm:not(.sheet) .ddhl{", CSS)
        self.assertIn("#ddm:not(.sheet) .ddl.fade-b{", CSS)
        self.assertIn("scrollbar-width:thin;scrollbar-color:rgba(255,255,255,.2) transparent", CSS)
        self.assertIn("#ddm:not(.sheet) .ddl::-webkit-scrollbar{width:4px}", CSS)
        self.assertNotIn("#ddm:not(.sheet) button.on::before{", CSS)
        self.assertIn("@keyframes ddCardIn{", CSS)
        self.assertIn("@keyframes ddCardOut{", CSS)
        self.assertIn("@keyframes ddCkDraw{", CSS)
        self.assertIn("@keyframes ddChevBack{", CSS)
        # Active season keeps its episode count alongside the check; Settings parent row stays lit & matches .pkm width
        self.assertIn('<small class="r">${esc(o.dataset.r)}</small>', APP)
        self.assertIn('<span class="ddck" aria-hidden="true">${ico("check")}</span>', APP)
        self.assertIn("#ddm.pkdd:not(.sheet) button{justify-content:center;", CSS)  # Settings values centred (TODO 273)
        self.assertIn(".set2 .srow:is(:hover,:focus-within,:has(.pk.ddon))", CSS)
        self.assertIn("pk?.querySelector(\".pkm\")", APP)
        # Commits at 0ms, restores focus across async render(), keeps zoompick animation, cleans ddEat on pointerup
        self.assertIn("function ddReattach()", APP)
        self.assertIn("if (e.button === 0 || ddPtr !== \"mouse\") ddEat = Date.now(); ddClose(false);", APP)
        self.assertIn("ddToggledFl = sel.closest(\"label.fl\")", APP)
        self.assertIn('document.addEventListener("pointerup", ddClearPress, true);', APP)
        self.assertIn("Math.hypot(e.clientX - ddPtr0.x, e.clientY - ddPtr0.y) < 4", APP)
        # Narrow-desktop .fdrop filter popovers match with gliding highlight & keyboard nav
        self.assertIn("function fdropMoveHl(", APP)
        self.assertIn(".lib2 .filters>.fdrop .fdhl{", CSS)
        # Keyboard: blocks ArrowLeft/Right & PageUp/Down, first/repeated type-ahead cycles immediately, mouse open starts unhighlighted
        self.assertIn("ddKb = !!kb; ddStill = !kb;", APP)
        self.assertIn('e.key === "ArrowLeft" || e.key === "ArrowRight"', APP)
        self.assertIn('e.key === "PageDown" || e.key === "PageUp"', APP)
        self.assertIn("lbl.scrollWidth > lbl.clientWidth + 1", APP)
        # Close waits on animationend, measures real #nav/#status, and .fl chevron rotates while open
        self.assertIn('m.addEventListener("animationend", ddClose.end);', APP)
        self.assertIn(".lib2 .fl.ddon:has(select)::after{transform:rotate(180deg)}", CSS)
        self.assertIn('"ddon"', APP.split("const LIVE_CLASSES", 1)[1].split("\n", 1)[0])
        # Sonnet R1: chip width glides on pick, chip lists keep one width, arrows stop at the ends, focus ring, aria-expanded
        self.assertIn('trig.animate([{ width: w0 / z + "px", overflow: "hidden" }', APP)
        self.assertIn("ddRestore.w0", APP)
        self.assertIn('sel.closest(".fl") ? 0 : p.width', APP)
        self.assertIn('const libChip = sel.dataset.a === "filt" && sel.closest(".fl");', APP)
        self.assertIn('m.style.minWidth = (libChip ? box.width / z :', APP)
        self.assertNotIn("#ddm:not(.sheet) button.on{color:#fff;font-weight:600}", CSS)
        self.assertNotIn("% bs.length]", APP)
        self.assertIn(".lib2 .fl:has(select:focus-visible),.pk .pkm:has(select:focus-visible){", CSS)
        self.assertIn('sel.setAttribute("aria-expanded", "true");', APP)


class SubtitleSettingsUI(unittest.TestCase):
    """Expanded Subtitle look rows, ASS modes, and live preview in Settings -> Subtitles."""

    def test_subtitle_look_rows_and_live_preview(self):
        fn = APP[APP.index("function subsGroup("):APP.index("function skipGroup(")]
        for row in ('"Preferred audio"', '"Preferred subtitles"', '"Hide [SDH] cues"',
                    '"Styled subtitles"', '"Font"', '"Size"', '"Bold"', '"Colour"',
                    '"Outline"', '"Outline colour"', '"Edge softness"', '"Line spacing"',
                    '"Background"', '"Position"'):
            self.assertIn(f"srow({row},", fn)
        self.assertIn("${subPreview(m)}", fn)
        self.assertIn("${pf.reset}", fn)
        self.assertIn('profileRow("sub", m)', fn)
        self.assertIn('data-a="fontpick"', fn)
        self.assertIn("function profileSavePop(", APP)
        self.assertIn('"__custom__", "Save current…"', APP)
        self.assertIn('"__custom__", "Custom colour…"', APP)
        self.assertIn('"__custom__", "Custom size…"', APP)
        self.assertIn("function subColorPick(", APP)
        self.assertIn("function subSizePick(", APP)
        self.assertIn("loadUserFonts(mine);", fn)
        self.assertIn(".set2 .subprev{position:sticky;top:68px;", CSS)
        self.assertIn(".subpop{position:fixed;z-index:85;", CSS)
        self.assertIn(".subpop input.cp-range,.subpop input.cp-range:hover:not(:disabled){", CSS)
        self.assertIn('data-custom="1"', APP)
        self.assertIn(".subprev .sp-frame{", CSS)
        self.assertIn(".subprev .sp-frame.bg-check{", CSS)
        self.assertIn(".subprev .sp-bgs{", CSS)
        self.assertIn('data-a="subbg"', APP)
        self.assertIn('g.querySelectorAll(".sub,.pairbox,.dirpick,.subprev")', APP)
        self.assertIn('foldRow("sub_extra", "Outline, spacing &amp; position"', fn)

    def test_settings_collapsible_sections_everywhere_they_belong(self):
        for call in (
            'foldRow("er", "Easy-read subtitles"',
            'foldRow("sub_extra", "Outline, spacing &amp; position"',
            'foldRow("mouse", "Mouse on the picture"',
            'foldRow("recap", "Season reminder"',
            'foldRow("fonts", "Fonts"',
            'foldRow("extra", "Extra folders"',
            'foldRow("upscale", title',
            'foldRow("tools", "Tools"',
            'foldRow("files", "Files &amp; server"',
            'foldRow(key, esc(h)',
        ):
            self.assertIn(call, APP)
        self.assertIn('for (let f = r?.closest?.(".er-fold"); f; f = f.parentElement.closest(".er-fold"))', APP)  # a fold in a fold opens both
        self.assertIn('foldSet("recap", true, true)', APP)
        self.assertIn('foldSet("upscale", true, true)', APP)
        self.assertIn('foldSet("er", true, true)', APP)
        self.assertIn('broken: u.error ? esc(u.error)', APP)
        self.assertIn(".fold-stat{", CSS)


class PlayerProfilesUI(unittest.TestCase):
    """Settings -> Player gets the subtitle look's profile row (TODO 296)."""

    def test_player_profile_row_shares_the_subtitle_parts(self):
        fn = APP[APP.index("function playerGroup("):APP.index("const PLAYER_PRESET_LIST")]
        self.assertIn('profileRow("player", m)', fn)
        self.assertIn("${pf.row}", fn)
        self.assertIn("${pf.reset}", fn)
        self.assertIn('url: "/api/player/profile"', APP)
        self.assertIn('pick(`${PROFILES[kind].what[0].toUpperCase()}', APP)
        self.assertIn('sel.dataset.a === "pf" ? profileSavePop(sel.dataset.k, sel)', APP)
        self.assertNotIn("Set as default", APP)  # removed (Elias, 2026-11-28): Reset always goes to the built-in default
        for a in ("pf:", "pfsave:", "pfdel:", "pfreset:"):
            self.assertIn(f"  {a} (", APP)
        self.assertIn('["Profile", "player",', APP)
        self.assertIn('["youtube", "YouTube"], ["netflix", "Netflix"], ["prime", "Prime Video"], ["vlc", "VLC"]', APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_profile_row_evaluates(self):
        parts = APP[APP.index("const PROFILES = {"):APP.index("function profileSavePop(")]
        r = run_js(f"""S.settings = {{ mpv: {{}} }};
const esc = (x) => String(x);
const srow = (t, h, c) => `[${{t}}|${{h}}|${{c}}]`;
const pick = (label, act, k, opts, cur) => `${{label}}:${{act}}:${{k}}:${{cur}}:${{opts.map((o) => o[0]).join(",")}}`;
const SUB_PRESET_LIST = [["own", "My config"], ["animehub", "Anime Hub"]];
const PLAYER_PRESET_LIST = [["own", "My config"], ["animehub", "Anime Hub"], ["mpv", "Plain mpv"]];
let phone = true; const isPhone = () => phone;
{parts}
const pc = (m) => {{ phone = false; const x = profileRow("player", m); phone = true; return x; }};
return {{ pcFresh: pc({{}}), pcTweaked: pc({{ player_profile: "custom", player_default_profile: "animehub", player_profiles: [] }}),
   fresh: profileRow("player", {{}}),
  tweaked: profileRow("player", {{ player_profile: "custom", player_default_profile: "animehub", player_profiles: [] }}),
  saved: profileRow("player", {{ player_profile: "p_1", player_default_profile: "animehub", player_profiles: [{{ id: "p_1", name: "Desk" }}] }}) }};""")
        self.assertIn("Player profile:pf:player:animehub:own,animehub,mpv,__custom__", r["fresh"]["row"])
        self.assertEqual(r["fresh"]["reset"], "")
        self.assertIn(":custom:own,animehub,mpv,custom,__custom__", r["tweaked"]["row"])
        self.assertIn('data-a="pfsave" data-v="player"', r["tweaked"]["row"])
        self.assertIn("Reset to Anime Hub", r["tweaked"]["reset"])
        self.assertIn('data-a="pfdel" data-v="player"', r["saved"]["row"])
        self.assertNotIn("pfdef", r["saved"]["row"])
        self.assertIn("Reset to Anime Hub", r["saved"]["reset"])
        # On the PC the row always has its line, with the ways back in it: nothing below moves.
        self.assertIn("|Sets everything below", r["pcFresh"]["row"])
        self.assertRegex(r["pcTweaked"]["row"], r"\|Your own mix\..*Save as profile.*Reset to Anime Hub")
        self.assertEqual(r["pcTweaked"]["reset"], "")


class PlayerKeysTwoSlotsUI(unittest.TestCase):
    """Settings -> Player -> Keys (TODO 296): 27 actions in 4 groups, a second key each."""

    def actions(self):
        groups = APP[APP.index("const HK_GROUPS = ["):APP.index("const HK_SHOWN = {")]
        if shutil.which("node"):
            return run_js(groups + "\nreturn HK_ACTIONS.map(([a]) => a);")
        ids = re.findall(r'\["([a-z_0-9]+)", "[^"]+"\]', groups)
        return ids + [f"pct_{n}0" for n in range(1, 10)]

    def test_groups_cover_every_server_action(self):
        from animehub import settings
        self.assertEqual(sorted(self.actions()), sorted(settings.PLAYER_KEYS))
        self.assertEqual(set(settings.PLAYER_KEYS2), set(settings.PLAYER_KEYS))
        self.assertIn('data-a="hkclear"', APP)
        self.assertNotIn('data-a="hkreset', APP)  # no per-key undo or Reset all keys: the profile resets
        self.assertIn("setPost({ mpv_keys: over[0], mpv_keys2: over[1] })", APP)
        self.assertIn(".hkx{position:absolute;", CSS)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_taking_and_clearing_slots(self):
        from animehub import settings
        consts = APP[APP.index("const HK_GROUPS = ["):APP.index("function hkGroup(")]
        logic = APP[APP.index("function hkMoved() {"):APP.index("/* A mouse button while waiting:")]
        r = run_js(f"""S.settings = {{ mpv: {{ keys: {json.dumps(settings.PLAYER_KEYS)}, keys2: {json.dumps(settings.PLAYER_KEYS2)},
  key_defaults: {json.dumps(settings.PLAYER_KEYS)}, key2_defaults: {json.dumps(settings.PLAYER_KEYS2)} }} }};
{consts}
{logic}
const a = hkMoved(); const noteA = hkPut(a, "forward_10", 2, "l");
const b = hkMoved(); const noteB = hkPut(b, "back_10", 1, "m");
const c = hkMoved(); hkPut(c, "pause", 1, "p");
const d = hkMoved(); hkPut(d, "pause", 2, "");
return {{ a, noteA, b, noteB, c, d }};""")
        self.assertEqual(r["a"], [{}, {"forward_10": "l"}])
        self.assertEqual(r["noteA"], "")
        self.assertEqual(r["b"], [{"back_10": "m", "mute": ""}, {}])  # m was Mute's
        self.assertEqual(r["noteB"], "m was Mute — that has no key now")
        self.assertEqual(r["c"], [{"pause": "p"}, {"pause": ""}])  # its own second key gives p up
        self.assertEqual(r["d"], [{}, {"pause": ""}])


class AniCliUpgradeNoticeUI(unittest.TestCase):
    """Noticing and upgrading ani-cli from the status line, Home, show pages,
    Settings (PC + Android), and playback failures."""

    def test_poll_repaint_leaves_an_unchanged_dialog_alone(self):
        """The upgrade loop repaints every 0.7 s; the same HTML must not
        rebuild the dialog and replay its rise-in (TODO 299)."""
        paint = APP.split("function paintModal(focus) {", 1)[1].split("\nfunction ", 1)[0]
        self.assertIn('const same = dlg._html === body && m.t !== "entry";', paint)
        self.assertIn('el.querySelector(".dialog")._html = body;', paint)
        self.assertLess(paint.index("if (same)"), paint.index("dlg.innerHTML = body;"))
        self.assertIn('else if ((m.t === "tour" || m.t === "aniup" || m.t === "dlsetup" || m.t === "rec") && !focus) dlgPicks(dlg, () => morphHTML(dlg, body));', paint)  # Updating… changes in place

    def test_notice_surfaces_and_dialog_wired(self):
        self.assertIn('"aniup"', APP.split("const DL2 = new Set(", 1)[1].split(")", 1)[0])
        self.assertIn("function AniUpDlg()", APP)
        self.assertIn("function aniUpChip()", APP)
        self.assertIn("function aniBanner(", APP)
        self.assertIn("${aniUpChip()}${upChip()}", APP)
        self.assertIn(".setb.has-upd:after,.setb.has-warn:after{", CSS)
        self.assertIn(".ani-bar{", CSS)
        self.assertIn("if (res.anicli_update)", APP)
        self.assertIn("if (r.anicli_update)", APP)
        # Android termuxReady flags outdated / unsupported ani-cli instead of saying Found
        self.assertIn("!s.stream?.outdated && s.stream?.check?.ok !== false", APP)
        self.assertIn("Update in Termux", APP)
        # Post-upgrade refresh: loadSettings uses no-store + sequence guard, and upgrade repaints underlying view + clears frMemo
        self.assertIn('const res = await fetch("/api/settings", { cache: "no-store" });', APP)
        self.assertIn("if (seq !== setSeq) return S.settings;", APP)
        self.assertIn('if (nowSig !== wasSig && (S.view === "home" || S.view === "fr" || S.view === "settings")) render(true);', APP)
        self.assertNotIn('if (S.modal?.t === "aniup" || S.modal?.t === "tour") paintModal(); else if (S.view === "settings"', APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_ani_state_and_chips_evaluate_cleanly(self):
        state_fn = APP[APP.index("function aniState("):APP.index("function aniBanner(")]
        out = run_js(f"""const ico = () => "";
S.settings = {{ tools: {{ "ani-cli": "/usr/bin/ani-cli" }}, stream: {{ version: "5.1.0", outdated: true, min_version: "5.2", upgrade_method: "download" }} }};
{state_fn}
const broken = {{ state: aniState(), chip: aniUpChip() }};
S.settings.stream = {{ version: "5.2.0", outdated: false, update: {{ version: "5.2.1", url: "https://example.com" }}, upgrade_method: "download" }};
const opt = {{ state: aniState(), chip: aniUpChip() }};
S.settings.stream = {{ version: "5.2.1", outdated: false, update: null, upgrade_method: "download" }};
const ok = {{ state: aniState(), chip: aniUpChip() }};
return {{ broken, opt, ok }};""")
        self.assertTrue(out["broken"]["state"]["broken"])
        self.assertIn("Update ani-cli", out["broken"]["chip"])
        self.assertIn("warn", out["broken"]["chip"])
        self.assertFalse(out["opt"]["state"]["broken"])
        self.assertTrue(out["opt"]["state"]["need"])
        self.assertIn("ani-cli 5.2.1 is out", out["opt"]["chip"])
        self.assertFalse(out["ok"]["state"]["need"])
        self.assertEqual(out["ok"]["chip"], "")


def node_js(js):
    """Run a small script under node (fed on stdin) and parse its JSON output."""
    out = subprocess.run(["node", "-"], input=js, capture_output=True, text=True, encoding="utf-8", timeout=20)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


class AppReviewFrontendFixes(unittest.TestCase):
    """The app review's M21 / L11-L13 frontend findings stay fixed."""

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_font_rules_cannot_be_broken_out_of(self):
        code = APP[APP.index("const userFam = "):APP.index("/* The added fonts as last seen")]
        out = node_js(code + """
const evil = { id: "x", url: 'a.ttf");}body{color:red}/*', bold: "b.ttf\\")\\n}</style><script>" };
console.log(JSON.stringify({ css: fontFace(evil), plain: fontFace({ id: "My Font.ttf", url: "/user-fonts/My Font.ttf" }), fam: cssFam('Evil";}<b>\\\\x') }));""")
        self.assertEqual(out["css"].count("{"), 2)  # two @font-face rules and nothing else
        self.assertEqual(out["css"].count("}"), 2)
        self.assertNotIn("</style", out["css"])
        self.assertIn('src:url("/user-fonts/My%20Font.ttf")', out["plain"])
        self.assertEqual(out["fam"], "Evilbx")
        self.assertIn('style="font-family:&quot;${esc(cssFam(f.family))}&quot;, var(--ui)"', APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_playlist_colour_is_a_hex_colour_or_the_default(self):
        line = re.search(r"const plColor = .*", APP).group(0)
        out = node_js(line + '\nconsole.log(JSON.stringify([plColor({ color: "#a1b2c3" }), plColor({ color: "red;background:url(x)" }), plColor({})]));')
        self.assertEqual(out, ["#a1b2c3", "rgba(255,255,255,.32)", "rgba(255,255,255,.32)"])
        self.assertNotIn('--plk:${esc(p.color || "#ecebe8")}', APP)

    def test_injection_sinks_are_escaped(self):
        self.assertIn('want ? dotTxt(`${esc(want)} is out`, "ok")', APP)
        guard = APP[APP.index("async function openExternal(url) {"):][:260]
        self.assertIn(r'if (!/^https?:\/\//i.test(String(url || ""))) return;', guard)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_closing_a_lower_layer_never_pops_the_one_above(self):
        code = APP[APP.index("const OV = [];"):APP.index("/* Swipe down to close")]
        out = node_js("""
let backs = 0;
const history = { pushState() {}, replaceState() {}, back() { backs++; } }, scrollY = 0;
const navSnap = () => ({}), location = { href: "" };
const setTimeout = (f) => f();
""" + code + """
ovOpen("cm", () => {}); ovOpen("modal", () => {});
ovClosed("cm");
const mid = { backs, names: OV.map((o) => o.name) };
ovClosed("modal");
console.log(JSON.stringify({ mid, end: { backs, names: OV.map((o) => o.name) } }));""")
        self.assertEqual(out["mid"], {"backs": 0, "names": ["modal"]})
        self.assertEqual(out["end"], {"backs": 1, "names": []})
        # a playlist opened from the playlist menu takes the menu's entry, like pushNav
        self.assertIn("const inOv = !!history.state?.ov; if (inOv) OV.length = 0;", APP)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_the_app_offers_aniskip_once(self):
        """TODO 348: AniSkip is off until asked for and the PC's switch doesn't
        reach the phone, so the Android app asks at the first play there."""
        code = (APP[APP.index("const skipOffer = "):APP.index("function SkOfferDlg()")]
                + APP[APP.index("async function play(id, version = 0"):APP.index("  if (S.settings?.android) return pcPlay(")] + "}\n"
                + "const A = {" + APP[APP.index("  skoffer: async (on) => {"):APP.index("  skpno: () =>")] + "};")
        out = node_js("""
const S = { settings: null, modal: null }, log = [];
const recapOn = () => false, awayDevice = () => true, playWhere = () => "phone", aniskipAsk = () => S.settings.aniskip;
const openModal = (m) => { S.modal = m; }, closeModal = () => { S.modal = null; }, toast = () => log.push("toast");
const vpnGate = (go, skp) => { log.push("vpn " + skp); go(true); };
const phonePlay = (id, v, f, m, skipOk) => log.push(id + " " + skipOk);
let down = false;
const setPost = async (b) => { if (down) throw Error("down"); return Object.assign(S.settings, b); };
""" + code + """
const run = async (set, id, on) => {
  S.settings = { android: true, aniskip: false, aniskip_asked: false, skip: { op: "prompt", ed: "off" }, ...set }; S.modal = null; log.length = 0;
  await play(id); const asked = S.modal?.t || null; if (asked === "skoffer") await A.skoffer(on);
  const first = [asked, ...log]; log.length = 0; if (S.modal) return first; await play("b"); return [...first, "then", S.modal?.t || null, ...log];
};
(async () => {
  const r = { yes: await run({}, "a", true), no: await run({}, "a", false), online: await run({}, "stream:1:1", true) };
  down = true; r.down = await run({}, "a", true); down = false;
  r.off = await run({ skip: { op: "off", ed: "off" } }, "a"); r.browser = await run({ android: false }, "a"); r.old = await run({ aniskip_asked: undefined }, "a");
  console.log(JSON.stringify(r));
})();""")
        self.assertEqual(out["yes"], ["skoffer", "a true", "then", "skp"])
        self.assertEqual(out["no"], ["skoffer", "a false", "then", None, "b undefined"])
        self.assertEqual(out["online"][:3], ["skoffer", "vpn false", "stream:1:1 true"])  # the VPN question doesn't ask it again
        self.assertEqual(out["down"], ["skoffer", "toast", "a false", "then", "skoffer"])
        for k in ("off", "browser", "old"):
            self.assertEqual(out[k], [None, "a undefined", "then", None, "b undefined"], k)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_a_late_settings_answer_never_undoes_a_newer_one(self):
        code = APP[APP.index("let setSeq = 0"):APP.index("async function loadSettings()")]
        out = node_js("""
const S = { settings: { v: 0 } }, pend = [];
const api = (url, body) => new Promise((res) => pend.push(() => res({ v: body.v })));
""" + code + """
(async () => {
  const a = setPost({ v: 1 }), b = setPost({ v: 2 });
  const readSeq = setSeq; // a loadSettings() started now is outdated by any later save
  pend[1](); await b; pend[0](); await a;
  const third = setPost({ v: 3 }); const outdated = readSeq !== setSeq; pend[2](); await third;
  const err = applySettings({ error: "nope" });
  console.log(JSON.stringify({ v: S.settings.v, outdated, err }));
})();""")
        self.assertEqual(out, {"v": 3, "outdated": True, "err": False})
        # every save goes through it: no stray S.settings = r left
        self.assertEqual(re.findall(r"S\.settings = r\b", APP), ["S.settings = r"])  # only inside applySettings
        self.assertNotIn('api("/api/settings"', APP)  # saves go through setPost
        self.assertIn("if (!phoneGroup.busy) { phoneGroup.busy = true; api(\"/api/remote\")", APP)
        self.assertIn("if (!syncGroup.busy) { syncGroup.busy = true; api(\"/api/peer\")", APP)

    def test_keys_sheet_and_phone_player_are_modal_for_keys(self):
        self.assertIn('<div id="keys" role="dialog" aria-modal="true" aria-label="Keys" tabindex="-1"></div>', HTML)
        self.assertIn("#keys:focus{outline:none}", CSS)
        self.assertIn("body.modal-open{overflow:visible}", CSS)  # PC: only <html> is held still, so sticky lists don't jump under a dialog
        self.assertIn('if (S.menu === "keys" && e.key === "Tab") {', APP)
        self.assertIn('if (!inInput && !e.ctrlKey && !e.altKey && !e.metaKey && S.menu !== "keys") {', APP)
        handler = APP[APP.index('if (PP.id && !PP.closing && $("#pp")) {'):]
        self.assertLess(handler.index("return;"), handler.index('if (e.key === "/" && !inInput) { e.preventDefault(); openSearch(); return; }'))
        self.assertIn('$$("#modal .overlay:not(.leave) :is(button,select,input:not([hidden]):not([type=hidden]),textarea,a[href]):not(:disabled)")', APP)
        self.assertIn("if (!f.length) { e.preventDefault(); return; }", APP)
        # number keys and / still jump away from the sheet (Decision 84): they sit before the guard
        keys = APP[APP.index("const tab = TABS[+e.key - 1];"):]
        self.assertLess(keys.index('if (e.key === "?")'), keys.index('S.menu !== "keys") {'))

    def test_pc_downloads_only_offer_aired_episodes_and_report_errors(self):
        self.assertIn("const pcOk = e.slots.some((s) => s.online) ? !!x.online : x.number <= (e.aired || 0);", APP)
        self.assertIn("dl: pcDl ? pcOk && !dlJob(dlId) :", APP)
        clear = APP[APP.index("  dlclear: () => {"):APP.index("  tipgo:")]
        self.assertLess(clear.index("if (!r || r.error) return toast("), clear.index("S.pcDl = S.pcDl.filter(keep)"))
        self.assertNotIn(".catch(() => {})", clear)
        cancel = APP[APP.index("  dlcancel: (v, t) => {"):APP.index("  dlclear:")]
        self.assertIn('if (r?.error) toast(r.error, "err");', cancel)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_a_broken_show_hash_never_stops_the_boot(self):
        line = re.search(r"const hashDec = .*", APP).group(0)
        out = node_js(line + '\nconsole.log(JSON.stringify([hashDec("%E0%A4%A"), hashDec("Blue%20Box")]));')
        self.assertEqual(out, ["%E0%A4%A", "Blue Box"])
        self.assertNotIn("decodeURIComponent(hashShow[1])", APP)

    def test_no_dashed_rules_and_no_dead_code(self):
        self.assertNotIn("dashed", re.sub(r"/\*.*?\*/", "", CSS, flags=re.S))
        for gone in ("const kbH = ", "const tgl = ", "const SHIELD = "):
            self.assertNotIn(gone, APP)
        for gone in (".cbg", ".plcapm", ".ddcap", ".aright", ".lkcard"):
            self.assertNotIn(gone, CSS)

    def test_disk_online_switch_and_immediate_sub_dub_pill(self):
        """TODO 324: Disk | Online pill on downloaded shows, immediate Sub | Dub
        without waiting for linked, Settings choice, and Home/context-menu parity."""
        self.assertIn('const SLSRCS = [["local", "Disk"], ["online", "Online"]];', APP)
        self.assertIn('const SWSRC = [["online", "Switch to online"], ["local", "Stay on disk"]];', APP)
        # Sub/Dub pill is gated on availability (not linked), removing the first-open wait
        self.assertIn("const canOnline = ready && e.online.available && !upcoming;", APP)
        self.assertIn('const modeSeg = canOnline ? `<span class="seg', APP)
        self.assertIn('const srcSeg = hasLocal && hasOnline ? `<span class="seg" role="group" aria-label="Playback source"', APP)
        self.assertIn('data-a="ssrc"', APP)
        self.assertIn('api("/api/stream/source", { media_id: e.id, source: v })', APP)
        # Context menu offers "Play on disk" when playing online
        self.assertIn('if (playOnline) rows.push(cmRow("playep", verId, "folder", "Play on disk", "O"));', APP)
        # Settings row and search index
        self.assertIn('Sub/Dub on downloaded shows', APP)
        self.assertIn('"stream_mode_switch"', APP)
        # In-place tile patching updates data-v and phone bottom Play bar
        self.assertIn("tile.dataset.v = el.dataset.v;", APP)
        self.assertIn("paintPortals();", APP[APP.index("function patchShow"):APP.index("function watchPatch")])
        self.assertIn('".eps-head .srcl"', APP[APP.index("function patchShow"):APP.index("function watchPatch")])  # TODO 366: "E04 on disk" stayed after a delete
        # Home respects per-entry source_prefs
        self.assertIn("function applySourcePref(s, sea, ep)", APP)
        # CSS spacing on desktop & phone wrap guard
        self.assertIn(".sp2 .eps-head .ctl .seg+.seg{margin-left:8px}", CSS)
        self.assertIn(".sp2.frpage .eps-head:has(.seg+.seg){flex-wrap:wrap;row-gap:8px}", CSS)

def fn_src(name, src=None):
    """The source of a top-level `function name(` in app.js, up to its closing brace."""
    src = src or APP
    a = src.index("\nfunction %s(" % name) + 1 if ("\nfunction %s(" % name) in src else src.index("\nasync function %s(" % name) + 1
    return src[a:src.index("\n}\n", a) + 3]


# Runs app.js code with the names in `defs` real and every other unknown
# name a do-nothing stub that prints as "" (names in `missing` stay undefined).
STUBS = """
const stub = new Proxy(function () {}, { get: (t, k) => k === Symbol.toPrimitive ? () => "" : stub, apply: () => stub });
function runWith(code, defs, call, missing = []) {
  const ctx = new Proxy({}, { has: (t, k) => typeof k === "string" && !missing.includes(k) && (k in defs || !(k in globalThis)),
    get: (t, k) => k === Symbol.unscopables ? undefined : k in defs ? defs[k] : stub, set: (t, k, v) => { defs[k] = v; return true; } });
  return new Function("ctx", "with (ctx) { " + code + "; return " + call + "; }")(ctx);
}
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class JournalHistoryStrip(unittest.TestCase):
    """Decision 125: the PC's History is one sideways row of scenes, day by day."""

    def js(self, body):
        return node_js(STUBS + "const code = %s;\n" % json.dumps("\n".join(map(fn_src, ("histDays", "epsLabel", "HistStrip", "jhNone", "jSpan", "daySpan", "jElsewhere")))) + """
const base = { JH_GHOST: "", J_SPAN: { "1mo": "last 30 days" }, jDevEvents: () => [], acct: () => "AniList", aniMode: () => true, isMal: () => false, watchKind: (k) => k !== "plan" };
const dayKey = (d) => `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
const at = (day, h, m = 0) => new Date(2026, 9, day, h, m);
const ev = (show, code, when, more = {}) => ({ show, title: show, code, at: when, kind: "watch", art: "/a.jpg", open: ["open", show], ...more });
""" + body)

    def test_a_show_is_there_once_a_day_and_its_episodes_count_up(self):
        # It was there twice when another show ran in between, and read "S1E2 → S1E1" when played out of order.
        out = self.js("""
const days = runWith(code, { dayKey }, "histDays")([ev("a", "S1E1", at(7, 20)), ev("b", "E4", at(7, 19)), ev("a", "S1E2", at(7, 18), { kind: "finish" }), ev("a", "S1E3", at(6, 20))]);
console.log(JSON.stringify(days.map((d) => [d.at.getDate(), d.shows.map((g) => [g.show, g.eps, g.list.length, g.fin, g.at.getHours()])])));""")
        self.assertEqual(out, [[7, [["a", "E1–2", 2, True, 20], ["b", "E4", 1, False, 19]]], [6, [["a", "E3", 1, False, 20]]]])

    def test_episode_labels(self):
        cases = [["E5"], ["S1E4", "S1E3", "S1E1"], ["E8", "S1E1"], ["S2E3"], ["E9", "S2E8"], ["S2E1", "S1E12"],
                 ["Movies · E1"], ["SP · E2", "SP · E1"], ["S1E10", "S1E9", "S1E9"], [""]]
        out = self.js("""const f = runWith(code, {}, "epsLabel"); console.log(JSON.stringify(%s.map((c) => f(c))));""" % json.dumps(cases))
        self.assertEqual(out, ["E5", "E1, 3–4", "E1, 8", "S2 E3", "S2 E8–9", "S1 E12, S2 E1", "Movie", "SP E1–2", "E9–10", ""])

    def test_the_strip_escapes_titles_and_offers_what_is_left(self):
        out = self.js("""
const defs = { dayKey, S: { data: { spine: { entries: [{ local_show_id: "m", episodes: 1, format: "SPECIAL" }] } }, histMax: 2, histRange: "all" },
  esc: (x) => String(x).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;"), dayLabel: () => "Monday", fmtTime: String, ico: (n) => `[${n}]`, here: () => "the PC", ...base };
const f = (l) => runWith(code, { ...defs, l }, "HistStrip(l)");
const html = f([ev('<b>"x', "S1E1", at(7, 20), { stopped: 60, dur: 120 }), ev("m", "E1", at(7, 19)), ev("c", "E1", at(6, 19))]);
console.log(JSON.stringify([html, f([])]));""")
        full, empty = out
        self.assertNotIn('<b>"x', full)
        self.assertIn('style="width:50.0%"', full)  # where it stopped, only from what the player noted
        self.assertIn('<span class="w">Special</span>', full)
        self.assertIn("<span>1 more</span>", full)
        self.assertEqual(full.count('<section class="jhd'), 1)
        self.assertIn("Nothing watched yet", empty)
        self.assertNotIn('data-a="strip"', empty)

    def test_escape_steps_out_of_an_open_playlist_first(self):
        esc = APP[APP.index('A.yirback(); else if (S.view === "history"'):]
        self.assertLess(esc.index("plCurrent()) A.plback()"), esc.index('nav("home")'))

    def test_a_picked_day_says_what_came_from_where(self):
        # Decision 65: History is what was played here; a picked day adds the account's own part, named as such.
        out = self.js("""
const defs = { ...base, dayKey, S: { data: { spine: { entries: [] } }, histMax: 9, histRange: "1mo" }, esc: String, dayLabel: () => "Monday", fmtTime: String, ico: () => "", here: () => "the PC", jDevEvents: () => [{ at: at(6, 19) }] };
const run = (expr, more = {}) => runWith(code, { ...defs, ...more }, expr);
const pick = run("jSpan(daySpan(d))", { d: at(7, 12) }), al = (fkey, from, to, kind = "watch") => ({ fkey, title: fkey, from, to, eps: to - from + 1, kind, at: at(7, 20), open: ["recopen", fkey] });
const all = [al("a", 1, 2), al("b", 5, 6), al("b", 3, 4), { ...al("c", 1, 1), at: at(8, 1) }, al("p", 1, 1, "plan")];
const more = run("jElsewhere(all, own, pick)", { all, pick, own: [{ fkey: "a" }] });
console.log(JSON.stringify([pick.day, more, run("jElsewhere(all, [], pick)", { all, pick, isMal: () => true }), run("HistStrip([], pick, more)", { pick, more }), run("HistStrip([], pick)", { pick })]));""")
        day, more, mal, strip, none = out
        self.assertTrue(day)
        self.assertIn("E3–6", more)
        self.assertIn("from AniList", more)
        self.assertEqual(more.count("<button"), 1)  # not the show played here too, not another day's, not a planned one
        self.assertEqual(mal, "")
        self.assertIn("<span>from AniList</span>", strip)
        self.assertIn('data-a="jpick"', strip)  # the way back
        self.assertIn("Not played on the PC", none)
        self.assertIn("Show that day", none)

    def test_a_picked_day_adds_the_episodes_seen_elsewhere_of_a_show_played_here(self):
        # E1 here and E2-5 on the TV: the whole show was left out, so E2-5 were nowhere.
        out = self.js("""
const pick = { day: true, f: +at(7, 0), t: +at(8, 0), v: "x" }, al = (mid, from, to, more = {}) => ({ fkey: "f", mid, title: "m" + mid, from, to, eps: to - from + 1, kind: "watch", at: at(7, 20), open: ["recopen", mid], total: 12, ...more });
const done = { eps: 0, from: null, to: null, kind: "finish" }, own = (num, emid = 1) => ({ fkey: "f", num, emid });
const f = (all, mine) => { const h = runWith(code, { ...base, esc: String, ico: () => "", all, mine, pick }, "jElsewhere(all, mine, pick)"); return [...h.matchAll(/<b>(m\\d)<\\/b><small>(.*?)<\\/small>/g)].map((m) => m[1] + " " + m[2].replace(/<[^>]*>/g, "")); };
console.log(JSON.stringify([
  f([al(1, 1, 5)], [own(1)]), f([al(1, 1, 3)], [own(1), own(2), own(3)]), f([al(1, 2, 5)], [own(1, null)]),
  f([al(2, 1, 2)], [own(12)]), f([al(1, 12, 12), al(1, 0, 0, done)], [own(12)]), f([al(1, 0, 0, done)], [own(3)]), f([al(1, 11, 11), al(2, 1, 1)], [])]));""")
        self.assertEqual(out, [["m1 E2–5"], [], [], ["m2 E1–2"], [], ["m1 Finished"], ["m1 E11", "m2 E1"]])  # third: the files name no entry, nothing is guessed

    def test_the_range_starts_where_its_chart_does(self):
        # "last 12 months" counted the days before the first bar too, so its number was more than its bars.
        out = node_js(STUBS + """
const now = new Date(2026, 11, 22, 15).getTime();
class FDate extends Date { constructor(...a) { a.length ? super(...a) : super(now); } }
const day = (d) => `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`, code = %s;
console.log(JSON.stringify(["1mo", "1y"].map((histRange) => {
  const d = { Date: FDate, S: { histRange }, weekStart: () => 0, dayKey: day, DAYS: [] };
  return [day(new Date(runWith(code, d, "jCutoff()"))), day(new Date(+runWith(code, d, "jRangeBars([], [])")[0][4].split("-")[0]))];
})));""" % json.dumps(next(l for l in APP.split("\n") if l.startswith("const jCutoff")) + "\n" + fn_src("jRangeBars") + "\n" + fn_src("jMonths")))
        self.assertEqual(out, [["2026-10-23"] * 2, ["2026-0-1"] * 2])

    def test_it_keeps_its_place(self):
        self.assertIn("histMount(); strips(); artDim();", APP)
        self.assertIn("if (Math.abs(st.scrollLeft - (S.jhX || 0)) > 1) st.scrollLeft = S.jhX || 0;", APP)
        self.assertIn('if (from !== "library" || view !== from) navKeep();', APP)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class CodeReview313Frontend(unittest.TestCase):
    """TODO 313's web findings (W1-W4, X3, D1) stay fixed."""

    def test_plain_show_page_draws(self):
        # W1-3: Det() named an `e` it doesn't have, so unmatched / kept-local folders never opened.
        code = fn_src("Det") + fn_src("factLine")
        out = node_js(STUBS + """
const show = { id: "a", title: "Blue Box", path: "/x", seasons: [{ label: "S1", episodes: [] }], kept_local: true };
const defs = { S: { showId: "a", seasonIdx: 0, settings: {}, data: { rewatches: {} } }, showById: () => show, pickTarget: () => null,
  isPlayingShow: () => false, epTotal: () => 12, here: () => "this PC", esc: (x) => String(x), ZW: "" };
console.log(JSON.stringify(runWith(%s, defs, "Det()", ["e"])));""" % json.dumps(code))
        self.assertIn("on this PC only", out)
        self.assertIn("Blue Box", out)

    def test_browse_overview_refresh_failure_waits(self):
        # W1-1: a failed refresh with an old overview on screen asked again on every paint, forever.
        code = fn_src("brLoadOver") + fn_src("brFail")
        out = node_js(code + """
let calls = 0;
const S = { view: "browse" };
const api = () => { calls++; return Promise.resolve(calls === 1 ? { error: "busy" } : { error: "busy", retry_in: 30 }); };
const brPaint = () => brLoadOver(); // render(true) → Browse() → brLoadOver()
(async () => {
  S.brOver = { data: { rows: {} }, at: Date.now() - 11 * 60e3 }; brLoadOver();
  await new Promise((r) => setTimeout(r, 50));
  const plain = calls; S.brOver.failed -= 11 * 60e3; brLoadOver(); // 10 min later it asks again
  await new Promise((r) => setTimeout(r, 50));
  console.log(JSON.stringify({ plain, later: calls, kept: !!S.brOver.data, due: S.brOver.due > Date.now() })); process.exit(0);
})();""")
        self.assertEqual(out, {"plain": 1, "later": 2, "kept": True, "due": True})

    def test_browse_more_as_you_scroll_paints_once(self):
        # W1-2: every paint made a new observer whose first call painted again (and re-asked a failed page).
        code = fn_src("brLoad") + fn_src("brWatch") + fn_src("brFail")
        out = node_js(code + """
let paints = 0, calls = 0, answer;
const S = { view: "browse", brc: {} };
const brSpec = () => ({ list: "all" }), brKey = (x) => JSON.stringify(x), brQS = () => "/api/catalog";
const window = { IntersectionObserver: 1 }, $ = () => ({});
class IntersectionObserver { constructor(f) { this.f = f; } observe() { setTimeout(() => this.f([{ isIntersecting: true }]), 1); } disconnect() { this.f = () => {}; } }
const api = () => { calls++; return answer(); };
let brIO = null;
const brGrow = () => false; // nothing to add to: the page is drawn (test_light_load has the other way)
const brPaint = () => { paints++; brWatch(); };
(async () => {
  answer = () => new Promise(() => {}); // a slow page: one paint to say "Loading…", not one per frame
  brWatch(); await new Promise((r) => setTimeout(r, 60));
  const slow = { paints, calls };
  S.brc = {}; paints = 0; calls = 0;
  S.brc[brKey(brSpec())] = { items: [{ id: 1 }], page: 2, has_next: true, busy: false, err: null };
  answer = () => Promise.resolve({ error: "busy", retry_in: 30 }); // page 3 fails: wait for the countdown
  brWatch(); await new Promise((r) => setTimeout(r, 60));
  console.log(JSON.stringify({ slow, failed: { calls } })); process.exit(0);
})();""")
        self.assertEqual(out, {"slow": {"paints": 1, "calls": 1}, "failed": {"calls": 1}})

    def test_mal_journal_shows_this_pc(self):
        # W2-1: with MAL the Journal waited for an AniList feed the hub answers "none" for (Decision 75).
        code = fn_src("loadJournal") + fn_src("jEvents")
        out = node_js(code + """
let asked = 0, jrBusy = false, jrTries = 0;
const S = { data: { spine: { mode: "anilist" } }, view: "history" };
let mal = true;
const aniMode = () => true, isMal = () => mal, jDevEvents = () => ["pc"], render = () => {}, pagerStale = () => {}, loadYearReview = () => {};
const api = () => { asked++; return Promise.resolve({ state: "none", items: [], media: {} }); };
(async () => {
  const malEv = jEvents(); await null;
  mal = false; S.jr = { state: "none", items: [], media: {}, at: Date.now() };
  const noFeed = jEvents();
  console.log(JSON.stringify({ malEv, malAsked: asked, noFeed }));
})();""")
        self.assertEqual(out, {"malEv": ["pc"], "malAsked": 0, "noFeed": ["pc"]})

    def test_calendar_asks_again_after_a_loading_schedule(self):
        # W2-2: a "loading" answer stored at: 0, which every caller's gate read as "fresh" for good.
        code = re.search(r"const schedDue = .*", APP).group(0) + "\n" + fn_src("loadSched")
        out = node_js(code + """
let asked = 0;
const S = { view: "home" }, isPhone = () => true, isTabletP = () => false, pagerStale = () => {}, setTimeout = () => {};
const api = () => { asked++; return Promise.resolve({ state: asked > 1 ? "ready" : "loading", items: [] }); };
(async () => {
  loadSched(); await null; await null;
  const soon = schedDue();
  S.sched.tried -= 3000; const later = schedDue();
  if (later) loadSched(); await null; await null;
  console.log(JSON.stringify({ soon, later, asked, state: S.sched.state, fresh: schedDue() }));
})();""")
        self.assertEqual(out, {"soon": False, "later": True, "asked": 2, "state": "ready", "fresh": False})
        for page in ("CalDesk", "CalPhone"):
            self.assertIn("if (schedDue(now)) loadSched();", fn_src(page))

    def test_a_reload_asked_for_meanwhile_still_runs(self):
        # W3-1: a reload asked for while another ran was dropped, so the page kept the older library.
        code = APP[APP.index("let reloadAgain"):APP.index("\nfunction retryLoad(")]
        out = node_js("""
let reloading = false, server = 1, fetches = 0;
const S = { view: "home" }, offlineNote = () => {}, autoSuggest = () => {}, unmatchedShows = () => [], softRender = () => {};
const retryLoad = () => {};
const libFetch = async () => { fetches++; const v = server; await new Promise((r) => setTimeout(r, 10)); return { shows: [], v }; };
""" + code + """
(async () => {
  const first = reload();
  await new Promise((r) => setTimeout(r, 2));
  server = 2; // a download finished: its poll marks it seen and asks for a reload
  await reload(); await first;
  console.log(JSON.stringify({ fetches, v: S.data.v, idle: !reloading }));
})();""")
        self.assertEqual(out, {"fetches": 2, "v": 2, "idle": True})

    def test_phone_player_recovers_a_dropped_stream(self):
        # W3-2: any fatal hls.js error ended the episode; hls.js's own recovery runs first now (TODO 303), bounded.
        out = node_js("""
let toasts = 0;
const PP = { tok: 1, id: "e", closing: false }, r = { hls: true, src: "/x.m3u8" }, v = {};
PP.r = r;
const ppVideo = () => v, ppLoadHls = async () => {}, toast = () => { toasts++; }, $ = () => null;
class Hls {
  constructor(cfg) { this.cfg = cfg; this.h = {}; this.loads = 0; this.fixes = 0; this.dead = false; }
  static isSupported() { return true; }
  on(e, f) { this.h[e] = f; } emit(e, d) { this.h[e]?.(e, d); }
  loadSource() {} attachMedia() {} startLoad() { this.loads++; } recoverMediaError() { this.fixes++; } destroy() { this.dead = true; }
}
Hls.Events = { ERROR: "error", MANIFEST_PARSED: "parsed" }; Hls.ErrorTypes = { NETWORK_ERROR: "net", MEDIA_ERROR: "media" };
const window = { Hls };
""" + fn_src("ppSource") + """
(async () => {
  await ppSource(v, r, false); const h = PP.hls;
  const er = h.cfg.fragLoadPolicy.default.errorRetry;
  const retry429 = er.shouldRetry(er, 0, false, { code: 429 }, false);
  const retry404 = er.shouldRetry(er, 0, false, { code: 404 }, false);
  const retryCap = er.shouldRetry(er, er.maxNumRetry, false, { code: 429 }, false);
  h.emit("parsed"); h.emit("error", { fatal: true, type: "net" }); h.emit("error", { fatal: true, type: "media" });
  const mid = { loads: h.loads, fixes: h.fixes, toasts, alive: PP.hls === h };
  h.emit("error", { fatal: true, type: "net" }); h.emit("error", { fatal: true, type: "net" }); // the 4th within a minute gives up
  console.log(JSON.stringify({ retry429, retry404, retryCap, mid, end: { loads: h.loads, toasts, dead: h.dead, gone: PP.hls === null } }));
})();""")
        self.assertEqual(out, {"retry429": True, "retry404": False, "retryCap": False,
                               "mid": {"loads": 1, "fixes": 1, "toasts": 0, "alive": True},
                               "end": {"loads": 2, "toasts": 1, "dead": True, "gone": True}})

    def test_phone_next_episode_pill_finishes_this_one(self):
        # W3-3: "Next episode" in the ending left the episode stopped at 87 %, unlike mpv's ending button.
        a = APP.index("  ppnextep: async")
        act = APP[a:APP.index("\n", APP.index("ppGo(n.id", a)) + 1].strip()
        act = act + ("" if act.rstrip().endswith("},") else "\n},")
        out = node_js(fn_src("ppReport") + """
const sent = [], went = [], ends = [];
const PP = { id: "e5", ended: false, version: 0 }, v = { currentTime: 1265, duration: 1440, pause() {} };
const ppVideo = () => v, ppEpsLoad = async () => {}, ppNextEp = () => ({ id: "e6" }), ppNote = () => {};
const ppGo = (id) => { went.push(id); }, ppEnd = () => { ends.push(1); }, toast = () => {}, ppClose = () => {}, sleep = () => Promise.resolve();
const fetch = async (u, o) => { sent.push(JSON.parse(o.body)); return { ok: true, json: async () => ({ next: { id: "e6" } }) }; };
const A = {""" + act + """};
(async () => { await A.ppnextep(); console.log(JSON.stringify({ sent, went, ends: ends.length })); })();""")
        self.assertEqual(out["went"], ["e6"])
        self.assertEqual(out["ends"], 0)  # it moves on: no Up-next card on top
        self.assertEqual(len(out["sent"]), 1)
        self.assertTrue(out["sent"][0]["ended"])
        self.assertEqual(out["sent"][0]["position"], 1440)

    def test_phone_menu_opens_over_the_deck(self):
        # W4-css-1: the phone sheet (#cm, 48) sat under the swipe deck (50): long-press Play showed nothing.
        deck = int(re.search(r"\n\.deck\{position:fixed;inset:0;z-index:(\d+)", CSS).group(1))
        over = re.search(r"body\.deck-open #cm\{z-index:(\d+)\}", CSS)
        self.assertTrue(over, "no z-index for the sheet over the deck")
        self.assertTrue(deck < int(over.group(1)) < 55)  # under #pp.on (55), #keys (58), #toast (60)
        self.assertLess(CSS.index("#cm{z-index:48;"), over.start())  # same phone block, after the sheet's own rule

    def test_update_is_one_row_on_the_pc(self):
        """A found build stands in the Version row: Check now is only its icon there. Phones keep two rows."""
        code = fn_src("updateRows") + "\n" + re.search(r"const actBtn = .*", APP).group(0) + "\n" + re.search(r"const upName = .*", APP).group(0)
        out = node_js(STUBS + """
let phone = false;
const defs = { S: {}, pick: () => "", onoff: () => "", srow: (t, d, c, k, p) => `<row>${t}|${d}|${c}|${p || ""}</row>`, moreRow: (k, ...r) => r.join(""), pkdo: (x) => x, esc: (x) => String(x ?? ""), ico: (k) => `<${k}>`,
  aniState: () => ({}), wifiPhone: () => false, swarn: (x) => `!${x}!`, rowProg: (on) => (on ? "line" : ""), isPhone: () => phone };
const run = (up) => runWith(%s, defs, "updateRows({ update: " + JSON.stringify({ version: "0.6", kind: "git", head: "abc", git_build: 650, ...up }) + " })").split("</row>").slice(0, -3);
const found = { label: "Build 657", url: "x" }, one = { found, installable: true };
const pc = [{}, one, { ...one, job: { state: "working" } }, { ...one, job: { state: "failed", error: "No." } }, { ...one, job: { state: "done" } }, { found }].map(run);
phone = true;
console.log(JSON.stringify({ pc, phone: run(one).length }));""".replace("%s", json.dumps(code)))
        self.assertEqual([len(r) for r in out["pc"]], [1] * 6)
        idle, new, busy, failed, done, manual = (r[0] for r in out["pc"])
        self.assertIn("<refresh><span>Check now</span>", idle)
        self.assertIn("Build 657 is out", new)
        self.assertIn("AnimeHub v0.6 · build 650 (abc)", new)
        self.assertIn('aria-label="Check again"', new)
        self.assertNotIn("Check now", new)
        self.assertIn("<span>Install</span>", new)
        self.assertIn("Getting it with git…", busy)
        self.assertIn("|line", busy)
        self.assertNotIn("upcheck", busy + done)  # nothing to look for while it installs
        self.assertIn("!Build 657 failed!", failed)
        self.assertIn("|No.|", failed)
        self.assertIn("Try again", failed)
        self.assertIn("Restart now", done)
        self.assertIn("git pull", manual)
        self.assertNotIn("upinstall", manual)
        self.assertEqual(out["phone"], 2)
        self.assertIn('btnState(b, "done");', fn_src("upCheck"))  # a found build turns the ring into a tick too

    def test_settings_rows_are_one_line_on_a_wide_pc(self):
        """Decision 143: a row's line stands beside it, but only with room and a mouse; what goes on right now stays put."""
        code = re.search(r"const setSide = .*", APP).group(0)
        out = node_js(STUBS + """
const run = (phone, coarse, w, z) => { globalThis.innerWidth = w;
  return runWith(%s, { isPhone: () => phone, mq: () => coarse, zoomGet: () => z }, "setSide()"); };
console.log(JSON.stringify([run(false, false, 2048, 100), run(false, false, 1100, 100), run(false, false, 1536, 150), run(false, true, 2048, 100), run(true, false, 2048, 100)]));
""".replace("%s", json.dumps(code)))
        self.assertEqual(out, ["side", "nlow", "nlow", "", ""])  # room, too narrow, zoomed in, touch, phone
        hide = re.search(r"  \.tuck \.setmain \.srow:not\(\.wide,\.keep\).*", CSS).group(0)
        for stays in (".lnk", "code", ".swarn", ".sprog"):
            self.assertIn(stays, hide)
        self.assertNotIn("display:none", hide)  # a screen reader still reads it
        for fn, why in (("lengthRow", '["working", "missing"]'), ("upscaleRow", '["working", "missing", "broken"]'),
                        ("accountGroup", "a.expired"), ("discordRow", "d.on ?"), ("autoDlGroup", '"keep"')):
            self.assertIn(why, fn_src(fn))
            self.assertIn('"keep"', fn_src(fn))

    def test_more_holds_what_hardly_anyone_changes(self):
        """Decision 148: rare rows sit behind one "More" per group on a PC; a warning, a lone row and a phone stay plain."""
        code = "\n".join(re.search(r"const %s = .*" % n, APP).group(0) for n in ("rowBusy", "rowName", "rowsChanged")) + "\n" + fn_src("moreRow")
        out = node_js(STUBS + """
let phone = false;
const row = (n, cls = "pk", t = "") => `<div class="srow"><div><b>${n}${t}</b></div><div class="ctl"><span class="${cls}"></span></div></div>`;
const defs = { isPhone: () => phone, foldStat: (x) => x, foldRow: (k, t, o) => `FOLD ${k}|${t}|${o.summary}|${o.ctl}|${o.body}` };
const run = (...r) => { defs.r = r; return runWith(%s, defs, 'moreRow("x", ...r)'); };
const a = row("Glow"), b = row("Film grain", "pk mine"), warn = row("Tools", "pk", '<span class="swarn">Too old</span>');
const r = [run(a, "", b), run(a), run(a, warn, b).startsWith(warn), run(a, warn) === a + warn]; phone = true; r.push(run(a, b) === a + b);
console.log(JSON.stringify(r));""".replace("%s", json.dumps(code)))
        self.assertTrue(out[0].startswith("FOLD more_x|More|Glow · Film grain|2 settings · <em>1 changed</em>|"), out[0])
        self.assertNotIn("FOLD", out[1])
        self.assertEqual(out[2:], [True, True, True])

    def test_pc_sections_are_merged_and_every_link_still_lands(self):
        code = re.search(r"const SET_TABS = .*", APP).group(0) + "\n" + APP[APP.index("const SET_INTO = "):APP.index("const COMMANDS = [")]
        out = node_js(STUBS + """
const r = [true, false].map((phone) => runWith(%s, { isPhone: () => phone }, "({ tabs: setTabs().map((t) => t[1]), to: SET_TABS.map(([k]) => setTabs().some(([x]) => x === setTabOf(k))), nm: setNm('AniSkip') })"));
console.log(JSON.stringify(r));""".replace("%s", json.dumps(code)))
        self.assertEqual(len(out[0]["tabs"]), 12)
        self.assertEqual(out[1]["tabs"], ["Player", "Subtitles", "Online & VPN", "Appearance", "Library", "Notifications", "Account", "Phone", "System"])
        self.assertTrue(all(out[0]["to"] + out[1]["to"]))
        self.assertEqual([x["nm"] for x in out], ["AniSkip", "Ask before AniSkip"])

    def test_settings_title_links_to_its_groups(self):
        code = re.search(r"const jumpHeads = .*", APP).group(0) + "\n" + fn_src("setJumps")
        out = node_js(STUBS + """
let phone = false;
const run = (html) => runWith(%s, { isPhone: () => phone, jumpAt: 2 }, "setJumps(" + JSON.stringify(html) + ")");
const three = '<h3 class="same">Player profile</h3><h3>Controls<small>x</small></h3><h3>Tools &amp; <i>files</i></h3>';
const r = [run(three), run("<h3>Only one</h3>")]; phone = true; r.push(run(three));
console.log(JSON.stringify(r));""".replace("%s", json.dumps(code)))
        self.assertNotIn("Player profile", out[0])  # the page's title says it already
        self.assertIn('data-v="1">Controls</button>', out[0])  # its place among all the headings
        self.assertIn('data-v="2" class="on">Tools &amp; files</button>', out[0])
        self.assertEqual(out[1:], ["", ""])  # nowhere to jump; phones have their own page

    def test_wifi_phone_settings_leave_out_what_the_hub_refuses(self):
        # X3-3: a paired Wi-Fi phone drew the PC's mpv/update/background/VPN-guard controls; each tap answered
        # "This can only be changed on the PC" (TODO 305). They're left out there, as in the Android app.
        from animehub.server import REMOTE_BLOCKED_SETTINGS
        code = "".join(fn_src(n) for n in ("setSections", "playerGroup", "subsGroup", "skipGroup", "privacyGroup",
                                           "updateRows", "whatsNewRow", "toolsFold", "easyReadRows", "lengthRow", "upscaleRow", "discordRow", "gfxGroup"))
        code += "\n" + re.search(r"const hwdecRow = .*", APP).group(0) + "\n"
        code += re.search(r"const bgRows = [\s\S]*?\n(?=function )", APP).group(0)
        code += re.search(r"const wifiPhone = .*", APP).group(0) if "const wifiPhone" in APP else ""
        code += "\n" + re.search(r"const actBtn = [\s\S]*?const pcTxt = .*", APP).group(0)
        out = node_js(STUBS + """
let phone = true;
const keys = (h) => [...new Set(String(h).match(/\\[[a-z_0-9]+\\]/g) || [])].map((x) => x.slice(1, -1));
const defs = { S: { settings: {}, ani: {}, data: {} },
  onoff: (k) => `[${k}]`, pick: (l, a, k) => (k ? `[${k}]` : ""), srow: (t, d, c) => `${c}`, foldRow: (id, t, o) => `${o.ctl}${o.body}`,
  pkdo: (x) => x, esc: (x) => String(x ?? ""), ico: () => "", aniState: () => ({}), toolsShown: () => true,
  toolsBox: () => '<button data-a="toolsinstall"></button>', toolRow: () => "", foldOpen: () => false, foldStat: () => "",
  easyReadCfg: () => ({ on: false }), awayDevice: () => true, playWhere: () => "", isPhone: () => phone, pickTouch: false,
  moreRow: (k, ...r) => r.join(""), setNm: (t) => t,
  ZOOM_MIN: 100, ZOOM_MAX: 100, ZOOM_STEP: 10 };
defs.mpick = (m, k, label, opts) => defs.pick(label, "spref", "mpv_" + k);
defs.mpvSeg = (m, k) => defs.mpick(m, k);
const run = (s) => { defs.S.settings = s; const r = runWith(%s, defs, "setSections(s)", []); return { keys: keys(Object.values(r).join("")), html: Object.values(r).join("") }; };
const base = { discord: { ok: true, on: false, state: "off" }, mpv: { design: "on", looks: ["a"], keys: {} }, update: {}, stream: {}, tools: { mpv: "mpv" }, background_ok: true, library_root: "/x" };
const pc = run({ ...base }), wifi = run({ ...base, phone: true }), app = run({ ...base, phone: true, android: true });
phone = false; // a tablet's window, or the PC's: nine sections, the same rows
const bigPc = run({ ...base }), bigWifi = run({ ...base, phone: true });
console.log(JSON.stringify({ bigPc: bigPc.keys, bigWifi: bigWifi.keys, pc: pc.keys, wifi: wifi.keys, app: app.keys, wifiBtns: (wifi.html.match(/data-a="(upcheck|toolsinstall)"/g) || []), pcBtns: (pc.html.match(/data-a="(upcheck|toolsinstall)"/g) || []) }));
""".replace("runWith(%s", "runWith(" + json.dumps(code)).replace("const run = (s) => { defs.S.settings = s;", "const run = (s) => { defs.S.settings = s; defs.s = s;"))
        blocked = set(REMOTE_BLOCKED_SETTINGS)
        self.assertTrue({"mpv_design", "measure_lengths", "upscale_banners", "keep_running", "vpn_warn", "update_check", "discord_status"} <= set(out["pc"]))  # the PC draws them
        self.assertEqual(sorted(blocked & set(out["wifi"])), [])
        self.assertEqual(sorted(blocked & set(out["bigWifi"])), [])
        self.assertEqual(sorted(out["bigPc"]), sorted(out["pc"]))  # merging the sections lost no row, and shows none twice
        self.assertEqual(out["wifiBtns"], [])
        self.assertEqual(len(out["pcBtns"]), 2)
        self.assertIn("recap_ask", out["wifi"])  # what the phone may change stays
        self.assertIn("mpv_sub_easy_read", out["wifi"])

    def test_error_answers_are_not_reported_as_success(self):
        # W3-6 / X3-1: "Sync now" said "All changes synced" and Reset said "Progress reset" on the hub's error
        # answer; a Wi-Fi phone's refused outbox list said "Nothing waiting." (TODO 305 blocks /api/outbox there).
        sync = APP[APP.index("  sync: () => {"):APP.index("\n  },\n", APP.index("  sync: () => {")) + 5]
        reset = APP[APP.index("  reset: (v) => {"):APP.index("\n  bulk: ")]
        ob = re.search(r"const obLoad = .*", APP).group(0) + "\n" + fn_src("obPop")
        out = node_js(ob + """
const toasts = [], patched = [], refused = { error: "a phone can't change this — use the PC" };
const S = { outbox: 3, menu: "ob", view: "show" }, acct = () => "AniList", esc = (x) => String(x), ico = () => "";
const toast = (m, k) => toasts.push([m, k || ""]), paintNav = () => {}, frFind = () => null, watchPatch = (ids) => patched.push(...ids);
const obChange = () => "", obState = () => "", isPhone = () => true, fxOn = () => false, waitMs = () => {};
let answer = refused;
const api = () => Promise.resolve(answer);
const A = {""" + sync + reset + """};
(async () => {
  A.sync(); await new Promise((r) => setTimeout(r, 5));
  await obLoad(); const pop = obPop();
  answer = { error: "database is locked" }; A.reset("e1"); await new Promise((r) => setTimeout(r, 5));
  console.log(JSON.stringify({ toasts, outbox: S.outbox, nothing: pop.includes("Nothing waiting"), says: pop.includes("use the PC"), patched }));
})();""")
        self.assertEqual(out["toasts"][1:], [["a phone can't change this — use the PC", "err"], ["database is locked", "err"]])
        self.assertEqual(out["outbox"], 3)
        self.assertFalse(out["nothing"])
        self.assertTrue(out["says"])
        self.assertEqual(out["patched"], [])

    def test_altgr_keys_are_saved_as_the_character(self):
        # W2-5: Windows reports AltGr as Ctrl+Alt, so AltGr+Q was saved as "Ctrl+Alt+@", which mpv never sends.
        out = node_js('const HK_NAMED = { ArrowLeft: "LEFT" };\n' + fn_src("hkName") + """
const k = (key, mods = {}, altGr = false) => hkName({ key, ctrlKey: false, altKey: false, metaKey: false, shiftKey: false, ...mods, getModifierState: (m) => m === "AltGraph" && altGr });
console.log(JSON.stringify([k("@", { ctrlKey: true, altKey: true }, true), k("a", { ctrlKey: true, altKey: true }), k("ArrowLeft", { ctrlKey: true }, true)]));""")
        self.assertEqual(out, ["@", "Ctrl+Alt+a", "Ctrl+LEFT"])

    def test_journal_day_bars_follow_the_calendar_on_dst_days(self):
        # W2-3: a day's bar was midnight + 24 h, so the 25-hour autumn day lost its last hour (Berlin, 25 Oct 2026).
        code = fn_src("jRangeBars")
        js = STUBS + """
const FIXED = new Date(2026, 9, 27, 12).getTime();
class FDate extends Date { constructor(...a) { a.length ? super(...a) : super(FIXED); } static now() { return FIXED; } }
const ev = [new Date(2026, 9, 25, 23, 30), new Date(2026, 9, 26, 0, 30), new Date(2026, 9, 24, 12)].map((at) => ({ at, kind: "watch", eps: 1, fkey: "a", key: "a", genres: [], title: "A" }));
const defs = { Date: FDate, S: { histRange: "1mo" }, dayKey: (d) => `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`, DAYS: [], ev };
const bars = runWith(%s, defs, "jRangeBars(ev, ev)");
const by = Object.fromEntries(bars.map(([l, n]) => [l, n]));
console.log(JSON.stringify({ d24: by["24"], d25: by["25"], d26: by["26"], total: bars.reduce((a, b) => a + b[1], 0) }));""" % json.dumps(code)
        out = subprocess.run(["node", "-"], input=js, capture_output=True, text=True, encoding="utf-8", timeout=20,
                             env={**__import__("os").environ, "TZ": "Europe/Berlin"})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), {"d24": 1, "d25": 1, "d26": 1, "total": 3})

    def test_ani_cli_versions_are_escaped_in_the_update_header(self):
        # W2-4: `ani-cli -V` / GitHub's tag reached dlHead's raw HTML.
        out = node_js(STUBS + """
const evil = "4.10<img src=x onerror=alert(1)>";
const defs = { S: { modal: {} }, esc: (x) => String(x).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"),
  aniState: () => ({ st: { version: evil }, job: {}, upd: { version: evil }, broken: false, old: false }),
  dlHead: (t, sum) => "<HEAD>" + sum + "</HEAD>", srow: () => "", pkdo: () => "", dotTxt: () => "" };
const h = String(runWith(%s, defs, "AniUpDlg()"));
console.log(JSON.stringify(h.slice(h.indexOf("<HEAD>"), h.indexOf("</HEAD>"))));""" % json.dumps(fn_src("AniUpDlg")))
        self.assertNotIn("<img", out)
        self.assertIn("&lt;img", out)

    def test_extra_folders_fold_stays_open_while_its_browser_is_up(self):
        # W2-6: the fold read S.dirPick, which nothing sets; the picker's state is S.dir.ctx.
        out = node_js(STUBS + """
let opened = null;
const defs = { S: { dir: { ctx: "extra" }, settings: {} }, foldOpen: () => false, foldRow: (id, t, o) => { opened = o.open; return ""; },
  esc: (x) => String(x ?? "") };
runWith(%s, defs, "extraGroup({ library_extra: [], library_root: '/x' })");
console.log(JSON.stringify(opened));""" % json.dumps(fn_src("extraGroup")))
        self.assertIs(out, True)

    def test_journal_count_up_in_a_german_locale(self):
        # W2-7: jCount re-read "4.567" (German grouping) as 4.567 and counted "0,000 → 2,284 → 4.567".
        out = node_js(STUBS + """
const orig = Number.prototype.toLocaleString;
Number.prototype.toLocaleString = function (l, o) { return orig.call(this, "de-DE", o); };
const frames = [], q = [];
const el = (text, ds) => { const t = { nodeType: 3, data: text, isConnected: true }; return { firstChild: t, dataset: ds, style: {}, offsetWidth: 40, t }; };
const eps = el((4567).toLocaleString(), { n: "4567", dec: "0", loc: "1" }), mean = el("7.5", { n: "7.5", dec: "1" });
const defs = { reduceMotion: () => false, mq: () => false, document: { documentElement: { dataset: {} } }, $$: () => [eps, mean],
  performance: { now: () => 0 }, requestAnimationFrame: (f) => q.push(f) };
runWith(%s, defs, "jCount()");
for (let now = 0; q.length && now < 2000; now += 50) { const f = q.shift(); f(now); frames.push([eps.t.data, mean.t.data]); }
console.log(JSON.stringify({ e: [...new Set(frames.map((x) => x[0]))], m: [...new Set(frames.map((x) => x[1]))] }));""" % json.dumps(fn_src("jCount")))
        self.assertEqual(out["e"][-1], "4.567")
        for x in out["e"]:
            self.assertRegex(x, r"^\d{1,3}(\.\d{3})*$")  # whole numbers, German grouping, every frame
        self.assertEqual(out["m"][-1], "7.5")
        for x in out["m"]:
            self.assertRegex(x, r"^\d\.\d$")

    def test_keys_sheet_asks_for_settings_once_while_the_hub_is_away(self):
        # W2-8: loadSettings failing → paintNav → paintKeys → loadSettings again, back-to-back.
        out = node_js(STUBS + """
let asks = 0, paints = 0;
const defs = { S: { menu: "keys", settings: null }, $: () => stub, keysT: 0, keysFrom: null };
defs.loadSettings = () => { asks++; if (asks < 50) Promise.resolve().then(() => { defs.S.settings = null; defs.paintNav(); }); };
defs.paintNav = () => { paints++; defs.paintKeys(); };
runWith(%s + "; ctx.paintKeys = paintKeys;", Object.assign(defs, { ctx: defs }), "paintKeys()");
setTimeout(() => {
  const open = asks; defs.S.menu = null; defs.paintKeys(); defs.S.menu = "keys"; defs.paintKeys(); // closed and opened again: asks again
  console.log(JSON.stringify({ open, reopened: asks }));
}, 30);""" % json.dumps(fn_src("paintKeys")))
        self.assertEqual(out, {"open": 1, "reopened": 2})

    def test_phone_episode_switch_reports_the_stop_first(self):
        # W3-4: the old episode's stop and the next /api/phone/play left together; if play won, the stop was dropped.
        out = node_js(STUBS + """
const order = [];
const PP = { id: "e5", ended: false };
const defs = { PP, ppReport: async () => { await new Promise((r) => setTimeout(r, 10)); order.push("stop e5"); },
  api: async (u, b) => { order.push("play " + b?.id); return new Promise(() => {}); }, findEpContext: () => null, $: () => null };
const pp = runWith(%s + "; ctx.f = phonePlay", Object.assign(defs, { ctx: defs }), "phonePlay");
pp("e6"); pp("e7"); // a second pick while the stop is on its way: only the newest plays
setTimeout(() => console.log(JSON.stringify(order)), 40);""" % json.dumps(fn_src("phonePlay")))
        self.assertEqual(out[0], "stop e5")
        self.assertNotIn("play e6", out)
        self.assertEqual(out[-1], "play e7")

    def test_phone_full_screen_leaves_for_the_aniskip_question(self):
        # W3-5: with the VPN warning off, the AniSkip question opened hidden behind the full-screen player.
        out = node_js(STUBS + """
let exits = 0;
const defs = { S: { data: { vpn: { known: true } }, settings: { vpn_warn: false, aniskip: true } }, vpnOn: () => false,
  document: { fullscreenElement: {}, exitFullscreen: () => { exits++; return Promise.resolve(); } }, play: () => {}, phonePlay: () => {} };
defs.aniskipAsk = () => defs.S.settings.aniskip === true && defs.S.settings.aniskip_vpn_warn !== false && !!defs.S.data.vpn.known && !defs.vpnOn();
runWith(%s, defs, "ppGo('stream:1')");
const asked = exits; defs.S.settings.aniskip = false; runWith(%s, defs, "ppGo('stream:1')");
console.log(JSON.stringify({ asked, quiet: exits - asked }));""" % (json.dumps(fn_src("ppGo")), json.dumps(fn_src("ppGo"))))
        self.assertEqual(out, {"asked": 1, "quiet": 0})

    def test_folder_picker_colours_are_defined(self):
        # W4-css-2: --mute-2 was never defined (path separators drew in bright ink).
        used = set(re.findall(r"var\((--[\w-]+)\)", CSS))  # no fallback
        defined = set(re.findall(r"(--[\w-]+)\s*:", CSS))
        self.assertNotIn("--mute-2", used - defined)

    def test_year_in_review_honours_motion_always(self):
        # W4-css-3: its reduced-motion block wasn't gated by :root:not([data-motion=always]) like every other one.
        heads = [re.sub(r"/\*.*?\*/", "", h, flags=re.S).strip() for h, body in re.findall(r"([^{}]*)\{([^{}]*)\}", CSS)
                 if "yir-rise" in h and "!important" in body]  # the reduced-motion overrides
        self.assertTrue(heads)
        for h in heads:
            self.assertTrue(h.startswith(":root:not([data-motion=always])"), h)

    def test_recommended_reason_shows_on_touch_tablets(self):
        # W4-css-4: the "because you liked …" line was hover-only on the wide Home.
        self.assertRegex(CSS, r"@media \(hover:none\)\{\.home2\.wide \.rec small\{opacity:1\}\}")

    def test_no_dead_css(self):
        # W4-css-5: no rule for a class nothing draws, no empty media block.
        self.assertNotIn(".tpick", CSS)
        self.assertIsNone(re.search(r"@media[^{]*\{\s*(/\*[^*]*\*/\s*)?\}", CSS))

    def test_picked_year_in_review_survives_a_refresh(self):
        # D1-delta-4: a refresh 2 min after picking 2025 asked for the default year and redrew the page as 2026.
        out = node_js(fn_src("loadYearReview") + """
const asked = [];
let yirBusy = false;
const S = { view: "year" }, render = () => {}, pagerStale = () => {};
const api = (u) => { asked.push(u); return Promise.resolve({ year: 2025 }); };
(async () => {
  loadYearReview(2025, true); await null; await null;
  S.yir.at -= 130e3; loadYearReview(); await null; await null; // a background render on the same page
  S.view = "history"; S.yir.at -= 130e3; loadYearReview(); await null; await null; // left for the Journal
  console.log(JSON.stringify(asked));
})();""")
        self.assertEqual(out, ["/api/year-in-review?year=2025", "/api/year-in-review?year=2025", "/api/year-in-review"])


class ReviewFixRegressions(unittest.TestCase):
    """TODO 313's fixes, checked again: the Journal streak still counts up
    with the other figures (W2-7 moved count-up to data-n), and switching
    episodes on the phone never waits long on a stalled stop report (W3-4)."""

    def test_streak_counts_up_like_the_other_figures(self):
        self.assertIn('`streak · <em>best ${best}</em>`, cnt(cur))', fn_src("JPage"))

    def test_a_stalled_stop_report_never_holds_the_next_episode(self):
        body = APP[APP.index("async function phonePlay("):]
        body = body[:body.index("\n}\n")]
        self.assertIn("Promise.race([ppReport(", body)
        self.assertIn("sleep(1500)", body)

    def test_lost_phone_ended_report_is_retried_and_checks_error(self):
        # S4-1: PP.ended must not lock out retries when the ended POST fails or returns an error.
        out = node_js(STUBS + """
const notes = [], ends = [];
let calls = 0;
const PP = { id: "ep1", ended: false, ending: false, endFailed: false, closing: false };
const defs = {
  PP,
  ppVideo: () => ({ currentTime: 1400, duration: 1400 }),
  sleep: () => Promise.resolve(),
  ppNote: (m, k) => notes.push([m, k]),
  ppEnd: (n) => ends.push(n),
  ppClose: () => {},
  toast: () => {},
  fetch: async () => {
    calls++;
    if (calls === 1) throw new Error("offline");
    if (calls === 2) return { ok: false, status: 401, json: async () => ({ error: "not paired" }) };
    return { ok: true, status: 200, json: async () => ({ ok: true, next: { id: "ep2" } }) };
  },
};
runWith(%s + "; ctx.ppReport = ppReport;", Object.assign(defs, { ctx: defs }), "");
(async () => {
  const ok = await defs.ppReport({ ended: true });
  console.log(JSON.stringify({ ok, calls, ended: PP.ended, endFailed: PP.endFailed, ends, notes }));
})();""" % json.dumps(fn_src("ppReport")))
        self.assertEqual(out["ok"], True)
        self.assertEqual(out["calls"], 3)
        self.assertEqual(out["ended"], True)
        self.assertEqual(out["endFailed"], False)
        self.assertEqual(out["ends"], [{"id": "ep2"}])
        self.assertEqual(out["notes"], [])
        # Also verify total failure leaves PP.ended false and marks endFailed + note.
        out2 = node_js(STUBS + """
const notes = [], ends = [];
const PP = { id: "ep1", ended: false, ending: false, endFailed: false, closing: false };
const defs = {
  PP, ppVideo: () => ({ currentTime: 1400, duration: 1400 }), sleep: () => Promise.resolve(),
  ppNote: (m, k) => notes.push([m, k]), ppEnd: (n) => ends.push(n), ppClose: () => {}, toast: () => {},
  fetch: async () => ({ ok: false, status: 500, json: async () => ({ error: "hub error" }) }),
};
runWith(%s + "; ctx.ppReport = ppReport;", Object.assign(defs, { ctx: defs }), "");
(async () => {
  const ok = await defs.ppReport({ ended: true });
  console.log(JSON.stringify({ ok, ended: PP.ended, endFailed: PP.endFailed, ends, notes }));
})();""" % json.dumps(fn_src("ppReport")))
        self.assertEqual(out2["ok"], False)
        self.assertEqual(out2["ended"], False)
        self.assertEqual(out2["endFailed"], True)
        self.assertEqual(out2["ends"], [])
        self.assertEqual(out2["notes"], [["hub error", "err"]])

    def test_video_error_ignored_while_hls_attached_and_hls_subs_disabled(self):
        # S4-4 & S4-6: hls.js owns video errors while attached, and its built-in subtitle track stays off.
        self.assertIn("if (PP.tok !== tok || PP.id !== id || PP.closing || PP.hls) return;", APP)
        src = fn_src("ppSource")
        self.assertIn("h.subtitleDisplay = false;", src)
        self.assertIn("h.subtitleTrack = -1;", src)

    def test_disconnect_checks_hub_error_before_toasting_success(self):
        # S4-2 toast bug: a 403 refusal on a Wi-Fi phone must not toast "AniList disconnected".
        seg = APP[APP.index("aniout: async"):APP.index("anitoken: async")]
        self.assertIn("if (!r || r.error) return toast(", seg)

    def test_wifi_phone_readonly_account_files_library_help_and_outbox(self):
        # X3-3 / S4-2 / S4-3 / X3-1: on a paired Wi-Fi phone, Settings hides Folders, Replay tour,
        # empty redacted file paths, and Account Connect/Manage/Compare/Lists-from (keeping Refresh),
        # while obPop hides the blocked Cancel button and keeps Sync now.
        code = "".join(fn_src(n) for n in ("setSections", "accountGroup", "filesFold", "obPop", "gfxGroup"))
        code += re.search(r"const wifiPhone = .*", APP).group(0) + "\n" + re.search(r"const actBtn = [\s\S]*?const pcTxt = .*", APP).group(0)
        out = node_js(STUBS + """
const defs = { S: { settings: { phone: true, port: 8787, window: "browser", config_path: null, data_dir: null, tools: {}, mpv: {}, update: {}, stream: {} },
    ani: { connected: true, service: "anilist", accounts: { anilist: { user: "Elias", connected: true }, mal: { user: "EliasM", connected: true } } },
    lists: {}, data: {}, obItems: [{ id: 1, title: "Show" }], obErr: "" },
  srow: (t, d, c) => `[row:${t}|${d}|${c}]`, foldRow: (id, t, o) => `[fold:${o.ctl}|${o.body}]`, foldStat: (x) => x,
  pkdo: (x) => x, esc: (x) => String(x ?? ""), onoff: (k) => k, pick: (l, a, k) => `[pick:${a}]`, ico: () => "",
  acct: () => "AniList", syncAgo: () => "now", obChange: () => "ep 1", obState: () => "waiting",
  playerGroup: () => "", subsGroup: () => "", skipGroup: () => "", streamGroup: () => "", privacyGroup: () => "",
  moreRow: (k, ...r) => r.join(""), updateRows: () => "", whatsNewRow: () => "", toolsFold: () => "", bgRows: () => "", plFanRow: () => "", fontRows: () => "", lookSeg: () => "",
  motionLine: () => "", accentGet: () => "follow", ACCENT_ICONS: {}, ACCENT_FOLLOW: "#fff", ACCENTS: [], zoomGet: () => 100,
  ZOOM_MIN: 100, ZOOM_MAX: 100, ZOOM_STEP: 10, isPhone: () => true };
defs.s = defs.S.settings; defs.ani = defs.S.ani;
const sec = runWith(%s, defs, "setSections(s)", []);
const ob = runWith(%s, defs, "obPop()", []);
console.log(JSON.stringify({ library: sec.library, anilist: sec.anilist, data: sec.data, ob }));
""" % (json.dumps(code), json.dumps(code)))
        self.assertNotIn("Folders", out["library"])
        self.assertNotIn("Replay tour", out["data"])
        self.assertNotIn("Config file", out["data"])
        self.assertNotIn("Data folder", out["data"])
        self.assertIn("1 item", out["data"])
        self.assertIn("Change accounts on the PC.", out["anilist"])
        self.assertNotIn('data-a="ani"', out["anilist"])
        self.assertNotIn('data-a="mal"', out["anilist"])
        self.assertNotIn('data-a="reccheck"', out["anilist"])
        self.assertNotIn("[pick:acctuse]", out["anilist"])
        self.assertIn('data-a="alrefresh"', out["anilist"])
        self.assertNotIn('data-a="obcancel"', out["ob"])
        self.assertIn('data-a="sync"', out["ob"])

    def test_discarded_outbox_toast_and_dub_check_loading_state(self):
        # X4-1: accountConnected and aniStatusRefresh announce discarded unsynced changes.
        code = fn_src("accountConnected") + "\n" + fn_src("aniStatusRefresh")
        out = node_js(STUBS + """
const toasts = [];
const defs = { S: {}, toast: (m) => toasts.push(m), paintWork: () => {}, paintNav: () => {}, closeModal: () => {},
  maybeReconcile: () => {}, reload: () => {}, setTimeout: () => {}, api: async () => ({ connected: true, user: "Bob", discarded: 3 }) };
runWith(%s + "; ctx.accountConnected = accountConnected; ctx.aniStatusRefresh = aniStatusRefresh;", Object.assign(defs, { ctx: defs }), "");
(async () => {
  defs.accountConnected({ connected: true, user: "Alice", discarded: 2 }, "AniList");
  await defs.aniStatusRefresh();
  console.log(JSON.stringify(toasts));
})();""" % json.dumps(code))
        self.assertTrue(any("discarded 2 unsynced changes" in t for t in out), out)
        self.assertTrue(any("Discarded 3 unsynced changes" in t for t in out), out)
        # S7-1: clicking Dub shows Checking… label on button (no pre-check toast),
        # and clears S.modeBusy + repaints right away when /api/stream/mode answers.
        self.assertIn("Checking…", APP)
        seg = APP[APP.index("  smode: (v) => {"):APP.index("  selep: (v) =>")]
        self.assertNotIn("Checking for a dubbed version", seg)
        self.assertIn("S.modeBusy = null; pagePatch();", seg)
        self.assertIn("if (r?.anicli_update)", seg)
        # On the PC the knob goes to the picked side at the click and stays there when the answer comes (no second move).
        self.assertIn("curMode = (segFx && mTarget) || e.online.mode", APP)
        self.assertLess(seg.index("now.online.mode = v"), seg.index("S.modeBusy = null; pagePatch();"))
