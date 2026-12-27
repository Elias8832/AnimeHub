"""The Journal from AniList activity (Elias, 2026-10-24): the copy of the
activity log, its episode ranges, paging, and the read states."""

import datetime as dt
import http.server
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  (isolated config/data first)
from animehub import database, journal, server
from animehub.config import config


def act(i, at, status="watched episode", progress="3 - 6", mid=7):
    return {"id": i, "createdAt": at, "status": status, "progress": progress,
            "media": {"id": mid, "title": {"romaji": "Show"}, "duration": 24, "genres": ["Drama"], "coverImage": {"extraLarge": "p"}}}


class Pieces(unittest.TestCase):
    def test_episode_ranges(self):
        self.assertEqual(journal.episodes_of("10 - 13"), (10, 13))
        self.assertEqual(journal.episodes_of("5"), (5, 5))
        self.assertEqual(journal.episodes_of(None), (None, None))

    def test_pages_merge_without_duplicates(self):
        log = {"items": [], "media": {}}
        self.assertEqual(journal.merge_page(log, [act(3, 300), act(2, 200)]), 2)
        self.assertEqual(journal.merge_page(log, [act(2, 200), act(1, 100, "completed", None)]), 1)
        self.assertEqual([x["id"] for x in log["items"]], [3, 2, 1])
        self.assertEqual(log["items"][0]["from"], 3)
        self.assertEqual(log["media"]["7"]["title"], "Show")


