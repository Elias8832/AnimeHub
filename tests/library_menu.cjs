/* The Library's right-click menu and its Storage page (Decision 136): which
   rows a show gets, the order you gave them, and how Storage filters and
   turns its list around. Runs the real functions; no hub, no files. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");
function block(start, end) {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  assert.ok(from >= 0 && to > from, `Cannot find production block: ${start}`);
  return source.slice(from, to);
}
const region = (k) => block(`/* @${k}:start */`, `/* @${k}:end */`);

const ep = (id, number, watched = false, o = {}) => ({ id, number, watched, position: 0, duration: 1440, ...o });
const show = (id, title, episodes, aid = null) => ({
  id, title, collection: null, poster: null, banner: null, meta: aid ? { anilist_id: aid } : {},
  seasons: [{ key: 1, season: 1, label: "Season 1", episodes }],
});

function app(data, o = {}) {
  const store = o.store || {};
  const c = vm.createContext({
    S: { data: { shows: [], stream_ready: false, ...data }, lib: { tab: "ALL", ...o.lib }, settings: o.settings || {}, ani: o.ani || null, view: "library", dl: [] },
    document: { addEventListener: () => {} }, console, setTimeout, clearTimeout,
    lsGet: (k, d) => (k in store ? store[k] : d), lsSet: (k, v) => { store[k] = v; },
    airProgress: (e) => e.progress || 0, dlJobs: () => [], dlLive: () => true, isMal: () => o.ani?.service === "mal",
    fmtBytes: (b) => b + " B", cmOther: () => "", waitNextStub: null,
    cmRow: (a, v, icon, label, key, extra = "", attrs = "") => `<button data-a="${a}" data-v="${v}" ${attrs}>${label}${extra}</button>`,
    api: async () => ({}), matchMedia: () => ({ matches: false }), $: () => ({ append: () => {}, classList: { toggle: () => {} } }),
  });
  vm.runInContext(["pure", "lists", "pl", "libmenu", "storage"].map(region).join("\n"), c);
  c.run = (js) => vm.runInContext(js, c);
  c.json = (js) => JSON.parse(c.run(`JSON.stringify(${js})`));
  c.store = store;
  return c;
}

const ALL = ["play", "open", "status", "score", "next", "fav", "list", "dl", "bell", "folder", "del", "rem"];

test("the menu starts with every row in its place and the rare ones off", () => {
  const p = app({}).json("lmPrefs()");
  assert.deepEqual(p.order, ALL);
  assert.deepEqual(p.off, ["fav", "bell", "folder", "rem"]);
  assert.equal(p.own, false);
});

test("your order and switches are kept, junk is dropped, new rows join at their place", () => {
  const saved = ["del", "del", "nonsense", ...ALL.filter((k) => !["del", "score", "rem"].includes(k))]; // saved before Score and Remove existed
  const p = app({}, { store: { libMenu: { order: saved, off: ["list", "nonsense"] } } }).json("lmPrefs()");
  assert.equal(p.order[0], "del");
  assert.deepEqual([...p.order].sort(), [...ALL].sort());
  assert.equal(p.order[p.order.indexOf("score") - 1], "status");
  assert.deepEqual(p.off, ["list", "rem"]); // Remove is off until you switch it on
  assert.equal(p.own, true);
  const broken = app({}, { store: { libMenu: { order: "x", off: 3 } } }).json("lmPrefs()");
  assert.deepEqual(broken.order, ALL);
});

test("the open menu follows your order, hides what is off and never ends up empty", () => {
  const s = show("a", "Aki", [ep("a1", 1), ep("a2", 2)]);
  const keys = (store) => {
    const c = app({ shows: [s], spine: { mode: "local", entries: [] } }, { store });
    c.L = { en: null, sh: s, mid: null, title: "Aki", ref: "sid:a", color: "" };
    return c.run("lmBody(L)").match(/data-a="\w+"/g).map((x) => x.slice(8, -1));
  };
  assert.deepEqual(keys({}), ["play", "open", "lmnext", "pladd", "lmdel"]);
  assert.deepEqual(keys({ libMenu: { order: ["del", ...ALL.filter((k) => k !== "del")], off: ["play", "folder"] } }).slice(0, 2), ["lmdel", "open"]);
  assert.deepEqual(keys({ libMenu: { order: ALL, off: ALL } }), ["open"]);
});

test("a phone on Wi-Fi gets no Delete files and no Open folder", () => {
  const s = show("a", "Aki", [ep("a1", 1)]);
  const c = app({ shows: [s], spine: { mode: "local", entries: [] } }, { settings: { phone: true }, store: { libMenu: { order: ALL, off: [] } } });
  c.L = { en: null, sh: s, mid: null, title: "Aki", ref: "sid:a", color: "" };
  const r = c.json("lmRows(L)");
  assert.equal(r.del, undefined);
  assert.equal(r.folder, undefined);
});

test("moving a row on a phone leaves the rows it can't show where they were", () => {
  const c = app({}, { settings: { phone: true } });
  assert.deepEqual(c.json("lmCan(lmPrefs())"), ["play", "open", "status", "score", "next", "fav", "list", "dl", "rem"]);
  c.run("lmMove('rem', 1)"); // up to the second place
  assert.deepEqual([...c.store.libMenu.order], ["play", "rem", "open", "status", "score", "next", "fav", "list", "bell", "folder", "del", "dl"]);
});

test("the score uses the format your account counts in", () => {
  const sc = (fmt, e) => app({ spine: { mode: "anilist", entries: [], score_format: fmt } }).json(`lmScore(${JSON.stringify(e)})`);
  assert.deepEqual(sc("POINT_10", { score: 8 }), { v: 8, max: 10, step: 1 });
  assert.deepEqual(sc("POINT_100", { score: 9, score100: 87 }), { v: 87, max: 100, step: 1 });
  assert.equal(sc("POINT_5", { score: 8, score100: 80 }).v, 4);
  assert.equal(sc("POINT_10", {}).v, 0);
  // no account: tenths, 1.5 and 1.2 too
  assert.deepEqual(app({ spine: { mode: "local", entries: [] } }).json("lmScore({ score: 1.5 })"), { v: 1.5, max: 10, step: .1 });
  assert.deepEqual([10, 9, 1.5, 0].map((v) => app({}).run(`lmScoreTxt({ v: ${v}, max: 10, step: .1 })`)), ["10", "9.0", "1.5", "–"]);
});

test("picking a status never moves the rows under the mouse", () => {
  const s = show("a", "Aki", [ep("a1", 1), ep("a2", 2)], 9);
  const en = { id: "a", media_id: 9, title: "Aki", status: "CURRENT", progress: 0, episodes: 2 };
  const c = app({ shows: [s], spine: { mode: "local", entries: [en] } });
  c.L = { en, sh: s, mid: 9, title: "Aki", ref: "aid:9", color: "" };
  const before = c.json("lmRows(L)");
  s.seasons[0].episodes.forEach((x) => { x.watched = true; }); en.status = "COMPLETED"; // the hub's answer
  c.run("L.hold = L.top");
  const after = c.json("lmRows(L)");
  assert.equal(after.play, before.play);
  assert.equal(after.next, before.next);
  assert.match(after.status, /--at:3/); // the pill is on Completed
  c.run("L.hold = null");
  assert.notEqual(c.json("lmRows(L)").play, before.play);
});

const GB = 1024 ** 3;
function storage(lib = {}) {
  const c = app({ spine: { mode: "local", entries: [] }, shows: [
    show("c", "Clannad", [ep("c1", 1, true), ep("c2", 2, true)]),
    show("a", "Aki", [ep("a1", 1, true), ep("a2", 2)]),
    show("b", "Beck", [ep("b1", 1)]),
    show("s", "Streamed", [ep("stream:9:1", 1)]),
  ] }, { lib });
  c.eps = { c1: 2 * GB, c2: 2 * GB, a1: 5 * GB, a2: 1 * GB, b1: 3 * GB };
  c.run("stData = { key: 'x', eps, total: 100, free: 10 }");
  return c;
}
const rows = (c) => c.json("stRows().map((r) => [r.s.id, r.b / 1024 ** 3, r.files.length])");

test("Storage is biggest first, and the button turns it around", () => {
  assert.deepEqual(rows(storage()), [["a", 6, 2], ["c", 4, 2], ["b", 3, 1]]);
  assert.deepEqual(rows(storage({ st: { rev: true } })).map((r) => r[0]), ["b", "c", "a"]);
  assert.deepEqual(rows(storage({ st: { sort: "name" } })).map((r) => r[0]), ["a", "b", "c"]);
  assert.deepEqual(rows(storage({ st: { sort: "name", rev: true } })).map((r) => r[0]), ["c", "b", "a"]);
  assert.equal(storage().run("stDir({ sort: 'name', rev: true })"), "Z to A");
  assert.equal(storage().run("stDir({ sort: 'size', rev: true })"), "Smallest first");
});

test("a filter only holds, counts and deletes the episodes it names", () => {
  const seen = storage({ st: { f: "seen" } }), fresh = storage({ st: { f: "new" } });
  assert.deepEqual(rows(seen), [["a", 5, 1], ["c", 4, 2]]);
  assert.deepEqual(rows(fresh), [["b", 3, 1], ["a", 1, 1]]);
  assert.deepEqual(seen.json("stRows()[0].files.map((x) => x.ep.id)"), ["a1"]);
  assert.deepEqual(seen.json("Object.values(stSum()).map((b) => b / 1024 ** 3)"), [13, 9, 4]);
});

test("airing notifications row shows a switch, reads show-page list status, and toggles cleanly", () => {
  const entries = [
    { id: 101, status: "CURRENT", airing: "RELEASING" },
    { id: 102, status: "PLANNING", airing: "NOT_YET_RELEASED" },
    { id: 103, status: "PAUSED", airing: "HIATUS" },
  ];
  const mk = (prefs = {}, lists = "watching", entry = null) => {
    const c = app({ spine: { mode: "anilist", entries }, notify_prefs: prefs }, { settings: { notify: { airing_lists: lists } } });
    if (entry) c.S.entry = entry;
    return c;
  };
  // frEntry() has media airing status ("RELEASING"), not user list status ("CURRENT"): must still see Watching as on.
  const frWatch = mk().run('notifyRow(101, { id: 101, status: "RELEASING" })');
  assert.match(frWatch, /Airing notifications/);
  assert.doesNotMatch(frWatch, /Always|Muted/);
  assert.match(frWatch, /aria-checked="true"/);
  assert.match(frWatch, /class="switch" aria-checked="true"/);
  assert.match(frWatch, /data-m="mute"/);

  // Fresh S.entry status on the show page wins over stale spine cache, and id-only lookup (A.notifypref) works.
  assert.equal(mk({}, "watching", { mid: 102, f: { status: "CURRENT" } }).run('notifyDefaultCovers({ id: 102, status: "NOT_YET_RELEASED" }, 102)'), true);
  assert.equal(mk().run("notifyDefaultCovers(null, 101)"), true);
  assert.equal(mk().run("notifyDefaultCovers(null, 102)"), false);

  // Watching + muted -> off, next click restores default.
  const muted = mk({ 101: "mute" }).run('notifyRow(101, { id: 101, status: "CURRENT" })');
  assert.match(muted, /aria-checked="false"/);
  assert.match(muted, /data-m="default"/);

  // Planning + default -> off, next click turns on; Planning + on -> on, next click restores default.
  assert.match(mk().run('notifyRow(102, { id: 102, status: "PLANNING" })'), /aria-checked="false".*data-m="on"/);
  assert.match(mk({ 102: "on" }).run('notifyRow(102, { id: 102, status: "PLANNING" })'), /aria-checked="true".*data-m="default"/);

  // Moved-list edge cases: previously forced on then moved to Watching -> clicking turns it off ("mute");
  // previously muted then moved to Paused -> clicking turns it on ("on").
  assert.match(mk({ 101: "on" }).run('notifyRow(101, { id: 101, status: "CURRENT" })'), /aria-checked="true".*data-m="mute"/);
  assert.match(mk({ 103: "mute" }).run('notifyRow(103, { id: 103, status: "PAUSED" })'), /aria-checked="false".*data-m="on"/);

  // Library menu bell row: shown for RELEASING / NOT_YET_RELEASED / HIATUS, hidden for FINISHED.
  const c = mk();
  c.L = { en: entries[2], sh: null, mid: 103, title: "Hiatus", ref: "aid:103", color: "" };
  assert.match(c.json("lmRows(L)").bell, /class="switch"/);
  c.L.en = { id: 104, status: "CURRENT", airing: "FINISHED" }; c.L.mid = 104;
  assert.equal(c.json("lmRows(L)").bell, undefined);
});

test("airing notifications only show for airing/upcoming/hiatus shows on an active list", () => {
  const mk = (entries, opts = {}) => app({ spine: { mode: opts.mode || "anilist", entries }, notify_prefs: opts.prefs || {} }, { settings: opts.settings || {} });
  const c = mk([
    { id: 1, title: "Done", status: "CURRENT", airing: "FINISHED" },
    { id: 2, title: "Cut", status: "CURRENT", airing: "CANCELLED" },
    { id: 3, title: "Live", status: "CURRENT", airing: "RELEASING" },
    { id: 4, title: "Soon", status: "PLANNING", airing: "NOT_YET_RELEASED" },
    { id: 5, title: "Pause", status: "PAUSED", airing: "HIATUS" },
    { id: 6, title: "Drop", status: "DROPPED", airing: "RELEASING" },
  ], { prefs: { "1": "on" } });
  // Finished & cancelled stay hidden even with a Watching status or leftover pref.
  assert.equal(c.run("notifyCanShow({ id: 1, status: 'FINISHED' }, 'FINISHED')"), false);
  assert.equal(c.run("notifyCanShow({ id: 2, status: 'CANCELLED' }, 'CANCELLED')"), false);
  // Airing, upcoming, and hiatus on active lists are shown.
  assert.equal(c.run("notifyCanShow({ id: 3, status: 'RELEASING' }, 'RELEASING')"), true);
  assert.equal(c.run("notifyCanShow({ id: 4, status: 'NOT_YET_RELEASED' }, 'NOT_YET_RELEASED')"), true);
  assert.equal(c.run("notifyCanShow({ id: 5, status: 'HIATUS' }, 'HIATUS')"), true);
  // Dropped or unlisted airing shows stay hidden.
  assert.equal(c.run("notifyCanShow({ id: 6, status: 'RELEASING' }, 'RELEASING')"), false);
  assert.equal(c.run("notifyCanShow({ id: 99, status: 'RELEASING' }, 'RELEASING')"), false);
  // No-account mode and paired Wi-Fi phones stay hidden; standalone Android keeps it.
  assert.equal(mk([{ id: 3, status: "CURRENT", airing: "RELEASING" }], { mode: "local" }).run("notifyCanShow({ id: 3, status: 'RELEASING' }, 'RELEASING')"), false);
  assert.equal(mk([{ id: 3, status: "CURRENT", airing: "RELEASING" }], { settings: { phone: true } }).run("notifyCanShow({ id: 3, status: 'RELEASING' }, 'RELEASING')"), false);
  assert.equal(mk([{ id: 3, status: "CURRENT", airing: "RELEASING" }], { settings: { phone: true, android: true } }).run("notifyCanShow({ id: 3, status: 'RELEASING' }, 'RELEASING')"), true);
  // Show page passes a franchise entry whose .status is media airing status, not list status:
  // notifyRow must still look up the user's real list status from spine.entries / S.entry.
  assert.match(c.run("notifyRow(3, { id: 3, status: 'RELEASING' })"), /aria-checked="true" data-m="mute".*class="switch" aria-checked="true"/);
  assert.match(c.run("notifyRow(4, { id: 4, status: 'NOT_YET_RELEASED' })"), /aria-checked="false" data-m="on".*class="switch" aria-checked="false"/);
  const wp = mk([{ id: 4, status: "PLANNING", airing: "NOT_YET_RELEASED" }], { settings: { notify: { airing_lists: "watching_planning" } } });
  assert.match(wp.run("notifyRow(4, { id: 4, status: 'NOT_YET_RELEASED' })"), /aria-checked="true" data-m="mute".*class="switch" aria-checked="true"/);
  // Live S.entry status on the show page takes precedence (e.g. just added to Planning or removed).
  c.run("S.entry = { mid: 99, svc: null, f: { status: 'PLANNING' } }");
  assert.equal(c.run("notifyCanShow({ id: 99, status: 'RELEASING' }, 'RELEASING')"), true);
  c.run("S.entry = { mid: 3, svc: null, f: { status: null } }");
  assert.equal(c.run("notifyCanShow({ id: 3, status: 'RELEASING' }, 'RELEASING')"), false);
  c.run("S.entry = null");
  // Library menu uses the same rule: finished has no bell, hiatus gets one.
  const enFin = { id: 1, title: "Done", status: "CURRENT", airing: "FINISHED", episodes: 14, progress: 6 };
  c.L = { en: enFin, sh: null, mid: 1, title: "Done", ref: "aid:1", color: "" };
  assert.equal(c.json("lmRows(L)").bell, undefined);
  const enHi = { id: 5, title: "Pause", status: "PAUSED", airing: "HIATUS", episodes: 12, progress: 3 };
  c.L = { en: enHi, sh: null, mid: 5, title: "Pause", ref: "aid:5", color: "" };
  assert.match(c.json("lmRows(L)").bell, /aria-checked="false" data-m="on".*class="switch" aria-checked="false"/);
});
