"""Decision 44: the phone and tablet layout — a floating bottom tab bar in
the One UI 9 style, the phone Home (up-next card, the deck, the week),
the show page's Play bar and the library's filter sheet drawn outside the
animated page, settings as a list, the tablet side list. The PC layout
must not change: everything here is behind a phone/tablet check."""
import re
import unittest

from tests import support

WEB = support.ROOT / "web"
APP = (WEB / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "style.css").read_text(encoding="utf-8")
HTML = (WEB / "index.html").read_text(encoding="utf-8")


class PhoneLayout(unittest.TestCase):
    def test_layers_exist(self):
        for el in ('<nav id="tabbar"', '<div id="deck">', '<div id="portal">'):
            self.assertIn(el, HTML)

    def test_tab_bar_is_phone_only(self):
        self.assertIn('if (!isPhone()) { if (el.firstChild) el.innerHTML = ""; return; }', APP)
        self.assertIn('<i class="ind"></i>', APP)  # the highlight glides between tabs
        self.assertIn("#tabbar,.fltb,.fltdone,.fltscrim,.sback,.fltrow,.disc{display:none}", CSS)
        phone = CSS[CSS.index("/* ───────── phone and tablet layout"):]
        self.assertIn("#tabbar{display:flex;position:fixed", phone)
        self.assertIn("backdrop-filter:blur(26px)", phone)  # glass, One UI 9

    def test_pc_paths_unchanged(self):
        """Phone pages branch off at the top; the PC builders keep running."""
        self.assertIn("function Home() {\n  if (isPhone()) return HomePhone();", APP)
        self.assertIn("if (isPhone() && !S.setOpen) return settingsList(tabs, s);", APP)
        self.assertIn("const wide = !isTabletP()", APP)  # the portrait tablet keeps its pair; the PC Home is .wide (TODO 236)
        self.assertIn("if (!wide) body += homePair(L, airing);", APP)

    def test_week_is_a_view(self):
        self.assertIn('week: Week }[S.view]()', APP)
        self.assertIn('"week"]', APP)
        self.assertIn("(library|browse|history|stats|year|settings|week)", APP)

    def test_fixed_bits_live_outside_the_animated_page(self):
        """The entrance animation leaves a transform on #app's children, so
        fixed elements inside it would scroll with the page."""
        self.assertIn('const b = $("#app .sp2 .cta .btn.pri") || $("#app .sp2 .cta .waitb"), more = $("#app .frpage .cta [data-a=frmore]");', APP)
        self.assertIn("paintPortals();\n  pagerStale();\n}\n/* Background refreshes", APP)
        self.assertIn("body.has-pbar .sp2 .cta :is(.btn.pri,.waitb){display:none}", CSS)
        self.assertIn(".fsheet .filters{display:flex", CSS)

    def test_discover_is_a_feed(self):
        # TODO 92: shuffled, no count, no next title; Library → Swipe keeps all three.
        self.assertIn('src === "recs" ? shuffled(deckItems(src)) : deckItems(src)', APP)
        self.assertIn('${feed ? "" : `<span class="dcount', APP)
        self.assertIn('(!feed || !k)', APP)
        self.assertIn('data-a="deckagain"', APP)  # the end card

    def test_show_page_stays_clean(self):
        # TODO 140: no logo over the art, one row of tabs, a ring that isn't cut off, a shade behind Play.
        self.assertIn("body.pg-fr #nav .brand{visibility:hidden}", CSS)
        self.assertIn(".frpage .tabs2{display:flex;flex-direction:row", CSS)
        self.assertIn(".sp2 .ep.resume .epa:after", CSS)
        self.assertIn(".pbar:before", CSS)

    def test_deck_art_keeps_its_size(self):
        # A zoom on the open card made pictures change size mid-swipe.
        self.assertNotIn("dzoom", CSS)

    def test_deck_swipe_keeps_the_fingers_speed(self):
        # The browser's snap ignores the flick; deckPager's spring starts at the finger's speed.
        self.assertIn("function deckPager(sc, land)", APP)
        self.assertIn("scroll-snap-type:none;touch-action:none;will-change:transform", CSS)
        self.assertIn("anim = sc.animate(frames", APP)  # the GPU plays the glide

    def test_floating_bars_do_not_blur_on_touch(self):
        # TODO 89, 91: blur over a moving page lags a phone's GPU.
        block = CSS[CSS.index("/* Blur over a moving page"):]
        for sel in ("body.sc #nav", "#tabbar .tb", ".rbar", ".pbar .btn"):
            self.assertIn(sel, block)
        self.assertIn("body.srch #app,body.srch #status{filter:brightness(.55)}", block)

    def test_back_swipe_rebuilds_after_the_slide(self):
        # TODO 89: rebuilding the page underneath froze the slide; popstate puts #app back.
        self.assertIn("if (swiped) unstyle(app, $(\"#portal\"));", APP)
        self.assertIn("#app{will-change:transform}", CSS)

    def test_swiping_the_deck_stays_cheap(self):
        self.assertIn(".deck,.deck *{-webkit-backdrop-filter:none!important", CSS)
        self.assertIn("body.deck-open:not(.peek) #canvas", CSS)

    def test_deck_loads_art_near_the_card_only(self):
        self.assertIn('data-art="${esc(x.art)}"', APP)
        self.assertNotIn('--art:${esc(cssUrl(x.art))}', APP)

    def test_deck_and_actions(self):
        for a in ("deck:", "deckclose:", "deckplay:", "deckopen:", "setopen:", "setback:", "sidetab:", "fltopen:", "fltclose:"):
            self.assertIn("  " + a if a == "deck:" else a, APP)
        self.assertIn('data-a="deck" data-v="recs"', APP)  # Home → Recommended → Discover
        self.assertIn('data-a="deck" data-v="lib"', APP)   # Library → Swipe
        self.assertIn("deckadd:", APP)
        self.assertIn("scroll-snap-type:y mandatory", CSS)

    def test_breakpoints(self):
        self.assertIn('const isPhone = () => mq("(max-width:700px)");', APP)
        self.assertRegex(APP, re.escape('const isTabletL = () => mq("(min-width:901px) and (max-width:1400px) and (pointer:coarse)'))

    def test_toast_uses_full_width_not_half_viewport(self):
        # position:fixed;left:50% capped shrink-to-fit width to 50vw on phones, turning long toasts into tall narrow columns
        toast_rule = re.search(r"#toast\{[^}]+\}", CSS).group(0)
        self.assertNotIn("left:50%", toast_rule)
        self.assertIn("left:0;right:0;", toast_rule)
        self.assertIn("width:fit-content;", toast_rule)
        self.assertIn("#toast .tm{min-width:0;", CSS)
        self.assertIn("#toast .tact{flex:none;white-space:nowrap;", CSS)
        self.assertIn('toastUndo(s?.title || "Show", () => contHide(v, false), "Removed until you play it again")', APP)
        self.assertIn('toastUndo(item.title, async () => { if (await plPost({ op: "add", id: p.id, item, at })) plFx(() => render(true), { lit: ref }); }, `Removed from ${p.name}`)', APP)


class TouchSmoothness(unittest.TestCase):
    """Touch screens skip the costly effects (measured: page changes spent
    360–470 ms restyling for the accent fade; the library 1.9 s on 271 cards)."""

    def test_touch_rules(self):
        touch = CSS[CSS.index("/* ───────── touch screens: smoothness"):]
        for rule in ("html{transition:none}", ".cv-grain{display:none}", "#app *,.tpeek *{-webkit-backdrop-filter:none!important",
                     "#app.nav-in *,.wall.fade .card,.wall.fade .prog i{animation:none!important}"):
            self.assertIn(rule, touch)
        self.assertTrue(touch.lstrip("/* ─").find("@media (pointer:coarse){") > 0)  # never the PC

    def test_library_builds_in_batches(self):
        self.assertIn('if ((fx || !w.firstChild) && cards.length > 36) {', APP)

    def test_nothing_wider_than_the_screen(self):
        self.assertIn("html,body{overflow-x:clip;overscroll-behavior-x:none}", CSS)
        self.assertIn(".jband .jchart{width:auto;min-width:0;", CSS)


class TabSlideAndSearch(unittest.TestCase):
    def test_tab_slide(self):
        self.assertIn("const TAB_AT = { home: 0, library: 1, browse: 2, history: 3, stats: 3, year: 3, week: 4 };", APP)
        self.assertIn("  tabSlide(from, view);\n}", APP)
        self.assertIn("#app.tab-l{animation:tabL .34s", CSS)
        self.assertNotIn("#app.tab-l{animation:tabL .34s cubic-bezier(.2,.8,.2,1) both", CSS)  # no fill: no transform left on #app

    def test_touch_search(self):
        self.assertIn('sr.innerHTML = S.menu === "sr" ? srHTMLTouch() : "";', APP)
        self.assertIn("  if (pc) return paintSrPc();", APP)  # the PC's window is its own (TODO 342)
        self.assertIn("#pal:not(.pc) :is(#srart,#srlit,#srgh){display:none}", CSS)
        for a in ("srshow:", "srclr:", "srlist:", "srgo:"):
            self.assertIn(a, APP)
        self.assertIn('#pal .pclose:after{content:"";display:block;width:18px', CSS)  # a round close button (round 4, Search B)

    def test_keyboard_does_not_push_the_page(self):
        self.assertIn("interactive-widget=resizes-content", HTML)
        self.assertIn('vv?.addEventListener("resize", fitPal);', APP)
        self.assertIn("body.srch{overflow:hidden}", CSS)