class Reads(unittest.TestCase):
    def setUp(self):
        journal._path().unlink(missing_ok=True)
        self.addCleanup(lambda: journal._path().unlink(missing_ok=True))

    def test_no_account(self):
        with mock.patch.object(journal.anilist, "load_anilist_username", return_value=None):
            self.assertEqual(journal.journal()["state"], "none")

    def test_mal_active_does_not_read_paused_anilist(self):
        with mock.patch.object(journal.anilist, "service", return_value="mal"), \
             mock.patch.object(journal.anilist, "load_anilist_username", return_value="paused_user"), \
             mock.patch.object(journal, "_start") as start:
            self.assertEqual(journal.journal()["state"], "none")
        start.assert_not_called()

    def test_first_read_copies_the_log_then_answers_from_it(self):
        pages = {1: [act(5, 500), act(4, 400)]}
        def request(payload):
            if "User(" in payload["query"]:
                return {"data": {"User": {"id": 99}}}
            v = payload["variables"]
            acts = [] if v.get("before") else pages.get(v["page"], [])
            return {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "activities": acts}}}
        with mock.patch.object(journal.anilist, "load_anilist_username", return_value="me"), \
             mock.patch.object(journal.anilist, "anilist_request", side_effect=request), \
             mock.patch.object(journal.threading, "Thread") as th:
            th.return_value.start.side_effect = lambda: journal.refresh(*th.call_args.kwargs["args"])
            self.assertEqual(journal.journal()["state"], "loading")
            out = journal.journal(since=450)
        self.assertEqual(out["state"], "ready")
        self.assertTrue(out["complete"])
        self.assertEqual([x["id"] for x in out["items"]], [5])  # since filters
        self.assertIn("7", out["media"])

    def test_older_pages_keep_activities_of_the_oldest_ones_second(self):
        """createdAt_lesser is strict: asking for what came before the oldest
        held one's second skipped its neighbours in that second."""
        log = {"user": "me", "uid": 1, "items": [], "media": {}, "complete": False, "ts": 0}
        journal.merge_page(log, [act(9, 900), act(8, 500)])
        journal._write(log)
        held = [act(9, 900), act(8, 500), act(7, 500), act(6, 400)]  # 7 shares 8's second

        def page(uid, page=1, before=None):
            if before is None:
                return [act(9, 900)], True  # nothing new on top
            return [a for a in held if a["createdAt"] < before], False
        with mock.patch.object(journal, "_page", side_effect=page):
            journal.refresh("me")
        log = journal._read()
        self.assertEqual([x["id"] for x in log["items"]], [9, 8, 7, 6])  # held ones not twice
        self.assertTrue(log["complete"])

    def test_a_page_of_only_held_ones_moves_on(self):
        log = {"user": "me", "uid": 1, "items": [], "media": {}, "complete": False, "ts": 0}
        journal.merge_page(log, [act(9, 900), act(8, 500)])
        journal._write(log)
        asked = []

        def page(uid, page=1, before=None):
            asked.append(before)
            if before is None:
                return [act(9, 900)], True
            if before == 501:
                return [act(8, 500)], True  # a full page of that second, all held
            return [act(5, 300)], False
        with mock.patch.object(journal, "_page", side_effect=page):
            journal.refresh("me")
        self.assertEqual(asked, [None, 501, 500])
        self.assertEqual([x["id"] for x in journal._read()["items"]], [9, 8, 5])

    def test_more_new_ones_than_a_refresh_reads_leave_no_hole(self):
        """P8-features-3: a complete copy up to #100, then more new ones than
        NEW_PAGES hold. Later refreshes page back from the oldest new one
        until #100 shows up; till then the copy isn't complete."""
        log = {"user": "me", "uid": 1, "items": [], "media": {}, "complete": True, "ts": 0}
        journal.merge_page(log, [act(100, 1000)])
        journal._write(log)
        remote = [act(i, 1000 + i) for i in range(400, 100, -1)] + [act(100, 1000)]

        def page(uid, page=1, before=None):
            rows = [a for a in remote if before is None or a["createdAt"] < before]
            start = (page - 1) * 2
            return rows[start:start + 2], start + 2 < len(rows)
        with mock.patch.object(journal, "_page", side_effect=page), \
                mock.patch.object(journal, "NEW_PAGES", 2), mock.patch.object(journal, "BACK_PAGES", 50):
            journal.refresh("me")
            self.assertTrue(journal._read().get("gaps"))
            with mock.patch.object(journal.anilist, "load_anilist_username", return_value="me"), \
                    mock.patch.object(journal, "_start"):
                self.assertFalse(journal.journal()["complete"])
            for _ in range(5):
                journal.refresh("me")
        log = journal._read()
        self.assertEqual([x["id"] for x in log["items"]], list(range(400, 99, -1)))
        self.assertFalse(log.get("gaps"))

    def test_fresh_copy_starts_nothing(self):
        journal._write({"user": "me", "uid": 1, "items": [], "media": {}, "complete": True, "ts": time.time()})
        with mock.patch.object(journal.anilist, "load_anilist_username", return_value="me"), \
             mock.patch.object(journal, "_start") as start:
            self.assertEqual(journal.journal()["state"], "ready")
        start.assert_not_called()


def _ts(iso):
    return int(dt.datetime.fromisoformat(iso).timestamp())


def _entry(mid, title, episodes=12, duration=24, status="COMPLETED",
           started_at=None, completed_at=None, progress=None, genres=None):
    return {
        "id": mid, "title": title, "status": status,
        "progress": episodes if progress is None else progress,
        "episodes": episodes, "duration": duration, "format": "TV",
        "genres": genres if genres is not None else ["Action"],
        "poster": f"https://img/{mid}.jpg", "banner": f"https://img/{mid}-b.jpg", "color": "#5577aa",
        "started_at": started_at, "completed_at": completed_at,
    }


class YearReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(config, "DATA", root),
            mock.patch.object(config, "DB", root / "hub.db"),
            mock.patch.object(config, "ANILIST_CACHE", root / "anilist_cache.json"),
        ]
        for p in self.patches:
            p.start()
        database.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_journal_lists_what_year_in_review_counts_beyond_the_log(self):
        # TODO 344: the Journal said 167 episodes in 2026, Year in review 1,010.
        log = {"user": "me", "uid": 1, "complete": True, "ts": time.time(), "media": {}, "items": [
            {"id": 1, "at": _ts("2026-08-05T20:00:00"), "status": "watched episode", "from": 1, "to": 6, "mid": 101},
            {"id": 2, "at": _ts("2026-08-06T21:00:00"), "status": "completed", "from": None, "to": None, "mid": 101}]}
        entries = [{"id": 101, "title": "A", "status": "COMPLETED", "episodes": 12, "progress": 12, "completed_at": "2026-08-06"},
                   {"id": 102, "title": "B", "status": "COMPLETED", "episodes": 24, "progress": 24, "completed_at": "2025-03-02"},
                   {"id": 103, "title": "C", "status": "PLANNING", "episodes": 13, "progress": 0}]
        journal._write(log)
        config.ANILIST_CACHE.write_text(json.dumps({"user": {"name": "me"}, "entries": entries, "_ts": time.time()}))
        with mock.patch.object(journal.anilist, "service", return_value="anilist"), \
             mock.patch.object(journal.anilist, "load_anilist_username", return_value="me"), \
             mock.patch.object(journal, "_start"):
            out = journal.journal()
            years = {y: journal.year_review(y)["episodes"] for y in (2025, 2026)}
        self.assertEqual(sorted((x["mid"], x["day"], x["eps"]) for x in out["listed"]), [(101, "2026-08-06", 6), (102, "2025-03-02", 24)])
        self.assertEqual(years, {2025: 24, 2026: 6 + 6})  # the log's 6, and the 6 it never named

    def test_anilist_merges_activity_binges_list_dates_and_skips_bulk_import(self):
        # Activity starts in August: 1 partial watch + 1 straight-to-Completed binge
        log = {
            "user": "me", "uid": 1, "complete": True, "ts": time.time(),
            "items": [
                {"id": 10, "at": _ts("2026-08-05T20:00:00"), "status": "watched episode", "from": 1, "to": 6, "mid": 101},
                {"id": 11, "at": _ts("2026-08-06T21:00:00"), "status": "completed", "from": None, "to": None, "mid": 101},
                {"id": 12, "at": _ts("2026-08-07T22:00:00"), "status": "completed", "from": None, "to": None, "mid": 102},
                {"id": 13, "at": _ts("2026-08-06T12:00:00"), "status": "watched episode", "from": 1, "to": 4, "mid": 103},
            ],
            "media": {
                "101": {"id": 101, "title": "Hero S1", "format": "TV", "episodes": 12, "duration": 24, "genres": ["Action"], "poster": "p1", "banner": "b1", "color": "#111"},
                "102": {"id": 102, "title": "Hero S2", "format": "TV", "episodes": 12, "duration": 24, "genres": ["Action"], "poster": "p2", "banner": "b2", "color": "#222"},
                "103": {"id": 103, "title": "Quiet Show", "format": "TV", "episodes": 12, "duration": 24, "genres": ["Drama"], "poster": "p3", "banner": "b3", "color": "#333"},
            },
        }
        journal._write(log)
        # List cache: 1 earlier show in April (kept) + 8 shows all completed on 2026-03-17 (bulk import, skipped)
        entries = [
            _entry(101, "Hero S1", 12, completed_at="2026-08-06"),
            _entry(102, "Hero S2", 12, completed_at="2026-08-07"),
            _entry(200, "Spring Gem", 13, started_at="2026-04-10", completed_at="2026-04-12", genres=["Romance"]),
        ] + [_entry(300 + i, f"Old Import {i}", 12, completed_at="2026-03-17") for i in range(8)]

        # Group Hero S1 (101) and Hero S2 (102) into one franchise
        with database.write_db() as c:
            c.execute("INSERT INTO franchises(id, ts) VALUES(101, 1)")
            c.execute("INSERT INTO franchise_members(media_id, franchise_id, pos) VALUES(101, 101, 0)")
            c.execute("INSERT INTO franchise_members(media_id, franchise_id, pos) VALUES(102, 101, 1)")

        with mock.patch.object(journal.anilist, "service", return_value="anilist"), \
             mock.patch.object(journal.anilist, "load_anilist_username", return_value="me"), \
             mock.patch.object(journal.anilist, "anilist_cache_stale", return_value={"entries": entries}):
            out = journal.year_review(2026, today=dt.date(2026, 12, 13))

        self.assertEqual(out["state"], "ready")
        self.assertEqual(out["source"], "anilist")
        # 12 (Hero S1: 6 logged + 6 completed) + 12 (Hero S2 binge) + 4 (Quiet) + 13 (Spring Gem) = 41; bulk import skipped
        self.assertEqual(out["episodes"], 41)
        self.assertEqual(out["shows"], 4)
        self.assertEqual(out["finished_count"], 3)
        self.assertEqual(out["hours"], round(41 * 24 / 60))
        self.assertEqual(out["since"], "2026-04-12")
        self.assertEqual(out["activity_since"], "2026-08-05")
        # Franchise-grouped top 1: Hero S1 + S2 = 24 ep, 2 seasons
        self.assertEqual(out["top"][0], {"id": "101", "episodes": 24, "seasons": 2})
        # Biggest day comes from day-accurate watched logs only (Aug 5: 6 eps vs Aug 6: 4 eps)
        self.assertEqual(out["big_day"], {"date": "2026-08-05", "episodes": 6, "top": "101"})
        self.assertEqual(out["days"], 2)
        self.assertEqual(out["streak"], 2)
        self.assertEqual(out["months_mode"], "finished")
        self.assertTrue(out["has_list_completions"])
        self.assertEqual(out["busiest_month"]["month"], 8)
        self.assertEqual(out["busiest_month"]["shows"], 2)
        self.assertEqual(out["finished_groups"], [
            {"id": "101", "count": 2, "episodes": 24, "items": ["101", "102"]},
            {"id": "200", "count": 1, "episodes": 13, "items": ["200"]},
        ])
        self.assertEqual(out["first"], {"id": "200", "date": "2026-04-12"})

    def test_a_show_finished_after_new_year_counts_its_old_episodes_once(self):
        # D1-delta-2: E1-10 logged in Dec 2025, finished on 3 Jan 2026 in one
        # update ("completed" only). 2026 gets E11-12, not all 12 again.
        log = {
            "user": "me", "uid": 1, "complete": True, "ts": time.time(),
            "items": [
                {"id": 31, "at": _ts("2025-12-20T20:00:00"), "status": "watched episode", "from": 1, "to": 10, "mid": 601},
                {"id": 32, "at": _ts("2026-01-03T20:00:00"), "status": "completed", "from": None, "to": None, "mid": 601},
                {"id": 33, "at": _ts("2025-12-21T20:00:00"), "status": "watched episode", "from": 1, "to": 7, "mid": 602},
            ],
            "media": {
                "601": {"id": 601, "title": "Straddle", "format": "TV", "episodes": 12, "duration": 24, "genres": ["Drama"], "poster": "p", "banner": "b", "color": "#123"},
                "602": {"id": 602, "title": "Listed", "format": "TV", "episodes": 12, "duration": 24, "genres": ["Drama"], "poster": "p", "banner": "b", "color": "#321"},
            },
        }
        journal._write(log)
        # 602: no 2026 activity, finished per the list on 5 Jan: 5 left, not 12
        entries = [_entry(601, "Straddle", 12, completed_at="2026-01-03"),
                   _entry(602, "Listed", 12, completed_at="2026-01-05")]
        with mock.patch.object(journal.anilist, "service", return_value="anilist"), \
             mock.patch.object(journal.anilist, "load_anilist_username", return_value="me"), \
             mock.patch.object(journal.anilist, "anilist_cache_stale", return_value={"entries": entries}):
            out = journal.year_review(2026, today=dt.date(2026, 12, 13))
            old = journal.year_review(2025, today=dt.date(2026, 12, 13))
        self.assertEqual(out["episodes"], 2 + 5)
        self.assertEqual(old["episodes"], 10 + 7)

    def test_rewatches_count_separately_from_same_year_first_watch(self):
        # Show 401: finished in June via list completed_at (25 eps), then rewatched in full in August (25 eps)
        # Show 402: rewatched episodes 1-4 then full 'rewatched' completion (12 eps total)
        log = {
            "user": "me", "uid": 1, "complete": True, "ts": time.time(),
            "items": [
                {"id": 20, "at": _ts("2026-08-12T21:00:00"), "status": "rewatched", "from": None, "to": None, "mid": 401},
                {"id": 21, "at": _ts("2026-09-01T20:00:00"), "status": "rewatched episode", "from": 1, "to": 4, "mid": 402},
                {"id": 22, "at": _ts("2026-09-02T20:00:00"), "status": "rewatched", "from": None, "to": None, "mid": 402},
            ],
            "media": {
                "401": {"id": 401, "title": "Blue Box", "format": "TV", "episodes": 25, "duration": 24, "genres": ["Romance"], "poster": "p1", "banner": "b1", "color": "#246"},
                "402": {"id": 402, "title": "Frieren", "format": "TV", "episodes": 12, "duration": 24, "genres": ["Fantasy"], "poster": "p2", "banner": "b2", "color": "#462"},
            },
        }
        journal._write(log)
        entries = [_entry(401, "Blue Box", 25, started_at="2026-06-26", completed_at="2026-06-29", genres=["Romance"])]
        with mock.patch.object(journal.anilist, "service", return_value="anilist"), \
             mock.patch.object(journal.anilist, "load_anilist_username", return_value="me"), \
             mock.patch.object(journal.anilist, "anilist_cache_stale", return_value={"entries": entries}):
            out = journal.year_review(2026, today=dt.date(2026, 12, 13))
        # 25 (June first watch) + 25 (August rewatch) + 12 (September rewatch: 4 logged + 8 remaining) = 62
        self.assertEqual(out["episodes"], 62)
        self.assertEqual(out["rewatch_episodes"], 37)
        self.assertEqual(out["rewatched"], ["402", "401"])
        self.assertEqual(out["top"][0], {"id": "401", "episodes": 50, "seasons": 1})
        self.assertEqual(out["first"], {"id": "401", "date": "2026-06-29"})

    def test_no_account_names_streamed_shows_and_counts_a_show_once(self):
        # Streamed shows have no folder row: they stood there as blank "aid:601" cards, and a show both streamed and
        # in the library was there twice.
        with database.write_db() as c:
            c.execute("INSERT INTO shows_meta(show_id, anilist_id, title, poster) VALUES('s1', 602, 'Blue Box', 'p2')")
            for mid, title in ((601, "Solo Leveling"), (602, "Blue Box")):
                c.execute("INSERT INTO media(id, ts, data) VALUES(?, 0, ?)", (mid, json.dumps({"id": mid, "title": {"english": title}, "coverImage": {"extraLarge": f"c{mid}"}, "bannerImage": f"b{mid}"})))
            for eid, sid, d in (("e1", "aid:601", "05-01"), ("e2", "s1", "05-02"), ("e3", "aid:602", "05-03"), ("e4", "aid:999", "05-04")):
                c.execute("INSERT INTO episodes(id, watched, duration, last_played, show_id) VALUES(?, 1, 1440, ?, ?)", (eid, f"2026-{d}T20:00:00", sid))
            c.execute("INSERT INTO curation(ref, status, finished_at) VALUES('aid:601', 'COMPLETED', '2026-05-01')")
        with mock.patch.object(journal.anilist, "service", return_value="anilist"), \
             mock.patch.object(journal.anilist, "load_anilist_username", return_value=None):
            out = journal.year_review(2026, today=dt.date(2026, 12, 13))
        self.assertEqual(out["top"][0], {"id": "s1", "episodes": 2, "seasons": 1})
        self.assertEqual((out["shows"], out["episodes"], out["completed"]), (3, 4, ["aid:601"]))
        self.assertEqual((out["media"]["aid:601"]["title"], out["media"]["aid:601"]["poster"], out["media"]["aid:601"]["banner"]), ("Solo Leveling", "c601", "b601"))
        self.assertEqual(next(m["title"] for k, m in out["media"].items() if k == "aid:999"), "Unknown show")  # never the bare id

    def test_mal_mode_uses_list_dates_and_local_days(self):
        entries = [_entry(501, "MAL Show", 12, started_at="2026-05-01", completed_at="2026-05-04", genres=["Comedy"])]
        with database.write_db() as c:
            c.execute("INSERT INTO shows_meta(show_id, anilist_id, title) VALUES('s1', 501, 'MAL Show')")
            c.execute("INSERT INTO episodes(id, watched, duration, last_played, show_id) VALUES('e1', 1, 1440, '2026-05-02T20:00:00', 's1')")
            c.execute("INSERT INTO episodes(id, watched, duration, last_played, show_id) VALUES('e2', 1, 1440, '2026-05-03T20:00:00', 's1')")
        with mock.patch.object(journal.anilist, "service", return_value="mal"), \
             mock.patch.object(journal.anilist, "anilist_cache_stale", return_value={"entries": entries}):
            out = journal.year_review(2026, today=dt.date(2026, 12, 13))
        self.assertEqual(out["state"], "ready")
        self.assertEqual(out["source"], "mal")
        self.assertEqual(out["episodes"], 12)
        self.assertEqual(out["finished_count"], 1)
        self.assertEqual(out["days"], 2)
        self.assertEqual(out["streak"], 2)

    def test_local_mode_and_empty_year(self):
        with database.write_db() as c:
            c.execute("INSERT INTO shows_meta(show_id, title, poster) VALUES('local1', 'Disk Show', 'p.jpg')")
            c.execute("INSERT INTO episodes(id, watched, duration, last_played, show_id) VALUES('le1', 1, 1500, '2026-09-10T18:00:00', 'local1')")
            c.execute("INSERT INTO episodes(id, watched, duration, last_played, show_id) VALUES('le2', 1, 1500, '2026-09-11T18:00:00', 'local1')")
            c.execute("INSERT INTO curation(ref, status, finished_at) VALUES('sid:local1', 'COMPLETED', '2026-09-11')")
        with mock.patch.object(journal.anilist, "service", return_value="anilist"), \
             mock.patch.object(journal.anilist, "load_anilist_username", return_value=None):
            out = journal.year_review(2026, today=dt.date(2026, 12, 13))
            empty = journal.year_review(2025, today=dt.date(2026, 12, 13))
        self.assertEqual(out["state"], "ready")
        self.assertEqual(out["source"], "local")
        self.assertEqual(out["episodes"], 2)
        self.assertEqual(out["finished_count"], 1)
        self.assertEqual(out["streak"], 2)
        self.assertEqual(out["top"][0]["id"], "local1")
        self.assertEqual(empty["state"], "empty")

    def test_january_defaults_to_previous_year_when_new_year_empty(self):
        entries = [_entry(601, "Last Year Show", 12, completed_at="2026-11-10")]
        with mock.patch.object(journal.anilist, "service", return_value="mal"), \
             mock.patch.object(journal.anilist, "anilist_cache_stale", return_value={"entries": entries}):
            out = journal.year_review(None, today=dt.date(2027, 1, 4))
        self.assertEqual(out["year"], 2026)
        self.assertEqual(out["episodes"], 12)

    def test_http_route_and_validation(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        with mock.patch.object(config, "PORT", port), \
             mock.patch.object(journal.anilist, "service", return_value="anilist"), \
             mock.patch.object(journal.anilist, "load_anilist_username", return_value=None):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/year-in-review?year=2026") as r:
                body = json.loads(r.read())
            self.assertEqual(body["state"], "empty")
            self.assertEqual(body["year"], 2026)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/year-in-review?year=abc")
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
