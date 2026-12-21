/* Installed Upscayl (or mpv) from the tour's "Get …" link, outside the hub: the tools
   page asks the hub again and turns "Optional" into "Found" without leaving the page. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const src = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");
const from = src.indexOf("const toolSig"), to = src.indexOf('addEventListener("focus", () => toolsRecheck(false));');
assert.ok(from >= 0 && to > from, "toolsRecheck block not found");

function page(S, answer) {
  const ctx = { S, document: { hidden: false }, painted: 0, rendered: 0, loads: 0 };
  ctx.paintModal = () => ctx.painted++;
  ctx.render = () => ctx.rendered++;
  ctx.loadSettings = async () => { ctx.loads++; ctx.S.settings = ctx.answer; return ctx.answer; };
  ctx.answer = answer;
  vm.createContext(ctx);
  vm.runInContext(src.slice(from, to) + "; this.toolsRecheck = toolsRecheck;", ctx);
  return ctx;
}
const missing = { tools: { mpv: "/m", upscayl: null } }, found = { tools: { mpv: "/m", upscayl: "C:/Upscayl" } };

test("the tour's tools page flips to Found once Upscayl is installed", async () => {
  const p = page({ modal: { t: "tour" }, tour: { step: 3 }, settings: missing }, missing);
  await p.toolsRecheck(true);
  assert.equal(p.loads, 1);
  assert.equal(p.painted, 0, "nothing new: no repaint");
  p.answer = found;
  await p.toolsRecheck(true);
  assert.equal(p.painted, 1);
  await p.toolsRecheck(true);
  assert.equal(p.loads, 2, "everything found: stops asking");
});

test("other pages don't ask; Settings asks only when the window is back", async () => {
  const p = page({ modal: { t: "tour" }, tour: { step: 2 }, settings: missing }, found);
  await p.toolsRecheck(true);
  assert.equal(p.loads, 0);
  p.S = { view: "settings", settings: missing };
  await p.toolsRecheck(true);
  assert.equal(p.loads, 0, "no polling on Settings");
  await p.toolsRecheck(false);
  assert.equal(p.loads, 1);
  assert.equal(p.rendered, 1);
  p.S = { modal: { t: "tour" }, tour: { step: 3 }, settings: { ...missing, android: true } };
  await p.toolsRecheck(false);
  assert.equal(p.loads, 1, "the Android app has no PC tools page");
});
