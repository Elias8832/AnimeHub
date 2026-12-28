/* Episode-tile artwork is a pure function of the show/season/thumb data —
   never of the watch state. A mark used to rebuild the whole page, which
   re-created every image element (tiles blanked, the hero poster reloaded)
   and made the art look like it changed (Elias, 2026-10-17). These checks
   pin the mapping itself: watched flips may change class/tick/label only. */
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

function context() {
  // epLoading (the play spinner) lives outside the extracted blocks and
  // reads playback state; artwork never depends on it: nothing is loading.
  const ctx = vm.createContext({ S: { data: null }, epLoading: () => false, dmgTile: () => null });
  vm.runInContext(
    block("/* @pure:start */", "/* @pure:end */") +
    block("/* @detail:start */", "/* @detail:end */"),
    ctx,
  );
  return ctx;
}

function show(sea) {
  return {
    id: "s1", title: "Test Show", banner: "/img/s1.banner.jpg", poster: "/img/s1.jpg",
    meta: {}, seasons: [sea],
  };
}
function episode(number, watched = false) {
  return { id: "ep" + number, number, watched, position: 0, duration: 1440, files: [] };
}
const attr = (html, name) => (html.match(new RegExp(`${name}="([^"]*)"`)) || [])[1] ?? null;

test("thumb mapping follows the episode number", () => {
  const c = context();
  const sea = { label: "Season 1", season: 1, thumbs: { "2": "/epimg/x.2.jpg", "3": "/epimg/x.3.jpg" }, titles: null };
  const s = show(sea);
  assert.equal(attr(c.epTile(s, sea, episode(3), null), "data-bg"), "/epimg/x.3.jpg");
  assert.equal(attr(c.epTile(s, sea, episode(2), null), "data-bg"), "/epimg/x.2.jpg");
});

test("watched state never changes the artwork mapping", () => {
  const c = context();
  const sea = { label: "Season 1", season: 1, thumbs: { "3": "/epimg/x.3.jpg" }, titles: null };
  const s = show(sea);
  const unwatched = c.epTile(s, sea, episode(3, false), null);
  const watched = c.epTile(s, sea, episode(3, true), null);
  assert.equal(attr(watched, "data-bg"), attr(unwatched, "data-bg"));
  assert.equal(attr(watched, "data-bp"), attr(unwatched, "data-bp"));
  assert.match(unwatched, /class="ep"/);
  assert.match(watched, /class="ep watched"/);
  assert.match(watched, /class="tick"/);
  assert.ok(!/class="tick"/.test(unwatched));
});

test("hide spoilers: an unstarted episode blurs, keeps its art and loses its title", () => {
  const ctx = context();
  const sea = { label: "Season 1", season: 1, episodes: [episode(1), episode(2, true), episode(3)], thumbs: { 1: "/a.jpg", 2: "/b.jpg" }, titles: { 1: "The Twist", 2: "Seen", 3: "No Art" } };
  sea.episodes[2].position = 0;
  const s = show(sea), tile = (n) => ctx.epTile(s, sea, sea.episodes[n], null);
  const off = tile(0);
  assert.match(off, /The Twist/);
  assert.doesNotMatch(off, /spoil/);
  ctx.S.data = { hide_spoilers: true };
  const on = tile(0);
  assert.match(on, /class="ep spoil"/);
  assert.match(on, /<b>Episode 1<\/b>/);
  assert.doesNotMatch(on, /The Twist/);
  assert.match(on, /data-bg="\/a\.jpg"/); // same art: marking it watched only lifts the blur
  assert.match(tile(1), /Seen/); // watched
  assert.doesNotMatch(tile(1), /spoil/);
  assert.doesNotMatch(tile(2), /No Art|spoil/); // a poster needs no blur, the title still goes
  sea.episodes[0].position = 600; // started
  assert.match(tile(0), /The Twist/);
  assert.doesNotMatch(tile(0), /spoil/);
});

test("no-thumb fallback is the show poster, same crop on every tile", () => {
  /* Slicing the banner per episode gave every tile a different, magnified
     crop — "the episodes get different images… it zooms in" (2026-10-17). */
  const c = context();
  const sea = { label: "Season 1", season: 1, thumbs: null, titles: null };
  const s = show(sea);
  const a = c.epTile(s, sea, episode(2, false), null);
  const b = c.epTile(s, sea, episode(6, true), null);
  assert.equal(attr(a, "data-bg"), "/img/s1.jpg", "poster, not the banner");
  assert.equal(attr(b, "data-bg"), "/img/s1.jpg");
  assert.equal(attr(a, "data-bp"), attr(b, "data-bp"), "one crop for all tiles");
  assert.equal(attr(a, "data-bp"), "50% 22%");

  const bannerOnly = show({ label: "Season 1", season: 1, thumbs: null, titles: null });
  bannerOnly.poster = null;
  const t = c.epTile(bannerOnly, bannerOnly.seasons[0], episode(2), null);
  assert.equal(attr(t, "data-bg"), "/img/s1.banner.jpg", "banner only when there is no poster");
  assert.equal(attr(t, "data-bp"), "50% 50%", "and never sliced per episode");
});