class BackAndSwipes(unittest.TestCase):
    """Android's back gesture closes the top layer first; layers close with a
    swipe down; the mini player opens with a swipe up; tabs switch with a
    sideways swipe (not from the screen edges — those are the system's)."""

    def test_layers_take_a_history_entry(self):
        for name in ('ovOpen("rmt"', 'ovOpen("deck"', 'ovOpen("sr"', 'ovOpen("flt"', 'ovOpen("set"'):
            self.assertIn(name, APP)
        self.assertIn("const top = OV.pop();", APP)
        self.assertIn("if (top) { top.close();", APP)
        self.assertIn("if (history.state?.ov) { OV.length = 0; history.replaceState(h, \"\", navUrl()); return; }", APP)

    def test_back_from_a_playlist_lands_on_the_list(self):
        """Elias: back inside a playlist left the Library. Opening one is its own
        step and so is the Playlists tab (always the overview); landing inside one
        from elsewhere, back goes where you came from."""
        # from one playlist to another (the side list) the step is replaced, so back still lands on the overview
        self.assertIn('history[swap || inOv ? "replaceState" : "pushState"]({ ...navSnap(), inApp: true, plStep: true }, "", navUrl()); },', APP)
        self.assertIn('const swap = !!plCurrent(), land = !swap && plStep0(+v); S.lib.pl = +v;', APP)
        self.assertIn('if (step) history.pushState({ ...navSnap(), inApp: true, plTab: true }, "", navUrl()); else navKeep();', APP)
        # on the overview, a second click on the side list's Playlists goes back to the tab before
        self.assertIn('if (v === "PLAYLISTS" && S.lib.tab === v && isRail()) return history.state?.plTab ? history.back() : A.tab(plFrom', APP)
        self.assertIn('if (S.view === "library" && plCurrent() && history.state?.plStep) pull = { kind: "back"', APP)
        self.assertIn('S.lib.tab = h.lt; if (h.pl !== undefined) S.lib.pl = h.pl;', APP)

    def test_swipes(self):
        for sel in ('sel: ".rview"', 'sel: "#deck .deck"', 'sel: "#pal .pbox"', 'sel: ".fsheet .filters"'):
            self.assertIn(sel, APP)
        self.assertIn("if (y - p.y < -28) { pull = null; buzz(); A.rmtopen(); }", APP)
        self.assertIn("x > 24 && x < innerWidth - 24) { // the outer edges are the system's back gesture", APP)
        self.assertIn('else if (["show", "fr", "settings"].includes(S.view) && history.length > 1) pull = { kind: "back"', APP)
        self.assertIn("#swhint.armed i{background:var(--accent)", CSS)


class ShowPagePhone(unittest.TestCase):
    """S2, redone as Show C (TODO 177): Play (+ ⋯) docked at the bottom; the
    page's other buttons are a row of icons under the title; ⋯ opens as a
    bottom sheet with the rare actions."""

    def test_s2(self):
        self.assertIn(".sp2.frpage .hero .cta{grid-column:1/-1;display:block!important", CSS)
        self.assertIn(".sp2.frpage .hero .cta>:is(.btn.pri,.waitb){display:none}", CSS)  # Play lives in the dock
        self.assertNotIn(".frpage .cta .grp .gb:not([data-a=frmore])", APP)  # no longer copied into ⋯
        self.assertIn("#cm{z-index:48;left:0!important;right:0;top:auto!important;bottom:0;", CSS)

    def test_menu_sheet_holds_the_page_and_ignores_finger_hover(self):
        """Elias, 2026-11-14: with the ⋯ sheet open the show page still scrolled
        under it, and rows lit up wherever a finger dragged."""
        self.assertIn('body.classList.toggle("cm-open", isPhone() && $("#cm").style.display === "block")', APP)
        self.assertIn("body.cm-open{overflow:hidden}", CSS)
        self.assertIn('e.pointerType !== "touch" && e.target.closest?.("#cm .mi")', APP)
        self.assertIn('if (ddPtr !== "touch" && kb) m.querySelector(".mi")?.classList.add("sel")', APP)  # a finger never; a mouse only after it moves
        self.assertNotIn("#cm .mi:hover:not(:disabled),", CSS)  # :hover only under (hover:hover)
        self.assertIn("@media (hover:hover){#cm .mi:hover:not(:disabled){background:var(--pick)}}", CSS)
        # a tap lights its row at once (:active came late or not at all before the sheet closed)
        self.assertIn('e.pointerType === "touch" && e.target.closest?.("#cm .mi:not(:disabled)")', APP)
        self.assertIn("#cm .mi.press{background:var(--pick);outline:0;transition:none}", CSS)

    def test_show_c_poster_header(self):
        self.assertIn("const framed = isPhone() ||", APP)
        self.assertIn(".sp2.frpage .hero .hl2{display:contents}", CSS)
        # .hp is also the old 3 px progress bar class: the poster must not be clipped by it
        self.assertIn(".sp2.frpage .hp{display:block;grid-column:1;grid-row:1/3;align-self:end;width:auto;height:auto;overflow:visible", CSS)
        self.assertIn(".sp2.frpage .eps.strip{flex-direction:row", CSS)
        self.assertIn('else if (isPhone()) t.classList.toggle("open"); }', APP)
        self.assertIn("body.pg-sfr .cv-art{opacity:0}", CSS)

    def test_select_bar_sits_on_the_dock(self):
        # Elias, 2026-11-10: the select bar was drawn behind the dock on phones
        self.assertIn('document.body.classList.toggle("sel-on", !!on)', APP)
        self.assertIn('<span class="fill"></span><i class="selbr"></i>', APP)
        self.assertIn("#selbar{left:12px;right:12px;width:auto;bottom:var(--bar-at)", CSS)
        self.assertIn("body.sel-on .pbar{visibility:hidden}", CSS)
        self.assertIn("body.rmt-on{--bar-at:calc(92px + var(--dock)", CSS)  # above the remote strip
        self.assertIn("#selbar .selbr{display:none}", CSS)  # one row on the PC


class InstallAsApp(unittest.TestCase):
    """Phones install the app as an app: manifest icons Android asks for, a
    service worker that caches nothing (only an offline notice)."""

    def test_manifest_and_worker(self):
        from animehub import server
        sizes = {i["sizes"] for i in server.MANIFEST["icons"]}
        self.assertTrue({"192x192", "512x512"} <= sizes)
        self.assertEqual(server.MANIFEST["display"], "standalone")
        for f in ("icon-192.png", "icon-512.png", "sw.js"):
            self.assertTrue((WEB / f).exists(), f)
        sw = (WEB / "sw.js").read_text(encoding="utf-8")
        self.assertIn('if (e.request.mode !== "navigate") return;', sw)
        self.assertNotIn("caches.", sw)  # nothing cached: the PC stays the source
        self.assertIn('navigator.serviceWorker.register("/sw.js")', APP)


class AppIcon(unittest.TestCase):
    """One icon per accent colour; the default wears the default accent."""

    def test_every_accent_has_its_icon(self):
        table = re.search(r"const ACCENT_ICONS = \{(.*?)\};", APP).group(1)
        pairs = re.findall(r'"(#[0-9a-f]{6})": "(\w+)"', table)
        accents = re.search(r"const ACCENTS = \[(.*?)\];", APP).group(1)
        self.assertEqual({a for a, _ in pairs}, set(re.findall(r"#[0-9a-f]{6}", accents)))
        for accent, name in pairs:
            self.assertIn(f'fill="{accent}"', (WEB / "icons" / f"{name}.svg").read_text(encoding="utf-8"))

    def test_nav_bar_wears_the_app_icon(self):
        """Inline and drawn in the live accent, so it follows the show too."""
        self.assertIn('<svg class="bm"', HTML)
        self.assertIn("fill:var(--accent)", CSS)

    def test_default_icon_is_the_orange_one(self):
        self.assertEqual((WEB / "icon.svg").read_bytes(), (WEB / "icons" / "orange.svg").read_bytes())


