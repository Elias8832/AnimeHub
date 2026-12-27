/* Resting the mouse on an online episode asks the hub to get it ready
   (Decision 140): the real handler from app.js, on a stand-in page. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");
const from = source.indexOf("const pointRest ="), to = source.indexOf("/* Fetch the page;", from);
assert.ok(from > 0 && to > from);

function page(o = {}) {
  const p = { sent: [], timers: new Map(), n: 0, now: 1e6 };
  p.ctx = vm.createContext({
    S: { settings: o.settings || {} }, scrolling: false,
    awayDevice: () => !!o.away, playWhere: () => o.where || null,
    Date: { now: () => p.now },
    setTimeout: (f) => (p.timers.set(++p.n, f), p.n), clearTimeout: (t) => p.timers.delete(t),
    api: (url, body) => { p.sent.push([url, { ...body }]); return Promise.resolve(); },
    document: { addEventListener: (n, f) => { p[n] = f; } }, addEventListener: (n, f) => { p[n] = f; },
    $: () => o.main || null,
  });
  vm.runInContext(source.slice(from, to), p.ctx);
  p.rest = () => { const fs = [...p.timers.values()]; p.timers.clear(); fs.forEach((f) => f()); };
  p.point = (el, pointerType = "mouse") => p.pointerover({ pointerType, target: { closest: () => el } });
  return p;
}
const row = (v, a = "playep", o = {}) => ({ dataset: { a, v }, classList: { contains: (c) => c === o.cls }, matches: (s) => s === (o.focus ? ":focus" : ":hover") && o.hover !== false });

test("resting on an online episode prepares it once", () => {
  const p = page(), el = row("stream:1:2");
  p.point(el); p.point(el); p.rest();
  assert.deepEqual(p.sent, [["/api/prepare", { id: "stream:1:2", point: true }]]);
  p.point(null); p.point(row("stream:1:2", "play")); p.rest(); // the page drew it again
  assert.equal(p.sent.length, 1);
  p.now += 61000; p.point(row("stream:1:2")); p.rest();
  assert.equal(p.sent.length, 2);
});

test("sweeping across prepares only where the mouse stays", () => {
  const p = page();
  for (const n of [1, 2, 3]) p.point(row("stream:1:" + n));
  p.rest();
  assert.deepEqual(p.sent.map((x) => x[1].id), ["stream:1:3"]);
});

test("everything else asks for nothing", () => {
  const cases = [
    [{}, row("stream:1:2", "cm")], [{}, row("stream:1:2", "playep", { cls: "pick" })],
    [{}, row("stream:1:2", "playep", { hover: false })], [{}, row("stream:1:2"), "touch"],
    [{ away: true }, row("stream:1:2")], [{ where: "phone" }, row("stream:1:2")],
    [{ settings: { prepare_online: false } }, row("stream:1:2")],
  ];
  for (const [o, el, type] of cases) { const p = page(o); p.point(el, type); p.rest(); assert.deepEqual(p.sent, [], JSON.stringify([o, el.dataset, type])); }
  const p = page(); p.point(row("stream:1:2")); p.ctx.scrolling = true; p.rest();
  assert.deepEqual(p.sent, []);
});

test("an episode on disk and the keyboard's focus count too", () => {
  const p = page();
  p.point(row("abc")); p.rest();
  const el = row("stream:1:3", "playep", { focus: true });
  p.focusin({ target: { matches: (s) => s === ":focus-visible", closest: () => el } }); p.rest();
  p.focusin({ target: { matches: () => false, closest: () => row("stream:1:4") } }); p.rest(); // a mouse click's focus
  assert.deepEqual(p.sent.map((x) => x[1]), [{ id: "abc", point: true }, { id: "stream:1:3", point: true }]);
});

test("back in the window the page's Play button is ready again", () => {
  const p = page({ main: row("stream:1:5", "play") });
  p.focus(); p.focus();
  assert.deepEqual(p.sent, [["/api/prepare", { id: "stream:1:5" }]]);
  const disk = page({ main: row("abc", "play") }); disk.focus();
  const off = page({ main: row("stream:1:5", "play"), settings: { prepare_online: false } }); off.focus();
  assert.deepEqual([disk.sent, off.sent], [[], []]);
});