test("applyWatch moves only the marked episodes' watch facts", () => {
  const c = context();
  const eps = [episode(1), episode(2), episode(3)];
  eps[0].position = 300; eps[0].last_played = "2026-10-17 00:00:00";
  const shows = [{ seasons: [{ episodes: eps }, { episodes: [episode(4)] }] }];
  assert.equal(c.applyWatch(shows, ["ep2", "ep4"], true, false), 2);
  assert.equal(eps[1].watched, true);
  assert.equal(shows[0].seasons[1].episodes[0].watched, true);
  assert.equal(eps[0].watched, false);
  assert.equal(eps[2].watched, false);
  assert.equal(eps[0].position, 300, "unmarked progress untouched");

  assert.equal(c.applyWatch(shows, ["ep1"], false, true), 1);
  assert.equal(eps[0].watched, false);
  assert.equal(eps[0].position, 0, "reset clears the resume position");
  assert.equal(eps[0].last_played, null);

  // Unwatching a played-through episode starts it over (Elias, 2026-11-06).
  eps[2].watched = true; eps[2].position = 1440; eps[2].last_played = "2026-10-17 00:00:00";
  assert.equal(c.applyWatch(shows, ["ep3"], false, false), 1);
  assert.equal(eps[2].position, 0, "unwatching drops the stop point");
  assert.equal(eps[2].last_played, "2026-10-17 00:00:00", "a plain mark keeps history");
});

test("a watched episode paused halfway renders as in-progress, not dimmed watched", () => {
  const c = context();
  const sea = { label: "Season 1", season: 1, thumbs: { "1": "/epimg/x.1.jpg" }, titles: { "1": "Let You Down" } };
  const s = show(sea);
  const ep = { ...episode(1, true), position: 685, duration: 1485, last_played: "2026-11-24 16:00:00" };
  sea.episodes = [ep];
  const half = c.epTile(s, sea, ep, ep.id);
  assert.doesNotMatch(half, /class="ep[^"]*watched/);
  assert.match(half, /class="ep resume"/);
  assert.match(half, /class="eprog"/);
  assert.match(half, /13 min left/);
  assert.doesNotMatch(half, /class="tick"/);

  // Marking watched drops the stop point and returns the tile cleanly to watched while keeping history.
  c.applyWatch([s], [ep.id], true, false);
  const done = c.epTile(s, sea, ep, null);
  assert.match(done, /class="ep watched"/);
  assert.match(done, /class="tick"/);
  assert.doesNotMatch(done, /class="eprog"/);
  assert.equal(ep.last_played, "2026-11-24 16:00:00");
});

function frContext() {
  const c = context();
  vm.runInContext(block("const playableSlot =", "\n/* A slot of the open page") + block("/* Active rewatch run for a franchise", "/* The entry a folder"), c);
  return c;
}
test("episode ranges never claim an episode that isn't there (TODO 344)", () => {
  const c = frContext(), to = (a, b) => Array.from({ length: b - a + 1 }, (_, i) => a + i);
  assert.equal(c.epSpan([3]), "E03");
  assert.equal(c.epSpan(to(1, 7), 25), "E01–E07");
  assert.equal(c.epSpan([1, 2, ...to(4, 12)], 12), "11 of 12");
  assert.equal(c.epSpan([3, 9]), "2 episodes");
  assert.equal(c.epCount([3]), "E03");
  assert.equal(c.epCount([3, 9]), "2 episodes");
});

test("the show page's big button waits for the next episode (TODO 344)", () => {
  const c = frContext(); c.S.data = { stream_ready: true, spine: { entries: [] } };
  c.airsIn = (n) => n.at - Date.now() / 1000;
  const slots = to12(11), at = Math.floor(Date.now() / 1000) + 9999;
  const e = { id: 7, status: "RELEASING", episodes: 12, next_airing: { episode: 12, at }, online: { available: true }, slots };
  assert.equal(c.frTarget(e).wait.n, 12);
  assert.equal(c.frTarget({ ...e, slots: [...slots, { number: 12, online: { id: "x" } }] }).kind, "play"); // it's out: play it
  assert.equal(c.frTarget({ ...e, status: "FINISHED", next_airing: null }).wait, null); // over: Rewatch
});
const to12 = (n) => Array.from({ length: n }, (_, i) => ({ number: i + 1, watched: true, online: { id: "o" + i } }));