class PhonePolish(unittest.TestCase):
    """TODO 177 (Elias picked mockup A): one glass dock, the Library's sort
    line and row sheet, and the small phone fixes."""

    def test_search_sits_inside_the_pill(self):
        self.assertIn('<i class="tsep"></i><button class="sq" data-a="sropen" aria-label="Search">', APP)
        self.assertIn("#tabbar{display:flex;position:fixed;left:12px;right:12px", CSS)

    def test_home_labels_and_no_count(self):
        # the phone's Home like the PC's: small labels in the text font, no count by "Continue watching" (TODO 236)
        self.assertIn(".home2.phone :is(.uph .eye,.cc-art em,.ccard small,.pt small,.prow .cdn,.sh .link-btn,.plcap .m,.rec small,.rec .tg){font-family:var(--ui);letter-spacing:0}", CSS)
        self.assertIn('<h2>Continue watching</h2></div><div class="crail">', APP)

    def test_home_new_episodes_in_continue_watching(self):
        # like the PC: episodes that are out sit first in Continue watching, This week only counts down (TODO 236)
        self.assertIn("const tiles = [...out.map(newStill), ...L.filter((x) => !outIds.has(showKey(x.s))).map(contStill), ...(aniMode() ? listElsewhere(out).map(newStill) : [])];", APP)  # one tile per show, disk or online (TODO 265)
        self.assertIn('${behind ? `<span class="newtag">${behind} new</span>` : ""}<em>E${n}</em>', APP)
        self.assertIn("!out.some((x) => x.e.id === e.id && airAt(e, now) <= now)", APP)
        self.assertIn(".cc-art .newtag{position:absolute", CSS)
        self.assertIn(".cc-art:has(.ccbar) .cc-go{bottom:22px}", CSS)  # play sits above the bar (Elias: "clipping")

    def test_dock_keeps_its_size(self):
        # Elias, TODO 236: no shrinking while you scroll down
        self.assertNotIn("dockScroll", APP)
        self.assertNotIn("tb-min", CSS)

    def test_bars_above_the_dock_are_their_own_pills(self):
        # Elias, TODO 239: joined to the dock as one block they "looked bad"
        self.assertIn("--bar-at:calc(22px + var(--dock) + env(safe-area-inset-bottom))", CSS)  # 10 px above the dock
        self.assertIn(".rbar{left:12px;right:12px;bottom:calc(22px + var(--dock) + env(safe-area-inset-bottom));height:62px;padding:0 8px;gap:8px;border-radius:31px;", CSS)
        self.assertIn(".pbar{display:flex;gap:8px;padding:7px;border-radius:31px;background:var(--dockbg);box-shadow:var(--pill-sh)", CSS)
        self.assertIn("border-radius:26px;background:var(--dockbg);box-shadow:var(--pill-sh);transition:bottom .3s var(--ease)}", CSS)  # #selbar
        self.assertNotIn("0 0 26px 26px", CSS)  # the dock is never flattened to join a bar
        self.assertNotIn("26px 26px 0 0;background:var(--dockbg)", CSS)

    def test_library_filter_sheet(self):
        # Elias picked look 2 of "rows, then a page": what's on first with ×, the rest as rows, a page per filter
        self.assertIn('<div class="lib2 fsheet"><div class="filters">${grab}${fltSheet(libModel())}</div></div>', APP)  # built over the page, not copied from it
        # a pick repaints the sheet, the bar and the posters, never the page (it flickered)
        self.assertIn("if (f) S.fltDirty = true; else paintWall(false);", APP)  # the posters follow on close: per-tap repaints lagged
        self.assertIn("if (S.fltDirty) { S.fltDirty = false; paintWall(true); }", APP)
        # ranges: one track, two thumbs you drag; no native double range there
        self.assertIn("if (FRANGE[k]) body = fslider(k, ...FRANGE[k]());", APP)
        self.assertIn('const NO_PULL = "input[type=range], .fsl,', APP)  # dragging a thumb never pulls the sheet down
        self.assertIn(".fsheet .fst{position:relative;height:48px;margin:0 16px;touch-action:none;cursor:pointer}", CSS)
        self.assertIn(".pbar,#selbar,.libbar,.fsheet .filters,#portal .fltscrim{-webkit-backdrop-filter:none!important", CSS)  # no blur behind the sheet on touch
        self.assertIn("isPhone() ? paintPortals() : render(); },", APP)  # opening doesn't redraw the page
        self.assertIn('id="fspg-${k}"', APP)  # each page its own node: it slides in
        self.assertIn("if (s.dx > 70) { buzz(); A.fpage(\"\"); return; }", APP)  # swipe right: back
        self.assertIn(".fsheet .filters.closing{animation:sheetOut .2s var(--ease) both}", CSS)
        self.assertIn('["genres", "Genres", "tag"]]', APP)  # genres moved in
        self.assertIn('data-a="foff" data-v="${k}" aria-label="Remove ${esc(l)}"', APP)
        self.assertIn('<button class="btn pri fltdone" data-a="fltclose">Show ${n}</button>', APP)  # says what you'll get
        self.assertNotIn(">any<", APP[APP.index("function fltSheet"):APP.index("function fltRepaint")])  # no "any" rows
        self.assertIn('if (k === "group" || isPhone()) { fltRepaint(); return; }', APP)
        self.assertIn(".fsheet .filters{gap:0;padding:12px 16px 0;flex-wrap:nowrap}", CSS)  # a tall sheet wrapped into columns


