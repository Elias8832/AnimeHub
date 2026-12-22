/* The pop-ups' shared rules: what you typed isn't lost on the first Esc, each
   one closes with its own "no", and a failed save in the editor is kept. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");
const cut = (from, to) => {
  const a = source.indexOf(from), b = source.indexOf(to, a);
  assert.ok(a >= 0 && b > a, `Cannot find ${from}`);
  return source.slice(a, b);
};

function guard(modal, { phone = false, rec = null, token = "" } = {}) {
  const calls = [], note = { childNodes: [], innerHTML: "", isConnected: false };
  const ctx = vm.createContext({
    S: { modal, rec }, A: { dnskip: () => calls.push("dnskip"), nxstop: () => calls.push("nxstop") },
    recDone: () => calls.push("recDone"), closeModal: () => calls.push("close"), plDlgRead() {}, edLost: null,
    isPhone: () => phone, fxOn: () => false, setSay: (t) => calls.push("say: " + t), setTimeout() {},
    $: (s) => (s === "#modal .actions .note2" ? note : s === "#tok" ? { value: token } : null),
  });
  vm.runInContext(cut("const modalDraft =", "function closeModal()") + ";this.dismiss=modalDismiss;", ctx);
  return { dismiss: ctx.dismiss, calls, note };
}

test("a score you picked needs a second Esc", () => {
  const g = guard({ t: "done", touched: true });
  g.dismiss(true);
  assert.deepEqual(g.calls, ["say: Not saved yet. Esc again to close anyway."]);
  g.dismiss(true);
  assert.equal(g.calls.at(-1), "dnskip");
});

test("nothing touched closes at once, each with its own no", () => {
  for (const [t, want] of [["done", "dnskip"], ["rec", "recDone"], ["nxt", "nxstop"], ["tip", "close"], ["pin", "close"]]) {
    const g = guard({ t });
    g.dismiss();
    assert.deepEqual(g.calls, [want], t);
  }
});

test("a pasted token and matched subtitles are asked about; phones close as before", () => {
  const tok = guard({ t: "ani" }, { token: "abc" });
  tok.dismiss();
  assert.match(tok.calls[0], /Click again/);
  const subs = guard({ t: "subs", batch: { items: [] } });
  subs.dismiss(true);
  assert.match(subs.calls[0], /Not saved yet/);
  const phone = guard({ t: "done", touched: true }, { phone: true });
  phone.dismiss();
  assert.deepEqual(phone.calls, ["dnskip"]);
});

test("a failed save stays with the editor; newer picks take it along", () => {
  const said = [], ctx = vm.createContext({ isPhone: () => false, $: () => ({}), edSay: (st, t) => said.push(st + " " + t), entryPend: null, edLost: null });
  vm.runInContext(cut("function edKeep(", "/* Date fields") + ";this.keep=edKeep;", ctx);
  const job = { mid: 1, patch: { score: 8, progress: 3 }, fav: true };
  assert.equal(ctx.keep(job, "offline"), true);
  assert.equal(ctx.edLost, job);
  assert.deepEqual(said, ["err offline"]);
  ctx.entryPend = { mid: 1, patch: { score: 9 }, fav: undefined };
  assert.equal(ctx.keep(job, "offline"), true);
  assert.equal(JSON.stringify(ctx.entryPend), JSON.stringify({ mid: 1, patch: { score: 9, progress: 3 }, fav: true })); // the newer score wins
  assert.equal(said.length, 1);
});
