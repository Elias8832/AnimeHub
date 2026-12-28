/* The phone's search ranking (TODO 238): one top hit, exact commands and
   settings over AniList's loose guesses, better-known shows first. */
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

const SETTINGS = [["Rescan", "library", "rescan scan refresh metadata"], ["Library folder", "library", "folder path library directory browse rescan scan"],
  ["Season reminder", "player", "recap recaps season before previous remind remember new season popup last episode", "recap_ask"],
  ["Remember audio and subtitles", "subs", "audio subtitle subs track language dual remember", "remember_tracks"]];
function model(q, { shows = [], streams = [], al = [], scope, playlists, ppl, epal } = {}) {
  const ctx = vm.createContext({
    S: { alres: al, data: { shows, playlists }, ppl, epal }, allShows: () => [...shows, ...streams], isStream: (s) => s.kind === "stream",
    pickTarget: (s) => ({ sea: s.seasons[s.now || 0] }), applySourcePref: (s, sea, ep) => ({ s, sea, ep }),
    epSlot: (s, sea, ep) => (sea.releases?.[0] ? sea.releases[0].id + ":" + ep.number : null), alSearchable: () => true, candLabel: (x) => x.t,
    srLocal: (ql) => shows.filter((s) => s.title.toLowerCase().includes(ql)).map((s) => ({ r: s.title.toLowerCase().indexOf(ql) === 0 ? 0 : 2, s })),
    COMMANDS: [["Go to Home", "home start"], ["Open settings", "settings preferences options"], ["Rescan library", "rescan scan refresh"]],
  });
  vm.runInContext(block("const srRank = ", "\n"), ctx);
  vm.runInContext(block("function typoEdits(", "/* The Android app's Phone section"), ctx);
  vm.runInContext(`var srSets = (ql, n) => ${JSON.stringify(SETTINGS)}.map((x) => [x, srFuzzy(x[0] + " " + x[2] + " " + x[1], ql)]).filter(([, f]) => f !== null).sort((a, b) => a[1] - b[1]).slice(0, n).map(([x]) => x);`, ctx);
  vm.runInContext(block("/* @srtouch:start */", "/* @srtouch:end */"), ctx);
  ctx.q = q; ctx.scope = scope;
  return vm.runInContext("srModel(q, scope)", ctx);
}
const name = (y) => y && (y.s?.title || y.x?.t || y.x?.[0] || y.c?.[0]);

test("your own show is the top hit", () => {
  const m = model("frieren", { shows: [{ title: "Frieren: Beyond Journey's End" }], al: [{ id: 1, t: "Frieren: Beyond Journey's End Season 2" }] });
  assert.equal(m.top.k, "lib");
  assert.deepEqual([...m.groups.map((g) => g.k)], ["al"]);
});

test("a typo-only command doesn't show once something really matched", () => {
  const m = model("frieren", { shows: [{ title: "Frieren" }] });
  assert.ok(!m.groups.some((g) => g.k === "cmd"), "'frieren' found 'preferences'");
  assert.equal(m.n.set, 0);
});

test("an exact command beats AniList's guesses, which fold into one row", () => {
  const m = model("rescan", { al: [{ id: 1, t: "Flame of Recca" }, { id: 2, t: "Rascal Does Not Dream" }] });
  assert.equal(m.top.k, "cmd");
  assert.equal(name(m.top), "Rescan library");
  const al = m.groups.find((g) => g.k === "al");
  assert.equal(al.more, 2);
  assert.deepEqual([...m.groups.find((g) => g.k === "set").items.map(name)], ["Rescan", "Library folder"]);
});

test("same match on AniList: the better-known show first", () => {
  const al = [{ id: 1, t: "One: Kagayaku Kisetsu e", averageScore: 46 }, { id: 2, t: "001", averageScore: 31 }, { id: 3, t: "ONE PIECE", averageScore: 87, popularity: 600000 }, { id: 4, t: "One-Punch Man Season 2", averageScore: 74, popularity: 400000 }];
  const m = model("one", { al });
  assert.equal(name(m.top), "ONE PIECE");
  assert.deepEqual([...m.groups[0].items.map(name)], ["One-Punch Man Season 2", "One: Kagayaku Kisetsu e", "001"]);
  assert.equal(m.groups[0].more, undefined, "AniList is the top hit: its rows stay");
});

test("a scope shows one kind and keeps every count", () => {
  const m = model("rescan", { al: [{ id: 1, t: "Flame of Recca" }], scope: "al" });
  assert.equal(m.top.k, "al");
  assert.equal(m.groups.length, 0);
  assert.deepEqual({ ...m.n }, { lib: 0, al: 1, set: 3 });
});

test("a setting found by its own words is the top hit", () => {
  const m = model("subtitle", { al: [{ id: 1, t: "Prefectural Earth Defense Force" }] });
  assert.equal(name(m.top), "Remember audio and subtitles");
  assert.equal(m.groups.find((g) => g.k === "al").more, 1);
});