class PhoneLibrary(unittest.TestCase):
    """TODO 239 (Elias picked mockup 1): the list's name is the title; one bar
    above the dock switches lists, sorts, filters and swaps posters ⇄ rows."""

    def test_the_list_is_the_title(self):
        self.assertIn('<div class="hello lph"><h1 class="hd">${esc(lt)}</h1><span class="n">${ln}</span>', APP)
        self.assertIn('return [cur.k === "ALL" ? "All shows" : cur.l, cur.side ? cur.n : libList(m).length];', APP)  # what the filters leave
        # no chips row, no sort line, no genre row on a phone
        self.assertIn("(m.cold || isUn || rail || ph) ? \"\" : genreTray(m)", APP)
        self.assertNotIn('<div class="lsort">', APP)

    def test_the_bar(self):
        self.assertIn('if (isPhone() && S.view === "library" && S.data && !$("#app .lib2.plph")) html += libBar();', APP)
        self.assertIn('document.body.classList.toggle("has-lbar", html.includes(\'class="libbar\'));', APP)
        for a in ('data-a="lpick"', 'data-a="lsortm"', 'data-a="fltopen"', 'data-a="lview"'):
            self.assertIn(a, APP)
        self.assertIn(".libbar{position:fixed;left:12px;right:12px;bottom:var(--bar-at);z-index:32", CSS)  # above the dock's fade
        self.assertIn("body.lt-vis .libbar .lnm{max-width:0;opacity:0}", CSS)  # the name only once the title is gone
        self.assertIn("body.flt-open .libbar,body.rmt-open .libbar,body.deck-open .libbar,body.srch .libbar{visibility:hidden}", CSS)
        self.assertIn(".pbar,#selbar,.libbar,.fsheet .filters,#portal .fltscrim{-webkit-backdrop-filter:none!important", CSS)  # no blur over a moving page on touch

    def test_posters_or_rows(self):
        self.assertIn('lview: (v) => { if (libView() === v) return; S.lib.view = v; saveLib();', APP)  # remembered
        self.assertIn('const lv = isPhone() && (m.cold || !["PLAYLISTS", "STORAGE"].includes(S.lib.tab)) ? " lv-" + libView() : "";', APP)
        self.assertNotIn(".lib2 .wall.lv-posters .card h3,.lib2 .wall.lv-posters .card .m{display:none}", CSS)  # posters keep their title again (Elias, TODO 236)
        self.assertIn(".lib2 .wall.lv-rows .card{width:100%;display:grid;grid-template-columns:56px minmax(0,1fr)", CSS)

    def test_sort_sheet_says_the_direction(self):
        self.assertIn('title: ["A to Z", "Z to A"]', APP)
        self.assertIn('r("lgroup", "", "One card per franchise", byFranchise())', APP)  # was "show: each show" in the filters

    def test_lists_sheet_and_tab_again(self):
        self.assertIn('const SIDE = { PLAYLISTS: "list", UNTRACKED: "folder", MATCH: "search", STORAGE: "disk" };', APP)
        # phones too, like the PC, and the filters go too (Elias, TODO 236)
        self.assertIn('if (v === "library" && same && (S.lib.tab !== "ALL" || filtersActive())) {', APP)
        self.assertIn('S.lib.tab = "ALL"; clearFilters(); saveLib();', APP)
        self.assertIn("if (isPhone()) scrollTo(0, 0); // another list starts at its title", APP)

    def test_round_two_fixes(self):
        # Elias, 2026-11-13: the bar flashed on every change (rebuilt each time)
        self.assertIn("if (el._html !== html) { el._html = html; morphHTML(el, html); }", APP)
        # the progress line sits under the words in rows, not on the small poster
        self.assertIn('${ph && inProg(e.status) && pct ? `<i class="rprog">', APP)
        self.assertIn(".lib2 .wall.lv-rows .card .pw .prog{display:none}", CSS)
        # the show page's Play row is a strip like the remote's
        self.assertIn("if (b) html += tile ? playStrip(b, tile, more) :", APP)
        self.assertIn(".pbar.strip{align-items:center;gap:8px;height:62px;padding:0 8px}", CSS)
        # a drag on a bar or the dock doesn't scroll the page behind it
        self.assertIn("#tabbar,.rbar,.pbar,#selbar,.libbar{touch-action:none;overscroll-behavior:contain}", CSS)

    def test_bar_slides_with_the_page(self):
        self.assertIn('const lb = $("#portal .libbar"); // the Library\'s bar belongs to its page: it slides with it', APP)

    def test_small_fixes(self):
        self.assertIn("#totop{display:none}", CSS)  # the open tab again goes to the top
        self.assertIn(".dialog.match>*{min-width:0}", CSS)  # the match sheet's guesses row doesn't widen it past the screen
        self.assertIn(".rview .rrb .seg{display:flex;flex-wrap:wrap", CSS)  # remote choices wrap, not run off the edge
        self.assertIn("#pal .plist{-webkit-mask:linear-gradient", CSS)

    def test_home_a_hero_and_rails(self):
        # Round 2 (Elias picked Home A): the up-next fills the top, the rest are sideways rails.
        self.assertIn("function upHero(up)", APP)
        self.assertIn('<div class="uph-in" data-a="open" data-v="${esc(s.id)}">', APP)  # the text opens the show too (Elias)
        self.assertNotIn('aria-label="Open ${esc(s.title)}">${ico("chevr")}</button>', APP)  # no › beside Play
        self.assertIn("art = s.poster || safeThumb(sea, ep) || s.banner;", APP)  # a wide banner shows a sliver in a tall hero
        self.assertIn('<div class="crail">${tiles.join("")}</div>', APP)  # new episodes first, then contStill (TODO 236)
        self.assertIn(".home2.phone .rdy{flex-wrap:nowrap;overflow-x:auto", CSS)
        self.assertIn("function Home() {\n  if (isPhone()) return HomePhone();", APP)  # the PC Home is untouched

    def test_sideways_rails_do_not_switch_pages(self):
        # Elias: swiping the show page's episodes went back / to another tab.
        self.assertIn('.looks, .rdy, .agenda, .crail, .jchips, .brrow")', APP)
        self.assertIn('!(t.closest(".strip") && !(isPhone() && t.closest(".eps") && !t.closest(".frpage")))', APP)

    def test_show_page_round_fixes(self):
        self.assertIn(".sp2.frpage .about:not(.tagsopen) dd.tags .tg:nth-child(n+7){display:none}", CSS)
        self.assertIn(".sp2.frpage .castrow .ot .pw{width:84px;margin-top:0", CSS)  # supporting faces sat lower
        self.assertNotIn(".tord", CSS)  # the watch-order link is gone (Decision 66: the season dropdown); Sub/Dub was cut off by it
        # Elias: thick gaps between episode tiles — the rows' 40 px for ⋯ stayed; ⋯ itself sat off screen
        self.assertIn(".sp2.frpage .eps.strip .ep{display:block;flex:none;width:228px;padding-right:0;", CSS)
        self.assertIn(".sp2.frpage .eps.strip .ep .dots{left:auto;right:-6px;top:calc(228px * 9 / 16 + 4px)", CSS)
        self.assertIn(".sp2.frpage .hero .grp [data-a=frmore]{display:none}", CSS)  # one ⋯ only: the dock's (Elias)

    def test_row_above_the_episodes_swipes_back(self):
        # TODO 240 (Elias): the empty space between "Season 1" and Sub/Dub swipes back;
        # only the real sideways scrollers in that row keep the finger
        line = next(l for l in APP.splitlines() if "const inApp = t.closest?." in l)
        self.assertNotIn(".eps-head", line)
        self.assertNotIn(".tabs2", line)
        for sel in (".seg", ".rels", ".tabs", ".crail"):
            self.assertIn(sel, line)

    def test_about_is_a_list_not_chips(self):
        # TODO 240 (Elias): the facts read as ~20 pills, two numbers without a name.
        # Now one fact a row, name left, value right; format and year only at the top.
        self.assertIn(".sp2.frpage .about dl{display:grid;grid-template-columns:auto minmax(0,1fr)", CSS)
        self.assertIn(".sp2.frpage .about .top{display:none}", CSS)
        self.assertIn(".sp2.frpage .about dt.tgk{order:10;", CSS)
        self.assertNotIn("border-radius:999px;background:rgba(255,255,255,.07);font:600 12.5px var(--ui);color:var(--ink-2)}", CSS)
        self.assertIn('k === "format" || k === "year" || k === "score" ? \' class="top"\' : k === "status" ? \' class="st"\' : ""', APP)
        # the AniList score sits in the top line right after the year, with its dots (Elias)
        self.assertIn("${factLine(facts, e, count)}", APP)
        self.assertIn('<span class="epsh"> eps</span>', APP)  # "12 episodes" was too long on the phone (Elias)
        self.assertIn(".sp2.frpage .hero .meta .epsh{display:inline}.sp2.frpage .hero .meta .epln{display:none}", CSS)
        self.assertIn('!(e.title || "").toLowerCase().startsWith(p.title.toLowerCase())', APP)  # "Blue Box" above "Blue Box Season 2"
        self.assertIn(".sp2.frpage .hero .meta .topfacts{flex:1 1 0}", CSS)
        self.assertIn('e.status !== "FINISHED" && !(e.status === "RELEASING" && airing)', APP)  # "E6 airs in…" says it
        self.assertIn(".sp2 .meta .scr{display:none}", CSS)
        self.assertIn(".sp2.frpage .hero .meta .scr{display:inline}", CSS)
        self.assertIn('<dt class="tgk">tags</dt><dd class="tags"><span class="dw">', APP)
        # no dot at a line's end or start: words joined by a zero-width space, the dot drawn by CSS
        self.assertIn('const ZW = "\\u200b";', APP)
        self.assertIn(".sp2 .about dd .dw{display:block;margin-left:-1.4em}", CSS)
        self.assertIn(".sp2.frpage .about dd.gen .dw{margin:0 -1.4em 0 0}", CSS)

    def test_top_corners_are_bare_icons(self):
        # Elias picked B: no circle, a white icon with a soft shadow; back is a chevron on phones
        self.assertIn("#nav .setb,:root[data-bar] #nav .setb{width:44px;height:44px;margin:0 -10px 0 0;padding:0;gap:0;border-radius:50%;background:none!important", CSS)
        self.assertIn('<button class="backbtn" data-a="back">${ico("chevl")}${backLabel()}', APP)

    def test_desktop_back_is_the_action_bar_pill(self):
        # Elias picked H: the Download bar's glass pill, its height and font, no esc chip
        self.assertIn(".sp2 .backbtn{display:flex;width:fit-content;align-items:center;gap:8px;height:42px;padding:0 18px 0 12px;border-radius:999px;font:600 14.5px var(--ui);color:var(--ink);background:var(--glass);box-shadow:var(--edge);backdrop-filter:blur(14px);margin:18px 0 -16px!important", CSS)
        self.assertNotIn(".backbtn:hover .ico{transform:translateX", CSS)  # Elias: the arrow's hover slide looked odd
        self.assertIn(".sp2 .backbtn:hover::before{background:rgba(255,255,255,.1)}", CSS)
        self.assertIn(".sp2 .backbtn::before{content:\"\";position:absolute;inset:4px;", CSS)  # the wash sits inside the glass, like a button in the action bar  # Elias: the Download button's hover (its .1 white wash)

    def test_home_hero_meets_a_plain_background(self):
        # Elias: scrolling Home showed an edge under the hero — the blurred art and the
        # accent glow behind the page were lighter than the colour the hero fades to
        self.assertIn("body.pg-uph #canvas>i:not(.cv-grain){opacity:0}", CSS)
        self.assertIn("body.pg-uph #canvas>i:not(.cv-grain){transition:opacity .25s}", CSS)  # art and wash together: the art outlived its wash
        self.assertIn("body.pg-uph #canvas{background:var(--bg)}", CSS)

    def test_phone_rails_scroll_freely_without_snap(self):
        # Elias (2026-12-16): x mandatory clamped phone flings to 2–3 cards; all 7 phone
        # horizontal rails now scroll freely edge-to-edge without snap or the old 16 px left fade.
        self.assertNotIn("scroll-snap-type:x mandatory", CSS)
        for rule in (
            ".sp2.frpage .eps.strip{flex-direction:row;gap:10px;overflow-x:auto;overflow-y:hidden;margin:0 -16px;padding:2px 16px 6px;scroll-behavior:auto;scroll-snap-type:none;overscroll-behavior-x:contain;",
            ".home2.phone .crail{display:flex;gap:12px;overflow-x:auto;margin:0 -16px;padding:0 16px 4px;scroll-snap-type:none;overscroll-behavior-x:contain;",
            ".home2.phone .rdy{flex-wrap:nowrap;overflow-x:auto;gap:12px;margin:0 -16px;padding:0 16px 4px;scrollbar-width:none;scroll-snap-type:none;overscroll-behavior-x:contain}",
            ".hstrip{scroll-behavior:auto;scroll-snap-type:none;overscroll-behavior-x:contain}",
            ".jr2.phone .jchips{display:flex;gap:8px;margin:0 -16px;padding:0 16px 2px;overflow-x:auto;scrollbar-width:none;scroll-snap-type:none;overscroll-behavior-x:contain}",
            ".sp2.rv .eps.strip{flex-direction:row;gap:10px;overflow-x:auto;overflow-y:hidden;margin:0 -16px;padding:2px 16px 6px;scroll-behavior:auto;scroll-snap-type:none;overscroll-behavior-x:contain;",
            ".brw.brphone .brrow{display:flex;overflow-x:auto;scroll-snap-type:none;overscroll-behavior-x:contain;",
            "#app .sp2.frpage .eps.strip,#rmt .sp2.rv .eps.strip{-webkit-mask:none;mask:none}",
            ".sp2:not(.frpage):not(.rv) .eps .ep{content-visibility:auto;contain-intrinsic-size:auto 90px}",
            ".sp2:is(.frpage,.rv) .eps.strip .ep:nth-child(n+7){content-visibility:auto;contain-intrinsic-size:auto 228px auto 190px;overflow-clip-margin:24px}",
        ):
            self.assertIn(rule, CSS)
        # Desktop strips stay untouched
        self.assertIn(".sp2 .eps.strip{display:flex;gap:16px;overflow-x:auto;overflow-y:visible;padding:8px 6px 14px;margin:0 -6px;scroll-behavior:smooth;scroll-snap-type:x proximity;", CSS)
        self.assertIn(".hstrip{display:flex;gap:20px;overflow-x:auto;padding:12px 8px 16px;margin:-12px -8px 0;scroll-behavior:smooth;scrollbar-width:none;scroll-snap-type:x proximity;", CSS)

    def test_episode_tile_art_stays_in_its_ring(self):
        # Elias: hovering zoomed the art past the ring, and the progress bar ran past the
        # rounded corners and under the ring
        self.assertIn(".sp2 .eps.strip .ep:hover .epimg{transform:none}", CSS)
        self.assertIn(".sp2 .eps.strip .ep .eprog{height:16px;border-radius:0 0 16px 16px;overflow:hidden", CSS)
        self.assertIn(".sp2 .eps.strip .ep.resume .eprog,.sp2 .eps.strip .ep.sel .eprog{left:2px;right:2px;bottom:2px", CSS)


