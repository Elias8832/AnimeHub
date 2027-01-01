/* Rows that scroll sideways on the PC, and Settings opening (TODO 348, Decision 144): the row's code from web/app.js runs here
   with a clock and a row made by hand. */
const test = require("node:test"), assert = require("node:assert/strict"), fs = require("node:fs"), path = require("node:path");
const app = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8").replace(/\r\n/g, "\n");
const css = fs.readFileSync(path.join(__dirname, "../web/style.css"), "utf8").replace(/\r\n/g, "\n");
const cut = (a, b) => { const i = app.indexOf(a), j = app.indexOf(b, i); assert.ok(i >= 0 && j > i, a); return app.slice(i, j); };
const ROWS = cut("/* Rows that scroll sideways, on the PC", "/* Edge fades + arrow state") + cut("function homePage(", "/* The summary at the top");

/* Tiles 200 wide, 220 apart, in a row that shows 1000. */
function setup({ phone = false, still = false, zoom = 100, tiles = 20 } = {}) {
  const on = {}, w = { now: 10000, frames: [], on };
  const cls = () => { const c = new Set(); return { add: (...a) => a.forEach((x) => c.add(x)), remove: (...a) => a.forEach((x) => c.delete(x)), contains: (x) => c.has(x), size: () => c.size }; };
  const st = { isConnected: true, clientWidth: 1000, scrollWidth: tiles * 220 - 20, classList: cls(), slides: [], setPointerCapture() {}, _x: 0,
    children: Array.from({ length: tiles }, (_, i) => ({ offsetLeft: 6 + i * 220, offsetWidth: 200, classList: cls() })),
    get scrollLeft() { return this._x; }, set scrollLeft(x) { this._x = Math.max(0, Math.min(this.scrollWidth - this.clientWidth, x)); },
    scrollTo(o) { this.slides.push(o); if (o.behavior !== "smooth") this.scrollLeft = o.left; } };
  st.closest = (q) => (q.includes(".strip") ? st : null);
  const doc = { addEventListener: (t, f) => (on[t] = f) };
  const f = new Function("document", "selUi", "isPhone", "zoomGet", "reduceMotion", "getSelection", "performance", "requestAnimationFrame", "cancelAnimationFrame", "Date",
    ROWS + "\nreturn { rowPage, rowStep, rowRest, rowTo, rowStop, rowAt, homePage };");
  Object.assign(w, f(doc, null, () => phone, () => zoom, () => still, () => null, { now: () => w.now }, (g) => w.frames.push(g), () => { w.frames = []; }, { now: () => w.now }), { st });
  w.run = (ms) => { for (const end = w.now + ms; w.now < end;) { w.now += 4; const q = w.frames; w.frames = []; q.forEach((g) => g(w.now)); } };
  w.wheel = (o) => { const e = { target: st, deltaX: 0, deltaY: 0, deltaMode: 0, stopped: false, preventDefault() { this.stopped = true; }, ...o }; on.wheel(e); return e.stopped; };
  w.notch = (d = 1) => w.wheel({ deltaX: 100 * d, wheelDeltaX: -120 * d });
  w.mouse = (t, x, y = 50, o = {}) => on["pointer" + t]({ target: st, pointerType: "mouse", pointerId: 1, button: 0, buttons: t === "up" ? 0 : 1, clientX: x, clientY: y, ...o });
  w.drag = (dx, ms, hold = 0) => { w.mouse("down", 800); w.mouse("move", 800 + Math.sign(dx) * 6); for (let i = 1; i <= 10; i++) { w.now += ms / 10; w.mouse("move", 800 + Math.sign(dx) * 6 + (dx * i) / 10); } w.now += hold; w.mouse("up", 800); };
  w.click = () => { const e = { gone: false, preventDefault() {}, stopPropagation() { this.gone = true; } }; on.click(e); return e.gone; };
  return w;
}

