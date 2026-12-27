/* Back from a show returns to the Library list you picked on the phone (its list menu is a layer). */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");
const cut = (a, b) => { const i = source.indexOf(a), j = source.indexOf(b, i); assert.ok(i >= 0 && j > i, a); return source.slice(i, j); };
const go = cut("function nav(view, fn, quiet) {", "function openShow(");
const layers = cut("const OV = [];", "function ovDrop(");
const hist = cut("let navSeeded = false;", "/* ---------- boot ---------- */");

function page() {
  let popped = null;
  const stack = [{}];
  let at = 0;
  const history = {
    get state() { return stack[at]; },
    pushState(s) { stack.length = at + 1; stack.push(s); at++; },
    replaceState(s) { stack[at] = s; },
    back() { if (at > 0) { at--; popped({ state: stack[at] }); } },
  };
  const S = { view: "library", lib: { tab: "ALL", pl: null }, data: { playlists: [] } };
  const ctx = vm.createContext({
    S, history, location: { pathname: "/", search: "", href: "/" }, scrollY: 0, VIEWS: ["home", "library", "history", "stats", "settings", "week"],
    addEventListener: (name, fn) => { if (name === "popstate") popped = fn; },
    setTimeout: (fn) => fn(), $: () => ({ classList: { remove() {}, add() {} } }),
    render() {}, clearSearch() {}, saveLib() {}, scrollTo(x, y) { ctx.scrollY = y; }, plCurrent: () => null, plSlide() {}, frKnown() {}, frLoad() {}, backLand() {}, unstyle() {},
    backs: new Map(), frOpenTok: 0, backSwiped: false,
    TAB_AT: { home: 0, library: 1, browse: 2 }, tabScroll: {}, libAt: () => S.lib.tab, backSave() {}, isPhone: () => false, dip: (f) => f(), tabSlide() {}, calmIn() {}, fIdx: 0,
  });
  vm.runInContext(`${layers}\n${hist}\n${go}\nthis.api = { ovOpen, ovClosed, navKeep, pushNav, nav };`, ctx);
  return { S, history, ctx, ...ctx.api };
}

test("a list picked in the phone's list menu is where back from a show lands", () => {
  const p = page();
  p.ovOpen("cm", () => {});                       // the list menu opens
  p.S.lib.tab = "PLANNING"; p.navKeep();          // Planning picked (A.tab)
  p.ovClosed("cm");                               // the menu closes: its entry comes off
  p.S.view = "show"; p.pushNav();                 // a show opens
  p.history.back();                               // back
  assert.equal(p.S.view, "library");
  assert.equal(p.S.lib.tab, "PLANNING");
});

/* TODO 348: Related, further down a show's page, opens another show; back landed at the top. */
test("back lands where you were on every page", () => {
  for (const from of ["home", "fr", "show", "settings", "week"]) {
    const p = page();
    p.S.view = from; p.S.fr = { eid: 1 }; p.S.showId = "a"; p.pushNav();
    p.ctx.scrollY = 1676;                          // down the page
    p.nav("fr", () => { p.S.fr = { eid: 2 }; });   // another show opens, at its top
    assert.equal(p.ctx.scrollY, 0);
    p.history.back();
    assert.equal(p.S.view, from);
    if (from === "fr") assert.equal(p.S.fr.eid, 1);
    assert.equal(p.ctx.scrollY, 1676, from);
  }
});

test("a show opened from search goes back to where the page under it was", () => {
  const p = page();
  p.S.view = "fr"; p.S.fr = { eid: 1 }; p.pushNav();
  p.ctx.scrollY = 1200;
  p.ovOpen("sr", () => {});                        // search opens over the page
  p.nav("fr", () => { p.S.fr = { eid: 2 }; });     // a result opens
  p.history.back();
  assert.equal(p.S.fr.eid, 1);
  assert.equal(p.ctx.scrollY, 1200);
});