class PhonePlayerOnThePicture(unittest.TestCase):
    """TODO 302: Elias picked B "on the picture" (2026-12-02): no deck. Back, the title and ⚙
    at the top; −10 · Play · +10 in the middle; the time, Turn and the timeline at the bottom;
    darker edges. Episodes, audio, speed, sleep, picture and the lock live in the ⚙ menu."""

    def test_the_controls_sit_on_the_picture(self):
        self.assertNotIn("pp-deck", APP + CSS)
        self.assertNotIn("pp-tabs", APP + CSS)
        self.assertIn('<button class="pp-ic pp-gear" data-a="ppmenu"', APP)
        self.assertIn('data-a="ppjump" data-v="-10"', APP)
        self.assertIn('<button class="pp-pb" data-a="pptoggle"', APP)
        self.assertIn('data-a="ppjump" data-v="10"', APP)
        self.assertIn('<button class="pp-ic pp-rot" data-a="pprot" aria-label="Turn the picture">', APP)
        self.assertIn("#pp .pp-scrim{position:absolute;inset:0;z-index:1;pointer-events:none;opacity:0", CSS)  # darker edges
        self.assertIn("--pdock:#1c1d22", CSS)  # the dock's colour for the menu and pills; no blur (it lags phones)

    def test_the_lock_left_the_top_row(self):
        top = APP[APP.index('<div class="pp-top">'):APP.index('<div class="pp-mid">')]
        self.assertNotIn("pplock", top)
        self.assertIn('row("pplock", "", "lock", "Lock the screen", "", false)', APP)
        self.assertIn("#pp.locked .pp-top,#pp.locked .pp-mid,#pp.locked .pp-bot,#pp.locked .pp-skip,#pp.locked .pp-scrim{opacity:0!important", CSS)

    def test_the_gear_menu(self):
        main = APP[APP.index("function ppMenuMain()"):APP.index("function ppMenuList(view)")]
        for what in ('"Episodes"', '"Audio &amp; subs"', '"Speed"', '"Sleep timer"', '"Picture"', '"Finish episode"'):
            self.assertIn(what, main)
        self.assertIn('ppmenu: (val) => ppMenu(val || (PP.menu ? null : "main")),', APP)
        self.assertIn("#pp .pp-menu{position:absolute;z-index:4;", CSS)
        self.assertIn("transform-origin:top right", CSS)  # grows from the corner
        self.assertIn("#pp .pp-menu.deep .pp-mv{transform:translateX(-50%)}", CSS)  # a list slides in
        self.assertIn("PP.pickT = setTimeout(() => ppMenu(null), 260);", APP)  # a pick closes it after the tick moves
        self.assertIn("if (PP.menu && !e.target.closest(\".pp-menu, .pp-gear\")) { e.stopPropagation(); return ppMenu(null); }", APP)

    def test_back_closes_the_menu_or_sheet_first(self):
        # One shared history entry while ⚙ or Episodes shows; back takes that, not the player.
        layer = APP[APP.index("function ppLayer()"):APP.index("function ppMenu(view)")]
        self.assertIn('ovOpen("ppl", () => { ppMenu(null); ppPanel(null); });', layer)
        self.assertIn('ovClosed("ppl")', layer)
        menu = APP[APP.index("function ppMenu(view)"):APP.index("function ppPicked(t)")]
        self.assertIn("PP.menu = view || null;\n  ppLayer();", menu)
        self.assertIn('PP.panel = kind ? "eps" : null;\n  ppLayer();', APP)
        # Closed by hand with the menu up: both entries go in one step.
        self.assertIn('ovDrop("ppl"); ovDrop("pp"); ovSkip++; history.go(-2);', APP)

    def test_browser_back_only_leaves_full_screen(self):
        # A phone browser spends the first back on leaving full screen; the menu stays
        # for the next back. Elias (2026-12-02): one back doing both "is just weird".
        self.assertNotIn('addEventListener("fullscreenchange"', APP)
        self.assertNotIn("PP.refull", APP)

    def test_next_episode_shows_in_the_ending(self):
        self.assertNotIn('class="pp-nx"', APP)
        self.assertIn('const nx = seg.kind === "ed" && !!ppNextEp()', APP)
        self.assertIn('a: nx ? "ppnextep" : "ppskip"', APP)
        self.assertIn("#pp .pp-np i{display:block;height:100%;width:var(--np,0%)", CSS)

    def test_skip_rides_above_the_timeline(self):
        self.assertIn('<i class="dot ${seg.kind === "op" ? "op" : "ed"}"></i>', APP)
        self.assertIn("#pp.ui .pp-skip{bottom:calc(var(--pbot) + var(--bot) + 8px)}", CSS)

    def test_subtitles_sit_on_the_picture(self):
        # Elias's screenshot: upright, the lines sat at the screen's bottom, under the controls
        self.assertIn("#pp.tall:not(.fill) video{top:0;bottom:0;height:auto;max-height:100%;margin:auto 0}", CSS)
        self.assertIn('el.classList.toggle("tall", el.clientHeight > el.clientWidth);', APP)
        # sideways they move above the timeline while it shows, and placed lines (signs) stay
        self.assertIn('if (c._l === "auto") c.line = up ? -5 : "auto";', APP)
        self.assertIn("t.removeCue(c); t.addCue(c);", APP)

    def test_gestures(self):
        self.assertIn("function ppTap(e)", APP)
        self.assertIn("now - T.t < (T.run ? 700 : 300)", APP)  # two taps jump, each tap after adds 10 s
        # Elias: two taps in the middle play/pause, and a double tap never brings the controls up
        self.assertIn("if (!side) { PP.tap = {}; if (v) v.paused ? v.play()", APP)
        self.assertIn("Date.now() - (PP.quiet || 0) < 1500) return;", APP)
        self.assertIn('el.addEventListener("touchend"', APP)  # a scrolling list cancels pointer events
        self.assertIn('g.axis = g.sheet ? (ay > ax && g.dy > 0 && g.top ? "down" : "scroll")', APP)
        self.assertIn("#pp .pp-panel.out{transform:translateY(100%)!important", CSS)  # closing slides away

    def test_the_dot_sits_on_top_of_the_marks(self):
        # Elias: the opening's mark ran over the timeline's dot — the bar is drawn under the slider now
        self.assertIn("#pp .pp-seek::-webkit-slider-runnable-track{height:4px;border-radius:2px;background:transparent}", CSS)
        self.assertIn("z-index:0;pointer-events:none;border-radius:2px;background:rgba(255,255,255,.18)}", CSS)
        self.assertIn('r.parentElement.style.setProperty("--p"', APP)


