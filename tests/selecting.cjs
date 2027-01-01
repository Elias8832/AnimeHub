/* Selecting episodes on the PC (Decision 158): what the line above the grid says and offers, and what "All",
   "Unwatched", a range and a drag pick. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");
const cut = (a, b) => { const i = source.indexOf(a), j = source.indexOf(b, i); assert.ok(i >= 0 && j > i, a); return source.slice(i, j); };

function page({ slots, stream = true, settings = {} }) {
  const entry = { id: 1, slots, aired: slots.length, online: { available: true } };
  const on = {}, row = { querySelectorAll: () => [], children: slots.map(() => ({ matches: () => true })), clientWidth: 1448, style: { setProperty: (k, v) => { row[k] = v; } } };
  const ctx = vm.createContext({
    S: { view: "fr", sel: null, data: { stream_ready: stream }, settings }, frSelKey: () => "fr:1", frEntry: () => entry, showById: () => null,
    playableSlot: (e, x) => !!x.local || (!!x.online && stream), slotDone: (e, x) => !!x.watched, slotSeen: () => false,
    resumable: (x) => x.position > 0, dlWhere: () => "pc-itself", dlJob: () => null, esc: (x) => String(x), ico: (n) => `<${n}>`,
    zoomGet: () => 100, innerWidth: 1536, innerHeight: 960, isPhone: () => false, $: (q) => (q.endsWith(".strip") ? row : { offsetHeight: 56, getBoundingClientRect: () => ({ bottom: 124 }) }), CSS: { escape: (x) => x },
    on, frames: [], rowDragged: 0, requestAnimationFrame: (f) => ctx.frames.push(f), getSelection: () => null,
    document: { body: { classList: { add() {}, remove() {} } }, addEventListener: (n, f) => { on[n] = f; } }, addEventListener() {}, pagePatch() {}, paints: 0,
  });
  vm.runInContext(`${cut("/* Multi-select (S.sel", "function paintSel()")}\nfunction paintSel() { paints++; }\n${cut("/* @detail:end */", "/* ---------- online episodes")}
    const A = { ${cut("  selall: () => {", "  selmark: (v, t)")} };
    this.api = { selToggle, selFacts, selRange, selHeadHTML, selFit, selq: A.selq, selall: A.selall, picked: () => [...S.sel.ids].sort().join(" "), on, drag: (from, ...to) => { selUi = {}; selPaint = () => {}; const at = (id) => ({ closest: (q) => (q === "button" ? null : { dataset: { v: id } }) }), e = (id, x) => ({ pointerType: "mouse", pointerId: 1, button: 0, buttons: 1, clientX: x, clientY: 300, target: at(id) }); on.pointerdown(e(from, 0)); to.forEach((id, i) => { document.elementFromPoint = () => at(id); on.pointermove(e(id, 200 * (i + 1))); frames.splice(0).forEach((f) => f()); }); on.pointerup(e(from, 0)); }, start: () => { S.sel = { show: "fr:1", ids: new Set(), anchor: null }; } };`, ctx);
  return { ctx, row, ...ctx.api, head: () => ctx.api.selHeadHTML(ctx.api.selFacts()) };
}
const ep = (number, o = {}) => ({ id: "e" + number, number, position: 0, watched: false, local: { id: "f" + number }, ...o });
const button = (html, want) => html.match(new RegExp(`<button[^>]*${want}[^>]*>`))?.[0];

test("the picked episodes are named in runs", () => {
  const { selRange } = page({ slots: [] });
  assert.equal(selRange([3]), "Episode 3");
  assert.equal(selRange([6, 3, 4, 9, 5]), "Episodes 3–6, 9");
  assert.equal(selRange([1, 3, 5, 7, 9, 11]), "Episodes 1, 3, 5, 7, 9…");
  assert.equal(selRange([]), "");
});

test("the white button is the one that fits what you picked", () => {
  const p = page({ slots: [ep(1, { watched: true }), ep(2, { watched: true }), ep(3)] });
  p.start();
  assert.match(button(p.head(), 'data-w="true"'), /disabled/);
  assert.match(button(p.head(), 'data-w="false"'), /disabled/);
  p.selToggle("e1"); // seen: only the way back makes sense
  assert.match(button(p.head(), 'data-w="true"'), /disabled/);
  assert.match(button(p.head(), 'data-w="false"'), / hot"/);
  p.selToggle("e3"); // one of them is new: marking comes first, going back still works
  assert.match(button(p.head(), 'data-w="true"'), / hot"/);
  assert.doesNotMatch(button(p.head(), 'data-w="false"'), /hot|disabled/);
});

test("Download and Delete say a number only when it isn't all you picked", () => {
  const p = page({ slots: [ep(1), ep(2), ep(3, { local: null, online: { id: "o3" } })] });
  p.start(); p.selToggle("e1"); p.selToggle("e2");
  assert.match(p.head(), /<span>Delete<\/span>/);
  assert.match(button(p.head(), 'data-a="seldl"'), /disabled/);
  p.selToggle("e3");
  assert.match(p.head(), /<span>Delete 2<\/span>/);
  assert.match(p.head(), /<span>Download 1<\/span>/);
});

test("nothing to download or no right to delete: no such button", () => {
  assert.doesNotMatch((() => { const p = page({ slots: [ep(1), ep(2)] }); p.start(); return p.head(); })(), /seldl/);
  assert.doesNotMatch((() => { const p = page({ slots: [ep(1)], settings: { phone: true } }); p.start(); return p.head(); })(), /seldel/);
});

test("All, Unwatched and a range reach what can be played, and let go on a second click", () => {
  const p = page({ stream: false, slots: [ep(1, { watched: true }), ep(2), ep(3, { local: null }), ep(4, { watched: true, position: 90 }), ep(5)] });
  p.start(); p.selq("all"); assert.equal(p.picked(), "e1 e2 e4 e5");
  p.selq("all"); assert.equal(p.picked(), "");
  p.selq("un"); assert.equal(p.picked(), "e2 e4 e5"); // stopped halfway through a rewatch: its tile isn't ticked
  p.selq("all"); p.selq("un"); assert.equal(p.picked(), "e2 e4 e5"); // one replaces the other
  p.start(); p.selToggle("e5"); p.selToggle("e2", true); assert.equal(p.picked(), "e2 e4 e5");
});

test("a drag picks what it passes; across picked ones it lets them go", () => {
  const p = page({ slots: [1, 2, 3, 4, 5, 6].map((n) => ep(n)) });
  p.start(); p.selToggle("e2"); p.drag("e2", "e3", "e5"); assert.equal(p.picked(), "e2 e3 e4 e5"); // the one it starts on stays
  p.drag("e2", "e4"); assert.equal(p.picked(), "e5"); // across picked ones, also when the hand is quick
  p.drag("e5", "e6", "e5", "e4"); assert.equal(p.picked(), "e4 e5"); // back at the start, then the other way
  p.drag("e5", "e4", "e1"); assert.equal(p.picked(), ""); // it goes on letting go past them
  p.drag("e1", "e3"); p.drag("e6", "e2"); assert.equal(p.picked(), "e1 e2 e3 e4 e5 e6"); // from a new one it always picks
  p.drag("e3", "e3"); assert.equal(p.picked(), "e1 e2 e4 e5 e6"); // a click with an unsteady hand
});

test("a season fits the window in as few columns as it can", () => {
  const cols = (n, h) => { const p = page({ slots: Array.from({ length: n }, (_, i) => ep(i + 1)) }); if (h) p.ctx.innerHeight = h; p.selFit(p.row); return p.row["--slc"]; };
  assert.equal(cols(3), 5); // never bigger than in the row
  assert.equal(cols(28), 7);
  assert.equal(cols(148), 8); // too many for one screen: as small as still readable, then it scrolls
});
