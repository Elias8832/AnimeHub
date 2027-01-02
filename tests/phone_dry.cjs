/* The phone player's ring while the picture stands still (TODO 377): after a
   moment without loaded video or a jump's picture, never for a pause, an end
   or a stream that was given up. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8").replace(/\r\n/g, "\n"); // a Windows checkout has CRLF
const from = source.indexOf("function ppDry()"), code = source.slice(from, source.indexOf("\n}\n", from) + 3);

function player(state) {
  const classes = new Set(), timers = new Map();
  let n = 0;
  const v = { paused: false, ended: false, error: null, seeking: false, readyState: 4, networkState: 2, ...state };
  const ctx = vm.createContext({
    PP: {}, ppVideo: () => v, $: () => ({ classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) } }),
    setTimeout: (fn) => (timers.set(++n, fn), n), clearTimeout: (id) => timers.delete(id),
  });
  vm.runInContext(code, ctx);
  return { v, event: () => vm.runInContext("ppDry()", ctx), wait: () => { for (const [id, fn] of timers) { timers.delete(id); fn(); } }, on: () => classes.has("dry") };
}

test("the ring comes after a moment and goes when the picture moves", () => {
  const p = player({ readyState: 2 });
  p.event();
  assert.equal(p.on(), false);
  p.event(); p.wait();
  assert.equal(p.on(), true);
  p.v.readyState = 4; p.event();
  assert.equal(p.on(), false);
  p.v.readyState = 2; p.event(); p.wait();
  assert.equal(p.on(), true, "a second stall shows it again");
});

test("a short gap shows nothing", () => {
  const p = player({ readyState: 2 });
  p.event(); p.v.readyState = 3; p.event(); p.wait();
  assert.equal(p.on(), false);
});

test("a jump waits for its picture, paused too", () => {
  const p = player({ paused: true, seeking: true, readyState: 1 });
  p.event(); p.wait();
  assert.equal(p.on(), true);
});

test("a pause, the end, an error and a given-up stream are no stall", () => {
  for (const state of [{ paused: true }, { ended: true }, { error: {} }, { networkState: 0 }]) {
    const p = player({ readyState: 1, ...state });
    p.event(); p.wait();
    assert.equal(p.on(), false, JSON.stringify(state));
  }
});
