/* The PC's search window (TODO 342): what the shelf shows and in which order. */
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
/* q: what's typed; shows: the library; al: AniList's hits [title, slips, popularity, id, stub]; recent: stored search history. */
function shelf(q, { shows = [], al = [], recent = [], alresq = q.toLowerCase(), more = false, sets = [["Rescan", "library", "rescan scan refresh"]] } = {}) {
  const ls = { srShows: recent };
  const ctx = vm.createContext({
    ls, S: { q, alq: q, alresq, data: { shows }, alres: al.map(([t, slips, popularity, id, stub], i) => ({ id: id || 900 + i, title: { english: t }, slips, popularity, stub, coverImage: { extraLarge: t + ".jpg" } })), alMore: more }, sets,
    esc: (x) => String(x).replace(/"/g, "&quot;"), ico: (n) => `[${n}]`, fmtName: (x) => x, setTabName: (x) => x, setTabOf: (x) => x, poster: (t, u) => `<img src="${u}">`, hl: (t) => t,
    lsGet: (k, d) => ls[k] ?? d, lsSet: (k, v) => { ls[k] = v; }, showById: (id) => shows.find((x) => x.id === id) || null,
    alSearchable: () => true, aniMode: () => false, srEntry: () => null, spineOf: () => null, pickTarget: () => null, epWatched: () => 0, epTotal: () => 12,
    candLabel: (x) => x.title.english, playBtnOf: () => null, setIco: () => "sliders",
    COMMANDS: [["Go to Home", "home start", null, "1", "home"], ["Open settings", "settings options", null, ",", "sliders"], ["Rescan library", "rescan scan refresh", null, "", "refresh"], ["Show keys", "keys", null, "?"]],
  });
  vm.runInContext(`${block("const srRank = ", "\n")}
    ${block("function typoEdits(", "/* The Android app's Phone section")}
    var srSets = (ql, n) => sets.filter((x) => srFuzzy(x.join(" "), ql) !== null);
    ${block("const srLocal = ", "/* The PC's search")}
    ${block("/* @srpc:start */", "/* @srpc:end */")}
    ${block("/* @srhist:start */", "/* @srhist:end */")}
    ${block("/* @srtouch:start */", "/* @srtouch:end */")}
    this.api = { srGroups, srShort, srCard, srText };`, ctx);
  return ctx.api;
}
const names = (gs) => [...gs].map((g) => [g.k, ...g.items.map((x) => x.t)]); // plain arrays: the vm has its own
const lib = (id, title, mid) => ({ id, title, poster: id + ".jpg", meta: { anilist_id: mid } });

test("a typo in your own show's name: your show first, then AniList's", () => {
  const gs = shelf("bocci the rock", { shows: [lib("b", "BOCCHI THE ROCK!", 1)], al: [["BOCCHI THE ROCK!", 1, 278838, 1], ["Bocchi the Rock! 2nd Season", 1, 44768], ["BOCCHI THE ROCK! Recap Part 1", 1, 26828]] }).srGroups();
  assert.deepEqual(names(gs), [["lib", "BOCCHI THE ROCK!"], ["al", "Bocchi the Rock! 2nd Season", "BOCCHI THE ROCK! Recap Part 1"]]);
});

test("a name the library doesn't know still finds your own show", () => {
  const gs = shelf("aot", { shows: [lib("t", "Attack on Titan", 5)], al: [["Attack on Titan", -1, 1092744, 5], ["Attack on Titan Season 2", 0, 757675]] }).srGroups();
  assert.deepEqual(names(gs), [["lib", "Attack on Titan"], ["al", "Attack on Titan Season 2"]]);
});

test("a typo guess doesn't stand beside what really matched", () => {
  const gs = shelf("kimetsu", { shows: [lib("k", "Kizumonogatari I - Tekketsu", 7)], al: [["Kimetsu no Yaiba Movie 3", 0, 15098], ["Demon Slayer: Kimetsu no Yaiba", 0, 1026637]] }).srGroups();
  assert.deepEqual(names(gs), [["al", "Demon Slayer: Kimetsu no Yaiba", "Kimetsu no Yaiba Movie 3"]], "and the better-known show leads");
});

test("the last search's hits don't count as matches of the new words", () => {
  const al = [["Solo Leveling", 0, 900000]];
  assert.equal(shelf("rescan", { al, alresq: "one" }).srGroups()[0].k, "cmd");
  assert.deepEqual(names(shelf("one", { al: [["ONE PIECE", 0, 5], ["One-Punch Man", 0, 6], ["One Outs", 0, 1], ...al] }).srGroups())[0], ["al", "One-Punch Man", "ONE PIECE", "One Outs"], "three titles hold the word: no others");
});

test("a command leads, and AniList's guesses stay out", () => {
  assert.deepEqual(names(shelf("rescan", { al: [["Flame of Recca", 2, 13890]] }).srGroups()), [["cmd", "Rescan library"], ["set", "Rescan"]]);
});

test("before typing: recent shows you can remove, and the commands the bar doesn't have", () => {
  const api = shelf("", { shows: [lib("f", "Frieren", 2)], recent: [{ k: "s:f" }, { k: "s:gone" }, { k: "a:2", t: 'Say "hi"', p: "two.jpg" }] }), gs = api.srGroups();
  assert.deepEqual(names(gs), [["rec", "Frieren", 'Say "hi"'], ["cmd", "Rescan library", "Show keys"]]);
  assert.match(api.srCard(gs[0].items[0], 0), /class="mi pc"[^>]*data-a="srshow" data-v="s:f"/);
  assert.match(api.srCard(gs[0].items[1], 1), /data-a="srforget" data-v="a:2"/);
});

test("long names that start the same show what's different", () => {
  const short = (...t) => [...shelf("").srShort(t.map((x) => ({ t: x })))];
  assert.deepEqual(short("BOCCHI THE ROCK!", "Bocchi the Rock! 2nd Season", "BOCCHI THE ROCK! Recap Part 1", "BOCCHI THE ROCK! Recap Part 2"), ["BOCCHI THE ROCK!", "… 2nd Season", "… Recap Part 1", "… Recap Part 2"]);
  assert.deepEqual(short("Demon Slayer -Kimetsu no Yaiba- The Movie: Mugen Train", "Demon Slayer: Kimetsu no Yaiba", "Demon Slayer: Kimetsu no Yaiba Swordsmith Village Arc")[1], "Demon Slayer: Kimetsu no Yaiba", "the series' own name stays whole");
  assert.deepEqual(short("The Perfect Insider", "The Too-Perfect Saint: Tossed Aside by My Fiancé"), ["The Perfect Insider", "The Too-Perfect Saint: Tossed Aside by My Fiancé"]);
});

test("a short word isn't found inside a setting's words", () => {
  const sets = [["Phone remote", "phone", "wifi"], ["One window", "player", "single"]];
  assert.deepEqual(names(shelf("one", { sets, al: [["ONE PIECE", 0, 5]] }).srGroups()), [["set", "One window"], ["al", "ONE PIECE"]]);
  assert.deepEqual(names(shelf("hone", { sets }).srGroups()), [["set", "Phone remote"]], "from four letters on it may be");
});

test("your show without a picture takes AniList's, and its twin goes", () => {
  const gs = shelf("mugen", { shows: [{ id: "m", title: "Mugen Train", meta: null }], al: [["Mugen Train", 0, 500], ["Mugen Train Arc", 0, 300]] }).srGroups();
  assert.deepEqual(names(gs), [["lib", "Mugen Train"], ["al", "Mugen Train Arc"]]);
  assert.equal(gs[0].items[0].poster, "Mugen Train.jpg");
});

test("cards without a picture wait for AniList's details, unless there's nothing else", () => {
  const al = [["Frieren", 0, 900], ["Frieren Extra", 0, undefined, 2, true]], both = [["al", "Frieren", "Frieren Extra"]];
  assert.deepEqual(names(shelf("frieren", { al, more: true }).srGroups()), [["al", "Frieren"]]);
  assert.deepEqual(names(shelf("frieren", { al }).srGroups()), both, "AniList didn't answer: they come after all");
  assert.deepEqual(names(shelf("frieren", { al: al.map((x) => [x[0], x[1], x[2], x[3], true]), more: true }).srGroups()), both);
});

/* Typing with a clock of its own: paints are counted, timers run by hand. */
function typing({ items = [], al = true } = {}) {
  let now = 10000, timers = new Map(), id = 0; const log = { paints: 0, ghost: null };
  const ctx = vm.createContext({
    S: { q: "", alq: null, alBusy: false, menu: "sr" }, log, $: () => null, fxOn: () => true, alSearchable: () => al,
    Date: { now: () => now }, setTimeout: (f, ms) => { timers.set(++id, [now + ms, f]); return id; }, clearTimeout: (t) => timers.delete(t),
    srGroups: () => [{ items }], srGhost: (x) => { log.ghost = x.t || null; }, srPick: (i) => { log.pick = i; },
  });
  vm.runInContext(`${block("const srW = ", "\n")}
    ${block("const srRelease = ", "function paintSrPc() {")}
    ${block("function paintSrPc() {", "  if (first) {")} srW.shown = Date.now(); log.paints++; srW.items = srGroups()[0].items; }
    var paintSr = paintSrPc; srW.on = true;
    this.api = { srW, srTyped, srFlush, paintSr };`, ctx);
  const run = (ms) => { for (const end = now + ms; ;) { const next = [...timers].filter(([, [t]]) => t <= end).sort((a, b) => a[1][0] - b[1][0])[0]; if (!next) { now = end; return; } now = Math.max(now, next[1][0]); timers.delete(next[0]); next[1][1](); } };
  const answer = () => { ctx.S.alq = ctx.S.q.trim(); ctx.S.alBusy = false; ctx.api.paintSr(); };
  const type = (word, gap, answers) => { for (const c of word) { ctx.S.q += c; ctx.api.srTyped(); if (answers && gap > 160) { run(160); answer(); run(gap - 160); } else run(gap); } };
  return { ...ctx.api, S: ctx.S, log, run, answer, type };
}

test("the results follow the typing in steps, each with the answer to its words", () => {
  const none = typing(); none.type("frieren", 120); assert.equal(none.log.paints, 0, "never with the last words' hits");
  const slow = typing(); slow.type("kimetsu", 240, true); assert.ok(slow.log.paints >= 3 && slow.log.paints <= 5, `${slow.log.paints} steps for 7 letters`);
  slow.run(600); const n = slow.log.paints; slow.run(2000); assert.equal(slow.log.paints, n, "and then it stands still");
});

test("no answer, no AniList, an emptied field: it never hangs", () => {
  const out = typing(); out.type("fr", 100); out.run(450); assert.equal(out.log.paints, 1);
  const off = typing({ al: false }); off.type("fr", 100); off.run(450); assert.equal(off.log.paints, 1);
  const gone = typing(); gone.type("fr", 100); gone.S.q = ""; gone.srTyped(); assert.equal(gone.log.paints, 1, "at once");
  gone.run(1000); assert.equal(gone.log.paints, 1);
});

test("Enter before the results are in opens the name that stood there in grey", () => {
  const w = typing({ items: [{ key: "a", k: "al", t: "Frieren" }] });
  w.srW.items = [{ key: "x", k: "al", t: "Fruits Basket" }, { key: "a", k: "al", t: "Frieren" }]; w.srW.sel = 1;
  w.type("fri", 100); assert.equal(w.log.ghost, "Frieren");
  w.srFlush(); assert.equal(w.log.paints, 1); assert.equal(w.srW.hold, 0);
});

test("emptying the field: the art goes at once and doesn't flash back", () => {
  const code = block("/* @srpc:start */", "/* @srpc:end */");
  assert.match(code, /if \(!x\) return srArt\(null\);/);
  const runs = [], host = (id) => ({ id, children: [{ animate: (f, o) => runs.push(o) }], append() {} });
  const hosts = { "#srart": host("srart"), "#srlit": host("srlit") };
  const ctx = vm.createContext({ $: (x) => hosts[x], fxOn: () => true, document: { createElement: () => ({ style: {}, animate: () => ({}) }) } });
  vm.runInContext(`var srW = { art: "old.jpg" }; ${block("function srArt(x, now) {", "/* The shelf fades out where it goes on. */")} srArt(null);`, ctx);
  assert.equal(runs.length, 2);
  assert.ok(runs.every((o) => o.fill === "forwards"), "it stays gone until it's removed");
});

test("an episode's card is its own picture with its number, not the show's poster", () => {
  const card = shelf("").srCard({ k: "ep", key: "ep:1", t: "Frieren", name: "A Real Hero", code: "S1E12", still: "still.jpg", poster: "poster.jpg", seen: true, at: 0, attrs: 'data-a="srplay"' }, 0);
  assert.match(card, /class="mi pc ept"/);
  assert.match(card, /still\.jpg.*S1E12.*A Real Hero.*Frieren/);
  assert.doesNotMatch(card, /poster\.jpg/);
});