test("a sideways notch is one tile, and quick ones add up", () => {
  for (const n of [1, 3, 5]) {
    const w = setup();
    for (let i = 0; i < n; i++) { assert.equal(w.notch(), true); w.run(40); }
    w.run(1500);
    assert.equal(w.st.scrollLeft, n * 220);
    assert.equal(w.st.classList.size(), 0, "nothing of the move is left on the row");
  }
  const w = setup(); w.st.scrollLeft = 440; w.notch(-1); w.run(1500); assert.equal(w.st.scrollLeft, 220);
});
test("Shift and the wheel move the row, the plain wheel and Ctrl leave it", () => {
  const w = setup();
  assert.equal(w.wheel({ deltaY: 100, wheelDeltaY: -120 }), false);
  assert.equal(w.wheel({ deltaY: 100, wheelDeltaY: -120, shiftKey: true, ctrlKey: true }), false);
  w.run(500); assert.equal(w.st.scrollLeft, 0);
  assert.equal(w.wheel({ deltaY: 100, wheelDeltaY: -120, shiftKey: true }), true);
  w.run(1500); assert.equal(w.st.scrollLeft, 220);
});
test("a touchpad stays the browser's own, also when a step looks like a notch", () => {
  const w = setup();
  assert.equal(w.wheel({ deltaX: 9, wheelDeltaX: -27 }), false);
  w.now += 50; assert.equal(w.notch(), false);
  w.now += 400; assert.equal(w.notch(), true);
});
test("the arrows slide most of a row on, onto a tile, and quick clicks add up", () => {
  const w = setup();
  w.rowPage(w.st, 1); assert.deepEqual(w.st.slides.pop(), { left: 880, behavior: "smooth" });
  w.st.scrollLeft = 60; w.rowPage(w.st, 1); assert.equal(w.st.slides.pop().left, 1760, "from where the first is going");
  w.st.scrollLeft = 1760; w.st.onscrollend(); w.rowPage(w.st, -1); assert.equal(w.st.slides.pop().left, 880);
  w.st.onscrollend(); w.st.scrollLeft = 1e6; const n = w.st.slides.length;
  w.rowPage(w.st, 1); assert.equal(w.st.slides.length, n, "at the end there is nowhere to go");
  w.st.scrollLeft = 3300; w.rowPage(w.st, 1); assert.equal(w.st.slides.pop().left, w.st.scrollWidth - 1000, "the last page ends at the row's end");
  const s = setup({ still: true }); s.rowPage(s.st, 1); assert.equal(s.st.slides.pop().behavior, "instant");
});
test("Home's arrows turn whole pages", () => {
  const w = setup();
  w.homePage(w.st, 1); assert.equal(w.st.slides.pop().left, 880);
  w.homePage(w.st, 1); assert.equal(w.st.slides.pop().left, 1760);
});
test("a slow drag rests on a tile, a third of the way is enough", () => {
  let w = setup(); w.drag(-80, 400, 200); w.run(1500); assert.equal(w.st.scrollLeft, 220);
  w = setup(); w.drag(-30, 400, 200); w.run(1500); assert.equal(w.st.scrollLeft, 0);
  w = setup({ zoom: 200 }); w.drag(-440, 900, 200); assert.equal(w.st.scrollLeft, 220, "zoomed, it stays under the hand");
});
test("a flick takes the next tile, a throw runs on", () => {
  let w = setup(); w.drag(-50, 60); w.run(2500); assert.equal(w.st.scrollLeft, 220);
  w = setup(); w.drag(-300, 120); w.run(3000); assert.ok(w.st.scrollLeft >= 880, String(w.st.scrollLeft)); assert.equal(w.st.scrollLeft % 220, 0);
  w = setup(); w.drag(300, 120); w.run(3000); assert.equal(w.st.scrollLeft, 0);
});
test("the click that ends a drag opens nothing, any other click does", () => {
  const w = setup();
  w.mouse("down", 800); w.mouse("up", 800); assert.equal(w.click(), false);
  w.mouse("down", 800); w.mouse("move", 803); w.mouse("up", 803); assert.equal(w.click(), false);
  w.drag(-200, 300); assert.equal(w.click(), true); assert.equal(w.click(), false);
  w.run(2000); w.drag(-200, 300); w.now += 400; assert.equal(w.click(), false);
});
test("a hand on a moving row stops it", () => {
  let w = setup(); w.rowTo(w.st, 2200); w.run(60); w.mouse("down", 800); const x = w.st.scrollLeft; w.run(300); assert.equal(w.st.scrollLeft, x);
  w.mouse("up", 800); assert.equal(w.click(), true); w.run(1500); assert.equal(w.st.scrollLeft % 220, 0);
  w = setup(); w.rowPage(w.st, 1); w.st.scrollLeft = 300; w.mouse("down", 800); assert.deepEqual(w.st.slides.pop(), { left: 300, behavior: "instant" }, "an arrow's slide too");
  w.mouse("up", 800); assert.equal(w.click(), true); w.run(1500); assert.equal(w.st.scrollLeft, 220);
});
test("a finger, the phone and a row that fits are left alone", () => {
  let w = setup(); w.mouse("down", 800, 50, { pointerType: "touch" }); w.mouse("move", 600, 50, { pointerType: "touch" }); assert.equal(w.st.scrollLeft, 0);
  w = setup(); w.mouse("down", 800); w.mouse("move", 802, 90); w.mouse("move", 600, 90); assert.equal(w.st.scrollLeft, 0, "up or down isn't a drag of the row");
  assert.equal(setup({ phone: true }).notch(), false);
  assert.equal(setup({ tiles: 3 }).notch(), false);
});
test("nothing snaps a row back under a mouse or touchpad", () => {
  assert.match(css, /@media not \(pointer:coarse\)\{#app \.strip\{scroll-snap-type:none\}\}/);
});

/* Settings. */
const FLIP = cut("let setFlipT = 0;", "const viewKey = ");
function flip({ from, to, fresh = true, quiet = false, fx = true, touch = false }) {
  const cl = new Set(), node = (n) => ({ n, classList: { contains: () => false }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 100, height: 100, bottom: 50 }), animate: () => ({ finished: { then() {} } }), style: {}, querySelector: () => null });
  const el = { _view: from, childNodes: [node("page")], matches: () => cl.has("setopen") || cl.has("setclose"), classList: { add: (...a) => a.forEach((x) => cl.add(x)), remove: (...a) => a.forEach((x) => cl.delete(x)) },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000 }), querySelector: () => null, querySelectorAll: () => [], append: (g) => (el.ghost = g) };
  const doc = { createElement: () => ({ style: {}, kids: [], setAttribute() {}, append(...k) { this.kids.push(...k); }, animate: () => ({ finished: { then() {} } }), querySelector: () => null }) };
  let left = null;
  const run = new Function("S", "$", "$$", "document", "fxOn", "mq", "zoomGet", "setTimeout", "clearTimeout", "EZ", FLIP + "\nreturn setFlip;")(
    { view: to, navQuiet: quiet }, (q) => (q === "#app" ? el : null), () => [], doc, () => fx, () => touch, () => 100, (f) => (left = f, 1), () => {}, "");
  return { back: run(el, fresh), cl, el, end: () => left() };
}
test("Settings opens and closes as one move, and nothing of it stays", () => {
  const a = flip({ from: "home|", to: "settings" });
  assert.deepEqual([...a.cl], ["setopen"]); a.back(); assert.equal(a.el.ghost.className, "fxo setgh"); assert.equal(a.el.ghost.inert, true);
  a.end(); assert.equal(a.cl.size, 0);
  assert.deepEqual([...flip({ from: "settings|", to: "home" }).cl], ["setclose"]);
});
test("no Settings move for other pages, updates, a quiet change, Fast mode or touch", () => {
  for (const o of [{ from: "home|", to: "library" }, { from: "settings|", to: "settings" }, { from: undefined, to: "settings" }, ...[{ fresh: false }, { quiet: true }, { fx: false }, { touch: true }].map((x) => ({ from: "home|", to: "settings", ...x }))]) {
    const r = flip(o); assert.equal(r.back, null, JSON.stringify(o)); assert.equal(r.cl.size, 0);
  }
});