class PhonePlayerTurn(unittest.TestCase):
    """TODO 302: "a control to turn the player by ninety degrees"."""

    def test_the_app_turns_its_screen(self):
        java = (support.ROOT / "android/app/src/main/java/io/github/elias8832/animehub/MainActivity.java").read_text(encoding="utf-8")
        self.assertIn("@JavascriptInterface public void setOrientation(String how)", java)
        self.assertIn("ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE", java)
        self.assertIn("setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED);  // a player left turned", java)
        self.assertIn("if (ppHasAppTurn()) { ppTurn(false); try { return window.AnimeHubApp.setOrientation(want); } catch {} }", APP)
        self.assertIn('if (ppHasAppTurn()) { try { window.AnimeHubApp.setOrientation("auto"); } catch {} }', APP)  # closing gives the phone its own turning back

    def test_elsewhere_the_player_itself_turns(self):
        # a browser in full screen locks the turn; an older app or an iPhone turns the player 90°
        self.assertIn("return screen.orientation.lock(want).catch(css);", APP)
        self.assertIn('transformOrigin: "0 0", transform: "rotate(90deg)"', APP)
        # taps and swipes are read in the turned player's own directions
        self.assertIn("const ppPt = (t) => PP.turned ? { x: t.clientY, y: innerWidth - t.clientX } : { x: t.clientX, y: t.clientY };", APP)
        # the phone really turning drops the player's own turn
        self.assertIn("if (PP.vland !== undefined && land !== PP.vland && PP.turned) PP.turned = false;", APP)


class PhoneRound3(unittest.TestCase):
    """TODO 177 round 3: Elias picked Calendar A (agenda), Journal A (tabs), Settings B (inline rows)."""

    def test_calendar_is_an_agenda_on_phones(self):
        self.assertIn("if (isPhone() && aniMode()) return CalPhone();", APP)
        self.assertIn('<div class="agstrip">', APP)
        self.assertIn('data-a="agjump"', APP)
        self.assertIn("agjump: (v) =>", APP)
        self.assertIn(".agday{scroll-margin-top:76px}", CSS)

    def test_the_tablet_timeline_is_not_squeezed_by_the_progress_bar(self):
        # the download bar's .tline (6 px tall) hid the calendar's airing list
        self.assertIn("span.tline{flex:1;height:6px;", CSS)
        self.assertNotIn("\n.tline{flex:1;height:6px;", CSS)

    def test_journal_has_history_and_stats_tabs_on_phones(self):
        self.assertIn('jTab: lsGet("jTab", "history")', APP)
        self.assertIn('data-a="jtab"', APP)
        self.assertIn('<div class="jchips">', APP)
        self.assertIn("jtab: (v) =>", APP)

    def test_journal_tabs_follow_a_sideways_finger(self):
        self.assertIn("function jPaint(p, live)", APP)
        self.assertIn('<div class="jpages"><div class="jtrack">', APP)
        self.assertIn("jp: !!t.closest(\".jr2.phone .jpages\")", APP)  # the page swipe yields while the tabs can move
        self.assertIn(".jr2.phone:not(.jmove) .jpane:not(.on){height:0;overflow:hidden}", CSS)

    def test_settings_rows_put_the_choice_beside_the_name(self):
        # Decision 94 replaced round 3's rows: a switch or a value beside the name, buttons under it
        self.assertIn(".set2:where(.phone,.pset) .settings .srow{display:grid;grid-template-columns:minmax(0,1fr) auto;", CSS)
        self.assertIn(".set2:where(.phone,.pset) .settings .srow>.ctl:has(>.pkseg){grid-column:1/-1;grid-row:2;", CSS)



class PhoneRound4(unittest.TestCase):
    """TODO 177 round 4: Elias picked Search B (field at the thumb, tidied) and Remote B (big controls on the art)."""

    def test_search_top_hit_rises_from_the_field(self):
        # TODO 238 (Elias: A's look, B's list): one top hit right above the field, the rest stacked upward.
        self.assertIn(".pal2.touch.up .plist{display:flex;flex-direction:column-reverse;", CSS)
        self.assertIn('"srtop art" + fresh', APP)
        self.assertIn('<div class="srscope">', APP)
        self.assertRegex(APP, r'srplan: (async )?\(v, t\) => \{')
        self.assertIn("return l?.closest(\".up\") ? { scrollTop: l.scrollHeight - l.clientHeight + l.scrollTop } : l;", APP)  # pull-to-close only from the visual top

    def test_search_field_is_a_dock_pill(self):
        self.assertIn("#pal .pin{height:62px;padding:0 9px 0 18px;gap:12px;border-radius:26px;background:rgba(28,29,34,.96)", CSS)
        self.assertNotIn('content:"Cancel"', CSS)

    def test_remote_has_art_big_controls_and_rows(self):
        self.assertIn('<div class="rart" style="background-image:', APP)
        self.assertIn('data-a="rmt" data-v="back" aria-label="Back 10 seconds" ${busy}>−10</button>', APP)
        self.assertIn("rmtrow: (v) =>", APP)
        self.assertIn("S.rmtRow]);", APP)  # opening a row redraws the remote
        self.assertNotIn("rsleep", APP)
        self.assertIn(".sp2.rv .eps.strip{flex-direction:row", CSS.replace(".sp2.frpage .eps.strip,", ""))


class PlayOnTheOtherSide(unittest.TestCase):
    """Elias, 2026-11-10: a long-press on an episode also offers the place the
    phone's Play button doesn't use (Decision 71). Checked live with
    Work/phone-player/longpress.cjs at 390×844."""

    def test_the_menu_offers_the_other_place(self):
        i = APP.index("function cmOther(")
        body = APP[i:APP.index("\n}\n", i)]
        self.assertIn("awayDevice() && (!S.settings?.android || S.pcPaired) ? playWhere() : null", body)  # the Android app: once paired (TODO 263)
        self.assertIn('to === "pc" ? "Play on the PC" : "Play on this phone"', body)
        self.assertIn('`data-where="${to}"`', body)

    def test_the_android_app_plays_here_until_paired(self):
        # Decision 88: no PC to ask about and no Play button choice in Settings,
        # until the app is paired with one (TODO 263, Decision 104): then as in the browser.
        self.assertIn('const playWhere = () => { if (S.settings?.android && !S.pcPaired) return "phone";', APP)
        self.assertIn("const here = awayDevice() && (!S.settings?.android || S.pcPaired) ? ", APP)
        self.assertIn('if (S.settings?.android) return pcPlay(id, fromStart, mode, rewatch);', APP)  # "On the PC" goes through the app's hub, Sub/Dub too

    def test_the_android_app_downloads_to_the_phone_or_paired_pc(self):
        # TODO 249/250 (Decision 115): Android downloads to this phone by default
        # (even when paired); Settings → Online episodes → Downloads can switch to The PC,
        # and each episode's ⋯ menu offers the other destination too.
        self.assertIn('const dlWhere = () => (S.settings?.android ? (S.pcPaired && lsGet("dlWhere", null) === "pc" ? "pc" : "phone") : "local");', APP)
        self.assertIn('if (w === "pc") return pcDownload(mid, eps);', APP)
        self.assertIn('api("/api/peer", { op: "download", media_id: mid, episodes: eps, ...ans })', APP)
        self.assertIn('openModal({ t: "vpn", go: () => pcDownload(mid, eps, { ...ans, vpn_ok: true }), skp: false, pc: r.vpn || {} })', APP)
        self.assertIn('pcDl ? "Download on PC" : "Download"', APP)
        self.assertIn('if (dlAlt) end.push(cmRow("dlep", dlId || onlineId, "download", pcDl ? "Download to this phone" : "Download on PC"', APP)
        # Live phone downloads surfaces: bare ring icon (#dlchip, Option A), bottom sheet (DlDlg),
        # actionable setup sheet (DlSetupDlg), Settings embedded queue (#dlset-box), and toasts.
        self.assertIn('id="dlchip" data-a="dlsheet"', (support.ROOT / "web" / "index.html").read_text(encoding="utf-8"))
        self.assertIn("function paintDlChip(", APP)
        self.assertIn('class="dlring"', APP)
        self.assertIn("#dlchip:not([hidden]){position:relative;display:inline-grid;place-items:center;width:44px;height:44px;", CSS)
        self.assertIn("function DlDlg()", APP)
        self.assertIn("function DlSetupDlg()", APP)
        self.assertIn("function DelEpDlg()", APP)
        self.assertIn('api("/api/delete-files", { episode_ids: m.ids })', APP)
        self.assertIn('cmRow("delep", verId || id, "trash"', APP)
        self.assertIn('data-a="seldel"', APP)
        self.assertIn('cmRow("delsea", String(e.id), "trash"', APP)
        self.assertIn('if (r?.dl_setup) return void openDlSetup(', APP)
        self.assertIn('<div id="dlset-box" class="dlset-box">${dlEmbeddedHTML()}</div>', APP)
        self.assertIn('const TERMUX_DL_TOOLS = "pkg install -y python-yt-dlp ffmpeg";', APP)
        self.assertIn('const TERMUX_DL_STORAGE = "termux-setup-storage";', APP)
        self.assertNotIn("pkg install -y yt-dlp", APP)
        self.assertNotIn("Downloads to this phone aren't in the Android app yet.", APP)
        self.assertNotIn("Phone downloads aren't in the app yet", APP)
        self.assertIn("dlTell(S.dl, dls);", APP)
        self.assertIn('failJob ? "download failed"', APP)

    def test_one_floating_player_at_a_time(self):
        # TODO 263 (Elias: "two pills", round 4: Play strip look): with the remote's
        # bar up, Play + ⋯ sit in the page as a pair and the bar wears the strip's round still.
        self.assertIn('if (isPhone() && (S.view === "show" || S.view === "fr") && !document.body.classList.contains("rmt-on")) {', APP)
        self.assertIn('if (!document.body.classList.contains("rmt-on")) { document.body.classList.add("rmt-on"); paintPortals(); }', APP)
        self.assertIn('<button class="btn ic ctamore" aria-label="More" data-a="frmore">${ico("dots")}</button>', APP)
        self.assertIn("body.rmt-on .sp2.frpage .hero .cta:has(>:is(.btn.pri,.waitb)){display:grid!important;grid-template-columns:1fr 48px;", CSS)
        self.assertIn("const still = ctx ? epThumbOf(ctx.sea.thumbs, ctx.ep) : null, tsrc = still || s?.poster;", APP)
        self.assertIn(".rbar img,.rbar .rph{width:46px;height:46px;border-radius:50%;box-shadow:var(--edge)}", CSS)

    def test_every_place_an_episode_starts(self):
        # Episode menus, Home's Continue watching, and every other Play button.
        self.assertIn("if (playable) rows.push(cmOther(id));", APP)
        self.assertIn('"↵") + cmOther(ep.id) : ""}${cmRow("open"', APP)
        self.assertIn('const pb = e.target.closest("[data-a=play][data-v], [data-a=deckplay][data-v]");', APP)
        self.assertIn("${cmOther(id)}`;", APP[APP.index("function playMenu("):])

    def test_it_plays_there_without_asking(self):
        self.assertIn("playon: (v, t) => play(v, 0, undefined, false, undefined, undefined, t.dataset.where),", APP)
        self.assertRegex(APP, r"\n  phone: \['<rect ")

    def test_a_phone_with_a_pen_is_still_a_phone(self):
        # S23 Ultra: the S Pen makes (any-pointer:fine) true; only the main pointer counts.
        i = APP.index("const awayDevice = ")
        line = APP[i:APP.index("\n", i)]
        self.assertNotIn("any-pointer", line)
        self.assertIn('matchMedia("(pointer:coarse)").matches && matchMedia("(hover:none)").matches', line)

    def test_a_finger_hold_on_any_play_button(self):
        # Real phones send no contextmenu on a hold here: the touch long-press does it.
        i = APP.index('document.addEventListener("touchstart", (e) => {\n  clearTimeout(lp?.timer)')
        body = APP[i:APP.index("}, 480) };", i)]
        self.assertIn('const pb = !ep && !cw && t.closest?.("[data-a=play][data-v], [data-a=deckplay][data-v]");', body)
        self.assertIn("playMenu(pb, x, y)", body)