test("nothing found: no top hit", () => {
  const m = model("xqzvw");
  assert.equal(m.top, null);
  assert.equal(m.groups.length, 0);
});

/* a show: its seasons as [season, episodes] */
const show = (title, seasons, more = {}) => ({ id: title, title, seasons: seasons.map(([season, n, id]) => ({ season, label: "Season " + season, releases: id ? [{ id }] : [],
  episodes: Array.from({ length: n }, (_, i) => ({ id: `${title}:${season}:${i + 1}`, number: i + 1, last_played: more.at })) })), ...more });
const eps = (m) => [m.top, ...m.groups.flatMap((g) => g.items)].filter((y) => y?.k === "ep").map((y) => y.ep.id);

test("a name and a number find the episode, and the show after it", () => {
  const shows = [show("Frieren", [[1, 28], [2, 10]])];
  const m = model("frieren 12", { shows });
  assert.equal(m.top.ep.id, "Frieren:1:12");
  assert.deepEqual([...m.groups.map((g) => g.k)], ["lib"]);
  assert.deepEqual(eps(model("frieren 5", { shows: [{ ...shows[0], now: 1 }] })), ["Frieren:2:5", "Frieren:1:5"], "the season you're in leads");
  for (const q of ["frieren s2 5", "frieren s2e5", "frieren s2 e05", "frieren 2x05", "frieren season 2 episode 5"]) assert.deepEqual(eps(model(q, { shows })), ["Frieren:2:5"], q);
  for (const q of ["frieren ep 12", "frieren e12", "frieren episode 12", "frieren #12", "friren 12"]) assert.deepEqual(eps(model(q, { shows })), ["Frieren:1:12"], q);
  for (const q of ["frieren 29", "frieren", "12", "frieren s2", "frieren s12"]) assert.deepEqual(eps(model(q, { shows })), [], q);
});

test("a title with a number in it stays a title", () => {
  const shows = [show("Mob Psycho 100", [[1, 12]]), show("86", [[1, 11]])];
  assert.equal(name(model("mob psycho 100", { shows }).top), "Mob Psycho 100");
  assert.equal(model("86", { shows }).top.k, "lib");
  assert.deepEqual(eps(model("86 5", { shows })), ["86:1:5"]);
  assert.deepEqual(eps(model("mob psycho 100 3", { shows })), ["Mob Psycho 100:1:3"]);
});

test("online episodes count the same, one row for both copies", () => {
  const online = show("ONE PIECE", [[1, 1100, 21]], { kind: "stream" });
  assert.deepEqual(eps(model("one piece 1100", { streams: [online] })), ["ONE PIECE:1:1100"]);
  const disk = show("Frieren", [[1, 28, 9]]), copy = show("Frieren", [[1, 28, 9]], { id: "aid:9", kind: "stream", at: "2026-01-02" });
  const m = model("frieren 12", { shows: [disk], streams: [copy] });
  assert.equal(eps(m).length, 1);
  assert.equal(m.groups.find((g) => g.k === "lib").items[0].s, disk);
});

test("a show found by another name has its episode too", () => {
  const shows = [show("Attack on Titan", [[1, 25, 16498]])];
  assert.deepEqual(eps(model("aot 5", { shows, epal: { q: "aot 5", ids: new Set([16498]) } })), ["Attack on Titan:1:5"]);
  assert.deepEqual(eps(model("aot 5", { shows, epal: { q: "aot 4", ids: new Set([16498]) } })), [], "an older answer doesn't count");
});

test("a season that is a show of its own", () => {
  const shows = [show("Blue Box", [[1, 7]]), show("Blue Box Season 2", [[1, 9]])];
  assert.deepEqual(eps(model("blue box s2 3", { shows })), ["Blue Box Season 2:1:3"]);
  const code = vm.runInNewContext(`${block("const seaLabel = ", "function epTitle(")}; epCode`);
  assert.equal(code({ label: "Season 1", season: 1, shown: 2 }, { number: 3 }), "S2E3");
  assert.equal(code({ label: "Season 1", season: 1 }, { number: 3 }), "S1E3");
  assert.deepEqual(eps(model("blue box s1 3", { shows })), ["Blue Box:1:3"]);
});

test("playlists, voice actors and studios by the start of their words", () => {
  const ppl = { actors: [{ id: 1, name: "Kana Hanazawa", native: "花澤香菜" }], studios: [{ id: 2, name: "MAPPA" }] };
  const one = (q, more) => model(q, { ppl, playlists: [{ id: 7, name: "Rainy days", items: [] }], ...more }).top?.k;
  assert.equal(one("rainy"), "pl");
  for (const q of ["kana", "hanazawa kana", "花澤"]) assert.equal(one(q), "vo", q);
  assert.equal(one("mappa", { al: [{ id: 5, t: "MAPPA 15th Anniversary Movie" }] }), "st", "the very name leads");
  assert.equal(one("azawa"), undefined, "not from inside a name");
});