class TabPager(unittest.TestCase):
    """The sideways swipe between Home · Library · Journal · Calendar (Elias,
    2026-11-12: "laggy, slow, doesn't look good"): the next tab is a copy
    beside this one, both follow the finger one to one, then the tab is built
    for real with no entrance."""

    def body(self, name):
        i = APP.index(f"function {name}(")
        return APP[i:APP.index("\n}\n", i)]

    def test_follows_the_finger_one_to_one(self):
        move = self.body("pagerMove")
        self.assertIn("const tx = to ? d :", move)  # no more half speed
        self.assertIn("pk.style.transform = `translate3d(${(tx - dir * W).toFixed(1)}px,0,0)`; pk.style.opacity = \"1\";", move)
        self.assertIn("pagerInd(p, k)", move)  # the dock's highlight moves with it
        self.assertIn("swSet(", move)  # one style write per frame

    def test_lands_without_an_entrance(self):
        end = self.body("pagerEnd")
        self.assertIn("nav(to, null, true)", end)
        self.assertNotIn("opacity .", end)  # nothing fades a whole page
        self.assertIn('S.navQuiet = !!quiet', self.body("nav"))
        self.assertIn('if (quiet) { go(); return calmIn($("#app")); }', self.body("nav"))
        self.assertIn('app.classList.toggle("nav-in", fresh && !S.navQuiet && !reduceMotion())', APP)
        # its own entrance animations jump to their end (the copy showed it finished)
        self.assertIn("a.finish()", self.body("calmIn"))
        # the backdrop and colour change with the slide, not after it
        self.assertIn("ambient();", end)

    def test_lands_under_its_copy_until_drawn(self):
        # right after a swipe Chrome shows layers it hasn't drawn: the new tab
        # is built unseen under the copy, and shown only after it is drawn
        end = self.body("pagerEnd")
        self.assertIn('app.style.opacity = ".004"; app.style.transform = "";\n    nav(to, null, true);\n    pagerReveal(', end)  # drawn while it waits (at 0 Chrome skips it)
        self.assertIn('app.style.opacity = ""; getComputedStyle(app).opacity; app.style.transition = "";', end)  # no fade
        reveal = self.body("pagerReveal")
        self.assertIn("requestAnimationFrame(() => setTimeout(once, PAGER_DRAW))", reveal)
        self.assertIn('addEventListener("touchstart", once, { capture: true, passive: true });', reveal)  # a touch shows it at once
        # the landing's own scroll back to where the tab was doesn't count as a scroll
        self.assertIn("Math.abs(scrollY - y0) > 2 && once()", reveal)

    def test_body_marks_change_with_the_slide(self):
        # Home's art hides the backdrop and the top bar darkens once scrolled:
        # set at the release from the copy, not after the landing (a white flash on Home)
        end = self.body("pagerEnd")
        self.assertIn("pageMarks(pk.firstChild)", end)
        self.assertIn('b.classList.toggle("sc", sy > 8); b.classList.toggle("sc2", sy > 84);', end)
        self.assertIn("el._sy = sy;", self.body("peekFresh"))
        self.assertIn('function pageMarks(app = $("#app"))', APP)

    def test_copy_loads_its_first_screen(self):
        # its posters load before the swipe, not during it
        self.assertIn('i.loading = "eager"', self.body("peekFresh"))

    def test_copies_are_built_ahead_and_parked(self):
        self.assertIn("peekFresh(to);", self.body("pagerStale"))
        self.assertIn("document.hidden", self.body("pagerStale"))  # never while the app is away
        self.assertIn("if (el._sig !== sig)", self.body("peekFresh"))  # rebuilt only when it changed
        self.assertIn(".tpeek{position:fixed;inset:0;overflow:hidden;pointer-events:none;will-change:transform,opacity;contain:strict;opacity:.004}", CSS)  # kept drawn: at 0 or off screen it came in as holes
        self.assertIn(".tpeek *,.tpeek *::before,.tpeek *::after{animation:none!important;transition:none!important}", CSS)
        self.assertIn('el.inert = true', self.body("peekFresh"))

    def test_copies_do_not_count_as_the_page(self):
        self.assertIn("app.querySelector(sel)", self.body("pageMarks"))
        self.assertIn("#app .lib2 .filters,.tpeek .lib2 .filters{display:none}", CSS)
        still = APP.split("  if (still) { // the pager's copy: what's in sight\n", 1)[1].split("\n  }\n", 1)[0]
        self.assertIn('w.innerHTML = cards.slice(0, 24).join("") || empty;', still)
        self.assertTrue(still.rstrip().endswith("return;"))


class PhoneSettingsC(unittest.TestCase):
    """Decision 94 (TODO 237): Elias picked mockup C for Settings on a phone."""

    def test_list_is_tiles_over_the_show(self):
        self.assertIn("function setHero()", APP)
        self.assertIn('<div class="stiles">', APP)
        self.assertIn('class="stile${warn(k) ? " warn" : ""}"', APP)  # no VPN reads in amber
        self.assertNotIn("setHeads", APP)  # no group headings, as on the PC (Decision 73)
        self.assertIn(".stiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))", CSS)

    def test_sections_get_the_art_and_cards(self):
        self.assertIn('<div class="set2${isPhone() ? " pset" : ""}">${isPhone() ? `${setHero()}', APP)
        self.assertIn(".set2:where(.phone,.pset) .settings .srow:not(.srow+.srow){border-top-left-radius:22px", CSS)

    def test_only_settings_on_a_phone_get_the_touch_controls(self):
        self.assertIn("pickTouch = isPhone();\n  try { return settPage(); } finally { pickTouch = false; }", APP)

    def test_keys_stay_on_the_pc(self):
        self.assertIn("m.keys && !pickTouch ? hkGroup(m)", APP)

    def test_a_list_opens_as_a_sheet_and_the_closing_tap_is_eaten(self):
        self.assertIn('const sheet = !!sel.closest(".pklist");', APP)
        self.assertIn('ovOpen("dd", () => ddClose(false))', APP)  # Android's back closes it
        self.assertIn("if (ddEat && Date.now() - ddEat < 700", APP)
        self.assertIn('e.target.closest?.(".set2 .srow:has(.pksw,.pklist)")', APP)  # the whole row is the target
        self.assertIn("#ddm.sheet{left:8px!important;", CSS)

    def test_settings_open_with_a_short_entrance_on_touch(self):
        # touch drops page entrances (#app.nav-in * is none!important, Decision 44); these beat it
        self.assertIn("#app.nav-in .set2.phone .stile{--ds:.94;animation:setIn", CSS)
        self.assertIn("#app.nav-in .set2.pset .settings{--dx:56px;--dy:0px;animation:setIn", CSS)
        self.assertIn("@keyframes setIn{from{opacity:0;transform:translate(var(--dx,0px),var(--dy,16px)) scale(var(--ds,1))}}", CSS)
        self.assertIn('app.classList.add("setback")', APP)  # Back: the list comes from the left
        self.assertIn("#app.setback .set2.phone :is(.shero,.hello,.slsearch,.stile){--dx:-36px", CSS)
        self.assertIn("#app.setback.nav-in .set2.phone .shero{animation:heroBack", CSS)  # the banner moves on the way out too

    def test_the_sheet_slides_away(self):
        self.assertIn('m.classList.add("out");', APP)
        self.assertIn("#ddm.sheet.out{animation:sheetOut", CSS)
        self.assertIn('clearTimeout(ddClose.t); m.classList.remove("out"); // a sheet still sliding away', APP)

    def test_cards_stay_out_of_the_pop_ups(self):
        # master's pop-ups put Settings rows in .dlb.set2 (TODO 226); the phone cards are for the Settings pages only
        a = CSS.index("Settings on a phone (Decision 94"); b = CSS.index("@keyframes sheetIn", a)
        self.assertNotIn(".set2 ", CSS[a:b])

    def test_pairing_form_sits_in_its_card(self):
        self.assertIn('srow("2. Here", "Scan its QR code with the camera and pick Open in the app, or type the address and code.", `<div class="row peerform">', APP)


class BackPager(unittest.TestCase):
    """The back swipe (Elias, 2026-11-13: "a bit laggy, feels weird to use"):
    like the tab pager, the page you go back to is a copy beside this one, both
    follow the finger, and the page is built for real under its copy."""

    def body(self, name):
        i = APP.index(f"function {name}(")
        return APP[i:APP.index("\n}\n", i)]

    def test_follows_the_finger_beside_the_page_before(self):
        move = self.body("backMove")
        self.assertIn('p.pk.style.transform = `translate3d(${(tx - W).toFixed(1)}px,0,0)`; p.pk.style.opacity = "1";', move)
        self.assertIn("if (p.pb) p.pb.style.transform = t;", move)  # the Play bar goes with its page
        self.assertIn("swSet(", move)
        self.assertNotIn("scale(", move)  # no more shrinking card
        self.assertIn("else if ((p.bk = backTarget())) backLock(p);", APP)
        self.assertIn("if (p.bk) { backMove(p, x); return; }", APP)
        self.assertIn("if (p.bk && p.side) return backEnd(p);", APP)

    def test_copies(self):
        # a tab or the Settings list is built like the pager's copies; a show,
        # franchise or Settings page is the page itself, kept when nav() replaced it
        self.assertIn("setlist: () => Sett()", APP)
        self.assertIn("if (PEEK_PAGE[rec.view]) return peekFresh(rec.view);", self.body("backPeek"))
        self.assertIn("S.backGrab = rec.node;", self.body("backSave"))
        self.assertIn("if (S.backGrab) { S.backGrab.append(...app.childNodes); S.backGrab = null; }", self.body("render"))
        self.assertIn("backSave();", self.body("nav"))
        # ids the CSS doesn't style go, so a lookup never finds the copy
        self.assertIn('if (!PK_IDS.has(e.id)) e.removeAttribute("id")', self.body("backPeek"))
        self.assertIn('$("#app #entryacts")', APP)
        # kept per history entry, the last few
        self.assertIn("curPnid = curNid; curNid = nidNew();", self.body("pushNav"))
        self.assertIn("nid: curNid, pnid: curPnid,", APP)
        self.assertIn("if (backs.size > 6) backs.delete(k);", self.body("backSave"))
        self.assertIn("return (curPnid && backs.get(curPnid)) || null;", self.body("backTarget"))

    def test_lands_under_its_copy(self):
        end = self.body("backEnd")
        self.assertIn('app.style.opacity = ".004"; app.style.transform = "";', end)
        self.assertIn('backSwiped = "pager";\n    history.back();', end)
        self.assertIn("requestAnimationFrame(() => {", end)  # backdrop and marks a frame after the slide starts
        self.assertIn("pageMarks(pk.firstChild);", end)
        self.assertIn('applyNav(st, swiped === "pager");\n  if (swiped === "pager") return backLand();', APP)
        self.assertIn("S.navQuiet = !!quiet; render(stay);", self.body("applyNav"))  # no entrance
        land = self.body("backLand")
        self.assertIn("calmIn(app);", land)
        # where the copy showed it, again after the browser's own scroll restore
        self.assertIn("requestAnimationFrame(() => { scrollTo(0, L.sy); pagerReveal(reveal); });", land)


class AndroidPlayerFullscreen(unittest.TestCase):
    """Elias (2026-11-25): on Android, the status bar stayed visible during
    playback because MainActivity had no fullscreen/immersive mode and always
    padded the WebView by systemBars() | displayCutout()."""

    def test_android_activity_hides_system_bars_and_forwards_cutout(self):
        java = (support.ROOT / "android/app/src/main/java/io/github/elias8832/animehub/MainActivity.java").read_text(encoding="utf-8")
        self.assertIn("@JavascriptInterface public void setFullscreen(boolean on)", java)
        self.assertIn("BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE", java)
        self.assertIn("ctrl.hide(android.view.WindowInsets.Type.systemBars())", java)
        self.assertIn("ctrl.show(android.view.WindowInsets.Type.systemBars())", java)
        self.assertIn("if (hasFocus && fullscreen) applyFullscreen();", java)
        self.assertIn("if (fullscreen) setFullscreen(false);", java)
        self.assertIn("s.setProperty('--pp-sat'", java)
        self.assertIn("s.setProperty('--pp-sal'", java)
        self.assertIn("android.view.WindowInsets.CONSUMED", java)

    def test_player_uses_android_bridge_and_cutout_safe_areas(self):
        self.assertIn("viewport-fit=cover", HTML)
        self.assertIn('const ppHasAppFull = () => typeof window.AnimeHubApp?.setFullscreen === "function";', APP)
        self.assertIn("window.AnimeHubApp.setFullscreen(!!on);", APP)
        self.assertIn("window.AnimeHubApp.setFullscreen(false);", APP)
        self.assertIn("full = ppIsFull();", APP)
        self.assertIn("--sat:max(env(safe-area-inset-top,0px),var(--pp-sat,0px))", CSS)
        self.assertIn("--sal:max(env(safe-area-inset-left,0px),var(--pp-sal,0px))", CSS)
        self.assertIn("#pp .pp-top{position:absolute;z-index:2;left:0;right:0;top:0;display:flex;align-items:center;gap:6px;padding:max(10px,var(--sat))", CSS)

    def test_downloads_sheet_scroll_and_gpu_guards(self):
        # Scrolling up inside .dqs must scroll the list instead of dismissing the sheet,
        # and touch screens skip the 28 px Gaussian blur on the sheet header.
        self.assertIn('scroller: (el, t) => t?.closest?.(".dqs, .rcbody, .wnbody")', APP)
        self.assertIn("const el = t.closest(L.sel), sc = L.scroller(el, t);", APP)
        self.assertIn("sheet: true", APP)
        self.assertIn(".dq .dqh::before{filter:none;inset:0;opacity:.22}", CSS)
        self.assertIn(".dq.dqsheet .dqs{max-height:min(52vh,420px);contain:layout style paint;overflow-anchor:none}", CSS)
        self.assertIn("body.dlchip-on #work{right:112px;max-width:calc(100vw - 188px)}", CSS)
        # Background page never scrolls through an open sheet; .dqs clips horizontally; queued rows stay fixed height
        self.assertIn("html.modal-open,body.modal-open{overflow:hidden}", CSS)
        self.assertIn('document.documentElement.classList.toggle("modal-open", !!m);', APP)
        self.assertIn(".overlay[data-t=dl] .dialog{touch-action:none}", CSS)
        self.assertIn("overflow-y:auto;overflow-x:hidden;overscroll-behavior:contain", CSS)
        self.assertIn(".dq .dqr.queued{height:44px}", CSS)
        # Android sets settings.phone = True too, so file deletion must allow android (only block phone remote)
        self.assertIn('if (local && (!S.settings?.phone || S.settings?.android)) end.push(cmRow("delep"', APP)
        self.assertIn('(!S.settings?.phone || S.settings?.android) && localN ? cmRow("delsea"', APP)
        self.assertIn("const loc = (!S.settings?.phone || S.settings?.android) ? eps.filter", APP)
        # Delete sheet carries art hero, exact dry_run size, and crimson .btn.danger styling
        self.assertIn('dry_run: true', APP)
        self.assertIn('.overlay[data-t=delep] .dlh.art::after', CSS)
        self.assertIn(':is(.dl2,.match,.entry) .actions .btn.danger', CSS)


if __name__ == "__main__":
    unittest.main()
