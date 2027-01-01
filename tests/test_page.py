"""The franchise page (phase 4 of docs/franchise-page-plan.md): one page
per franchise, every entry on it, and each entry's episodes as one list of
slots where a file on disk and an online episode differ only by source.

Contract: pages.franchise_page(entries, scan, links, rows, arts, online_ok,
missed) builds the page from stored data (pure); pages.franchise_view(id)
gathers that data for GET /api/franchise?id= and never waits on the
network."""

import json
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock
from urllib.error import HTTPError

from tests import support
from animehub import anicli, anilist, database, franchise, library, mapping, pages, peersync, player, progress, server, settings, streaming, sync
from animehub.config import config


def page_of(start):
    return pages.franchise_page(franchise.build_franchise(start, support.anilist), [], {}, {}, {}, online_ok=False)


def main_labels(page):
    return [(e["id"], e["label"]) for e in page["entries"] if e["group"] == "main"]


class Entries(unittest.TestCase):
    def setUp(self):
        support.use_library(support.case("apothecary"))  # the page looks up saved banners

    def test_main_seasons_and_extras(self):
        page = page_of(161645)
        self.assertEqual(page["title"], "The Apothecary Diaries")
        self.assertEqual(main_labels(page), [(161645, "Season 1"), (176301, "Season 2"), (195516, "Season 3"),
                                             (200927, "3rd Season Part 2")])
        extras = [(e["id"], e["format_label"]) for e in page["entries"] if e["group"] == "extra"]
        self.assertEqual(extras, [(170508, "ONA"), (186148, "ONA"), (218532, "ONA"), (200929, "Movie")])

    def test_labels(self):
        self.assertEqual([label for _, label in main_labels(page_of(16498))][:6],
                         ["Season 1", "Season 2", "Season 3", "Season 3 Part 2", "Final Season", "Final Season Part 2"])
        # "Love is War?" adds nothing worth showing: its place in the line.
        self.assertEqual([label for _, label in main_labels(page_of(101921))][:3],
                         ["Season 1", "Season 2", "Ultra Romantic"])
        self.assertEqual(main_labels(page_of(120377)), [(120377, "Season 1"), (195539, "Season 2")])
        self.assertEqual(main_labels(page_of(97986)), [(97986, "Season 1"), (114745, "The Golden City of the Scorching Sun")])

    def test_lone_entry_keeps_its_title(self):
        """Season 2 opened from search while its franchise is still being
        found is not "Season 1"."""
        page = pages.franchise_page([support.anilist(176301)], [], {}, {}, {}, online_ok=False)
        self.assertEqual(main_labels(page), [(176301, "The Apothecary Diaries Season 2")])

    def test_seasons_with_names_of_their_own(self):
        page = page_of(5081)
        self.assertEqual(page["title"], "Bakemonogatari")
        self.assertEqual([label for _, label in main_labels(page)][:3],
                         ["Bakemonogatari", "Nisemonogatari", "Monogatari Series Second Season"])


    def test_saved_banners_are_read_in_one_go(self):
        """P8-features-6: one connection for the page's banners, not one per
        entry (the page is rebuilt on every poll while it resolves)."""
        entries = franchise.build_franchise(5081, support.anilist)
        self.assertGreater(sum(1 for m in entries if m.get("bannerImage")), 5)
        with mock.patch.object(database, "db", wraps=database.db) as db:
            pages.franchise_page(entries, [], {}, {}, {}, online_ok=False)
        self.assertEqual(db.call_count, 1)


class View(unittest.TestCase):
    """The Apothecary Diaries: Season 1 and E1–E10 of Season 2 on disk."""

    def setUp(self):
        c = support.case("apothecary")
        self.scan = support.match_library(c, support.use_library(c))
        self.bg = {}
        for mod, name in ((streaming, "stream_resolve_async"), (pages, "franchise_build_async"),
                          (mapping, "refresh_entry_art")):
            p = mock.patch.object(mod, name, side_effect=lambda *a, _n=name, **k: self.bg.setdefault(_n, []).append(a or k))
            p.start()
            self.addCleanup(p.stop)
        self.anicli = mock.patch.object(anicli, "anicli_path", return_value="/usr/bin/ani-cli")
        self.anicli.start()
        self.addCleanup(self.anicli.stop)

    def entry(self, page, mid):
        return next(e for e in page["entries"] if e["id"] == mid)

    def test_local_and_online_in_one_list(self):
        page = pages.franchise_view(176301)
        self.assertEqual((page["id"], page["selected"], page["building"]), (161645, 176301, False))
        slots = self.entry(page, 176301)["slots"]
        self.assertEqual([s["number"] for s in slots], list(range(1, 25)))
        self.assertEqual({s["source"] for s in slots[:10]}, {"local"})
        self.assertEqual({s["source"] for s in slots[10:]}, {"online"})
        disk = support.season(support.folder(self.scan, "The Apothecary Diaries"), "Season 2")["episodes"]
        self.assertEqual([s["id"] for s in slots[:10]], [ep["id"] for ep in disk])
        self.assertEqual(slots[10]["id"], "stream:176301:11")
        # A file on disk can still be streamed: the slot keeps both sources.
        self.assertEqual(slots[0]["online"]["id"], "stream:176301:1")

    def test_same_page_from_every_entry(self):
        a, b = pages.franchise_view(161645), pages.franchise_view(200929)
        self.assertEqual(a["entries"], b["entries"])
        self.assertEqual((a["selected"], b["selected"]), (161645, 200929))

    def played(self, eid, *facts):
        with database.db() as c:
            c.execute("INSERT INTO episodes(id, watched, position, duration, last_played) VALUES(?,?,?,?,?)", (eid, *facts))

    def test_deleting_a_file_keeps_what_the_page_says(self):
        """TODO 366: E4 stopped online at 12:48, then finished from the file.
        Deleting the file brought the old online stop point back, and the
        finished season asked to resume E4."""
        ids = [s["id"] for s in self.entry(pages.franchise_view(176301), 176301)["slots"][:4]]
        self.played("stream:176301:4", 1, 768.1, 1434.2, "2026-12-26 19:04:32")
        self.played(ids[3], 1, 1524.3, 1524.3, "2026-12-27 21:00:55")
        self.played(ids[0], 1, 1400, 1400, "2026-12-20 20:00:00")  # never online
        self.played(ids[1], 0, 300, 1400, "2026-12-21 20:00:00")  # half-watched
        facts = lambda: [{k: s[k] for k in ("number", "watched", "position", "duration", "last_played")}
                         for s in self.entry(pages.franchise_view(176301), 176301)["slots"][:4]]
        stats = lambda: library.full_library()["stats"]
        before = facts()
        self.assertEqual(library.delete_episode_files(ids, dry_run=True)["episodes"], 4)
        self.assertEqual(facts(), before)
        was = stats()
        self.assertEqual(library.delete_episode_files(ids)["deleted"], 4)
        self.assertEqual(facts(), before)
        slots = self.entry(pages.franchise_view(176301), 176301)["slots"][:4]
        self.assertEqual([s["local"] for s in slots], [None] * 4)
        now = stats()  # E4 had a row for each source: it counts once now, and no episode counts twice
        self.assertEqual(was["episodes_watched"], 3)
        self.assertEqual(now["episodes_watched"], 2)
        self.assertLessEqual(now["minutes"], was["minutes"])
        history = [h["id"] for h in library.full_library()["history"]]
        self.assertEqual(len(history), len(set(history)))
        with database.db() as c:  # a new download of the same file is still watched
            self.assertEqual(c.execute("SELECT watched FROM episodes WHERE id=?", (ids[0],)).fetchone()[0], 1)
            self.assertIsNone(c.execute("SELECT 1 FROM episodes WHERE id='stream:176301:3'").fetchone())  # never touched

    def test_deleting_without_an_online_copy_keeps_the_files_row(self):
        eid = self.entry(pages.franchise_view(176301), 176301)["slots"][0]["id"]
        self.played(eid, 0, 300, 1400, "2026-12-21 20:00:00")
        with mock.patch.object(anicli, "anicli_path", return_value=None):
            self.assertEqual(library.delete_episode_files([eid])["deleted"], 1)
        with database.db() as c:
            self.assertEqual(c.execute("SELECT watched, position, last_played FROM episodes WHERE id=?", (eid,)).fetchone(),
                             (0, 300, "2026-12-21 20:00:00"))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM episodes WHERE id LIKE 'stream:%'").fetchone()[0], 0)

    def test_watched_from_either_source(self):
        disk = support.season(support.folder(self.scan, "The Apothecary Diaries"), "Season 2")["episodes"]
        with database.db() as c:
            c.execute("INSERT INTO episodes(id, watched, position, duration, last_played)"
                      " VALUES('stream:176301:3', 1, 0, 1400, '2026-10-01 20:00:00')")
            c.execute("INSERT INTO episodes(id, watched, position, duration, last_played)"
                      " VALUES(?, 0, 300, 1400, '2026-10-02 20:00:00')", (disk[3]["id"],))
        slots = self.entry(pages.franchise_view(176301), 176301)["slots"]
        self.assertTrue(slots[2]["watched"])
        self.assertEqual((slots[3]["watched"], slots[3]["position"]), (False, 300))

    def test_opening_an_entry_fetches_in_the_background(self):
        pages.franchise_view(176301)
        self.assertEqual(self.bg["stream_resolve_async"], [(176301,)])
        deadline = time.time() + 2
        while "refresh_entry_art" not in self.bg and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.bg.get("refresh_entry_art"), [{"ids": {176301}}])

    def test_without_ani_cli_only_files(self):
        self.anicli.stop()
        with mock.patch.object(anicli, "anicli_path", return_value=None):
            page = pages.franchise_view(176301)
        self.assertEqual([s["source"] for s in self.entry(page, 176301)["slots"]], ["local"] * 10)
        self.assertEqual(self.entry(page, 195516)["slots"], [])
        self.assertFalse(self.entry(page, 195516)["online"]["available"])
        self.anicli.start()

    def test_unknown_entry_is_built_in_the_background(self):
        page = pages.franchise_view(999999)
        self.assertEqual((page["building"], page["entries"]), (True, []))
        self.assertEqual(self.bg["franchise_build_async"], [(999999,)])

    def test_stored_entry_shows_while_its_franchise_builds(self):
        with database.db() as c:
            c.execute("INSERT INTO media(id, data, ts) VALUES(21281, ?, 0)", (json.dumps(support.anilist(21281)),))
        page = pages.franchise_view(21281)
        self.assertEqual((page["building"], [e["id"] for e in page["entries"]]), (True, [21281]))

    def test_tiles_know_their_folder_season(self):
        local = self.entry(pages.franchise_view(176301), 176301)["slots"][0]["local"]
        show = support.folder(self.scan, "The Apothecary Diaries")
        self.assertEqual((local["show_id"], local["season"], local["season_label"]),
                         (show["id"], mapping.season_key(support.season(show, "Season 2")), "Season 2"))

    def test_marking_writes_every_source(self):
        r = pages.entry_watched(176301, True, [3, 11])
        self.assertEqual(r["episodes"], 2)
        disk = support.season(support.folder(self.scan, "The Apothecary Diaries"), "Season 2")["episodes"]
        self.assertEqual(sorted(r["ids"]), sorted([disk[2]["id"], "stream:176301:3", "stream:176301:11"]))
        slots = self.entry(pages.franchise_view(176301), 176301)["slots"]
        self.assertEqual([x["number"] for x in slots if x["watched"]], [3, 11])
        pages.entry_watched(176301, False)
        self.assertFalse(any(x["watched"] for x in self.entry(pages.franchise_view(176301), 176301)["slots"]))

    def test_marking_syncs_the_entry(self):
        sent = []
        cache = {"entries": [{"id": 176301, "progress": 0, "episodes": 24}]}
        with mock.patch.object(anilist, "anilist_connected", return_value=True), \
                mock.patch.object(settings, "automation_enabled", return_value=False), \
                mock.patch.object(anilist, "anilist_cache_read", return_value=cache), \
                mock.patch.object(sync, "outbox_pending_for", return_value=0), \
                mock.patch.object(sync, "outbox_enqueue", side_effect=lambda mid, patch=None, **kw: sent.append((mid, patch))):
            self.assertEqual(pages.entry_watched(176301, True, [1, 2, 13])["synced"], {"progress": 13})
        self.assertEqual(sent, [(176301, {"progress": 13})])

    def test_marking_a_repeating_entry_sends_the_episode_not_the_old_finale(self):
        # P8-features-2: Rewatching set on AniList, no local run; the first
        # run's marks are all here. Like the folder page: E3 sends 3.
        pages.entry_watched(176301, True, list(range(1, 11)))
        sent = []
        cache = {"entries": [{"id": 176301, "status": "REPEATING", "progress": 2, "episodes": 24}]}
        with mock.patch.object(anilist, "anilist_connected", return_value=True), \
                mock.patch.object(settings, "automation_enabled", return_value=False), \
                mock.patch.object(anilist, "anilist_cache_read", return_value=cache), \
                mock.patch.object(sync, "outbox_pending_for", return_value=0), \
                mock.patch.object(sync, "outbox_enqueue", side_effect=lambda mid, patch=None, **kw: sent.append((mid, patch))):
            self.assertEqual(pages.entry_watched(176301, True, [3])["synced"], {"progress": 3})
        self.assertEqual(sent, [(176301, {"progress": 3})])

    def test_library_cards_know_their_franchise(self):
        cards = franchise.tag_franchises([{"id": 200929}, {"id": "folder", "media_id": 176301}, {"id": "x", "media_id": None}])
        self.assertEqual([(c["media_id"], c["franchise_id"]) for c in cards],
                         [(200929, 161645), (176301, 161645), (None, None)])

    def test_autoplay_follows_the_page(self):
        """The last file of Season 1 → Season 2's first file; the last file
        of Season 2 → its first episode not on disk, online; the last of
        Season 2 → Season 3."""
        show = support.folder(self.scan, "The Apothecary Diaries")
        s1, s2 = (support.season(show, f"Season {i}")["episodes"] for i in (1, 2))
        self.assertEqual(player.next_up(s1[-1]["id"])["id"], s2[0]["id"])
        self.assertEqual(player.next_up(s2[-1]["id"])["id"], "stream:176301:11")
        self.assertEqual(player.next_up("stream:176301:11")["id"], "stream:176301:12")
        s3 = self.entry(pages.franchise_view(195516), 195516)["slots"]
        self.assertEqual(player.next_up("stream:176301:24")["id"], s3[0]["id"] if s3 else None)

    def test_online_chain_stays_online(self):
        """TODO 262 (Elias): an episode watched online goes on online, in the
        show's Sub/Dub, even where the next one is on disk too; a file goes
        on with the file. Only a show page click picks the file."""
        show = support.folder(self.scan, "The Apothecary Diaries")
        disk = support.season(show, "Season 2")["episodes"]
        self.assertEqual(player.next_up("stream:176301:2"), {"id": "stream:176301:3", "source": "online",
                                                            "show": "The Apothecary Diaries", "label": "Season 2 · E3"})
        self.assertEqual(player.next_up(disk[1]["id"]), {"id": disk[2]["id"], "source": "local"})
        menu = player.episode_menu("stream:176301:2")
        self.assertTrue(menu and all(x["id"].startswith("stream:") and x["online"] for x in menu))
        self.assertIn(disk[2]["id"], [x["id"] for x in player.episode_menu(disk[1]["id"])])

    def test_resume_follows_latest_source_across_disk_and_online(self):
        """A slot's stop point from online playback resumes when playing the
        disk file (and vice versa), matching the Resume at label on the menu."""
        show = support.folder(self.scan, "The Apothecary Diaries")
        local_id = support.season(show, "Season 2")["episodes"][1]["id"]
        online_id = "stream:176301:2"
        with database.db() as c:
            c.execute("INSERT OR REPLACE INTO episodes(id,watched,position,duration,last_played) VALUES(?,?,?,?,?)",
                      (local_id, 1, 0, 1440, "2026-11-20T10:00:00Z"))
            c.execute("INSERT OR REPLACE INTO episodes(id,watched,position,duration,last_played) VALUES(?,?,?,?,?)",
                      (online_id, 0, 945, 1485, "2026-11-22T22:00:00Z"))
        self.assertEqual(player.resume_seconds(local_id), 945)
        self.assertEqual(player.resume_seconds(online_id), 945)
        self.assertEqual(player.resume_seconds(local_id, from_start=True), 0)
        # Newer disk stop point takes over for online playback too.
        with database.db() as c:
            c.execute("UPDATE episodes SET position=?, duration=?, last_played=? WHERE id=?",
                      (1100, 1440, "2026-11-22T23:00:00Z", local_id))
        self.assertEqual(player.resume_seconds(online_id), 1100)

    def test_autoplay_never_skips_ahead(self):
        """Without ani-cli, Season 2's missing episodes can't play: the
        chain stops instead of jumping to whatever comes next on disk."""
        show = support.folder(self.scan, "The Apothecary Diaries")
        with mock.patch.object(anicli, "anicli_path", return_value=None):
            self.assertIsNone(player.next_up(support.season(show, "Season 2")["episodes"][-1]["id"])["id"])

    def test_next_up_names_the_source(self):
        """TODO 10: what plays next and from where — a file, online, or
        nothing playable (the chain stops). Crossing seasons flags next_season."""
        show = support.folder(self.scan, "The Apothecary Diaries")
        s1, s2 = (support.season(show, f"Season {i}")["episodes"] for i in (1, 2))
        self.assertEqual(player.next_up(s1[-1]["id"]), {"id": s2[0]["id"], "source": "local", "next_season": True})
        self.assertEqual(player.next_up(s2[-1]["id"]), {"id": "stream:176301:11", "source": "online",
                                                       "show": "The Apothecary Diaries", "label": "Season 2 · E11"})
        with mock.patch.object(anicli, "anicli_path", return_value=None):
            self.assertEqual(player.next_up(s2[-1]["id"]), {"id": None, "source": "missing"})

    def test_file_into_online_waits_for_the_user(self):
        """TODO 10: the last file finishing never starts ani-cli by itself —
        it leaves a prompt for the hub; Continue (any play) clears it.
        Intra-season file→file and online→online still autoplay; crossing
        seasons pauses for the completion popup instead."""
        show = support.folder(self.scan, "The Apothecary Diaries")
        s1, s2 = (support.season(show, f"Season {i}")["episodes"] for i in (1, 2))
        player.dismiss_next_prompt()
        with mock.patch.object(player, "start_play") as play:
            player.autoplay_next(s2[-1]["id"])
            play.assert_not_called()
            ask = player.next_prompt()
            self.assertEqual((ask["id"], ask["label"], ask["show"]),
                             ("stream:176301:11", "Season 2 · E11", "The Apothecary Diaries"))
            player.autoplay_next(s1[0]["id"])  # intra-season file → file: no question
            play.assert_called_once_with(s1[1]["id"], 0)
            player.autoplay_next("stream:176301:11")  # online → online: no question
            play.assert_called_with("stream:176301:12", 0)
        with mock.patch.object(streaming, "start_stream", return_value={"ok": True}):
            player.start_play("stream:176301:11")
        self.assertIsNone(player.next_prompt())

    def test_season_end_stops_autoplay_and_feeds_completion_popup(self):
        """End of a season pauses instead of auto-playing the next season,
        attaches the next season's first episode to the completion popup
        (local and online parity), and still pre-warms online sequels."""
        show = support.folder(self.scan, "The Apothecary Diaries")
        s1, s2 = (support.season(show, f"Season {i}")["episodes"] for i in (1, 2))
        player.dismiss_next_prompt()
        with progress._completion_lock:
            progress._completion_pending.clear()
            progress._completion_next.clear()
        self.addCleanup(lambda: (progress._completion_pending.clear(), progress._completion_next.clear()))

        # Crossing Season 1 → Season 2 (disk) never autoplays or opens next_prompt.
        with mock.patch.object(player, "start_play") as play:
            player.autoplay_next(s1[-1]["id"])
            play.assert_not_called()
            self.assertIsNone(player.next_prompt())

        # Completion popup carries Season 2 E1 for the Continue button.
        progress.completion_for_episode(s1[-1]["id"])
        pending = progress.pending_completion_payload()
        self.assertEqual(pending["media_id"], 161645)
        self.assertEqual(pending["next"]["id"], s2[0]["id"])
        self.assertEqual(pending["next"]["source"], "local")
        self.assertEqual(pending["next"]["media_id"], 176301)
        self.assertEqual(pending["next"]["number"], 1)
        progress._dismiss_completion(pending["media_id"], pending["count"])
        self.assertNotIn((pending["media_id"], pending["count"]), progress._completion_next)

        # Online parity: Season 2 set to Online still stops autoplay, still
        # pre-warms Season 2 E1 online, and gives Continue the stream id.
        streaming.source_pref_set(176301, "online")
        self.addCleanup(streaming.source_pref_set, 176301, "local")
        with mock.patch.object(player, "start_play") as play:
            player.autoplay_next(s1[-1]["id"])
            play.assert_not_called()
            self.assertIsNone(player.next_prompt())
        with mock.patch.object(streaming, "prepare_episode") as prep:
            streaming.prepare_after(s1[-1]["id"])
        prep.assert_called_once_with("stream:176301:1")
        progress.completion_for_episode(s1[-1]["id"])
        pending2 = progress.pending_completion_payload()
        self.assertEqual(pending2["next"]["id"], "stream:176301:1")
        self.assertEqual(pending2["next"]["source"], "online")
        progress._dismiss_completion(pending2["media_id"], pending2["count"])

    def test_downloads_join_the_season_folder(self):
        eps, home = streaming.entry_files(self.scan, 176301)
        self.assertEqual(sorted(eps), list(range(1, 11)))
        self.assertEqual(home, config.LIBRARY / "The Apothecary Diaries" / "Season 2")
        self.assertEqual(streaming.entry_files(self.scan, 195516), ({}, None))

    def test_unaired_entry_gets_no_online_episodes(self):
        """"3rd Season Part 2" hasn't aired. An automatic link older
        versions made for it (to another show's episodes) is dropped, and
        no new one is looked for; a link the user chose stays."""
        def link(mid, by):
            with database.db() as c:
                c.execute("""INSERT INTO stream_links(media_id, query, title, idx, mode, episodes, episodes_ts,
                             meta, matched_by) VALUES(?,?,?,1,'sub',?,?, '{}', ?)""",
                          (mid, "x", "x", json.dumps([str(n) for n in range(1, 13)]), 9e9, by))
        link(200927, "auto")
        page = pages.franchise_view(200927)
        self.assertEqual(self.entry(page, 200927)["slots"], [])
        self.assertIsNone(streaming.stream_link_get(200927))
        self.assertNotIn("stream_resolve_async", self.bg)
        link(200929, "user")
        self.assertEqual(len(self.entry(pages.franchise_view(200929), 200929)["slots"]), 12)

    def test_unaired_entry_never_matches(self):
        m = support.anilist(200927)
        self.assertFalse(streaming._count_fits([str(n) for n in range(1, 13)], m))
        self.assertTrue(streaming._count_fits([str(n) for n in range(1, 25)], support.anilist(176301)))

    def test_endpoint(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]
        p = mock.patch.object(config, "PORT", port)  # the Host check
        p.start()
        self.addCleanup(p.stop)
        base = "http://127.0.0.1:%d" % port
        with urllib.request.urlopen(base + "/api/franchise?id=176301") as r:
            self.assertEqual(json.loads(r.read())["selected"], 176301)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/api/franchise?id=x")
        self.assertEqual(e.exception.code, 400)
        e.exception.close()


class Unavailable(unittest.TestCase):
    """AniList unreachable and nothing stored for the entry (TODO 57): the
    page says so instead of building forever, so the UI can fall back to
    the folder; a later open tries AniList again."""

    def setUp(self):
        support.use_library(support.case("apothecary"))
        pages._build_failed.clear()
        self.addCleanup(pages._build_failed.clear)
        self.down = HTTPError("https://graphql.anilist.co", 403, "Forbidden", None, None)

    def build(self, mid):
        pages.franchise_build_async(mid)
        for _ in range(500):
            if mid not in pages._building:
                return
            time.sleep(0.01)
        self.fail("the build never finished")

    def test_failed_build_is_unavailable(self):
        with mock.patch.object(franchise, "build_franchise", side_effect=self.down):
            self.build(999998)
            page = pages.franchise_view(999998)
        self.assertEqual((page["building"], page["entries"]), (True, []))
        self.assertEqual(page["unavailable"], "AniList is unreachable right now — try again later.")

    def test_building_is_not_unavailable(self):
        with mock.patch.object(pages, "franchise_build_async"):
            self.assertIsNone(pages.franchise_view(999997)["unavailable"])

    def test_tries_again_after_a_while(self):
        with mock.patch.object(franchise, "build_franchise", side_effect=self.down):
            self.build(999996)
        with mock.patch.object(franchise, "build_franchise", return_value=[]) as fetch:
            pages.franchise_build_async(999996)
            fetch.assert_not_called()
            pages._build_failed[999996] = (time.time() - pages.BUILD_RETRY, "older")
            self.build(999996)
            fetch.assert_called_once()
        self.assertNotIn(999996, pages._build_failed)

    def test_failed_freshen_and_resolve_back_off(self):
        """A failing stream_refresh or stream_autolink must not re-spawn on every
        400 ms frLoad poll."""
        pages._freshen_failed.clear()
        streaming._resolve_failed.clear()
        self.addCleanup(pages._freshen_failed.clear)
        self.addCleanup(pages._freshen_error.clear)
        self.addCleanup(streaming._resolve_failed.clear)
        with mock.patch.object(anicli, "anicli_path", return_value="/x/ani-cli"), \
                mock.patch.object(settings, "site_ok", return_value=True):
            with mock.patch.object(streaming, "stream_refresh", side_effect=anicli.AniCliError("down")) as ref:
                pages.stream_freshen_async(888001)
                for _ in range(200):
                    if 888001 not in pages._freshening:
                        break
                    time.sleep(0.01)
                pages.stream_freshen_async(888001)
                time.sleep(0.03)
                self.assertEqual(ref.call_count, 1)
                self.assertIn(888001, pages._freshen_failed)
                self.assertEqual(pages._freshen_error[888001][1], "down")  # the show page says why (TODO 323)
            pages._freshen_failed[888001] = time.time() - pages.FRESHEN_RETRY
            with mock.patch.object(streaming, "stream_refresh", return_value={"ok": True}) as ref:
                pages.stream_freshen_async(888001)
                for _ in range(200):
                    if 888001 not in pages._freshening:
                        break
                    time.sleep(0.01)
                self.assertEqual(ref.call_count, 1)
                self.assertNotIn(888001, pages._freshen_failed)
                self.assertNotIn(888001, pages._freshen_error)

            with mock.patch.object(streaming, "stream_link_get", return_value=None), \
                    mock.patch.object(streaming, "stream_missed_ids", return_value=set()), \
                    mock.patch.object(streaming, "stream_autolink", side_effect=anicli.AniCliError("down")) as auto:
                streaming.stream_resolve_async(888002)
                for _ in range(200):
                    if 888002 not in streaming._resolving:
                        break
                    time.sleep(0.01)
                streaming.stream_resolve_async(888002)
                time.sleep(0.03)
                self.assertEqual(auto.call_count, 1)
                self.assertIn(888002, streaming._resolve_failed)
            streaming._resolve_failed[888002] = time.time() - streaming.RESOLVE_RETRY
            with mock.patch.object(streaming, "stream_link_get", return_value=None), \
                    mock.patch.object(streaming, "stream_missed_ids", return_value=set()), \
                    mock.patch.object(streaming, "stream_autolink", return_value={"media_id": 888002}) as auto:
                streaming.stream_resolve_async(888002)
                for _ in range(200):
                    if 888002 not in streaming._resolving:
                        break
                    time.sleep(0.01)
                self.assertEqual(auto.call_count, 1)
                self.assertNotIn(888002, streaming._resolve_failed)


class Unmapped(unittest.TestCase):
    def test_autoplay_walks_an_unmatched_folder(self):
        scan = support.use_library(support.case("unmatched"))
        library.merge_db(scan)
        eps = scan[0]["seasons"][0]["episodes"]
        self.assertEqual(player.next_up(eps[0]["id"])["id"], eps[1]["id"])
        self.assertIsNone(player.next_up(eps[1]["id"])["id"])

    def test_absolute_numbered_season_is_no_download_folder(self):
        """AoT's Season 2 folder counts 26–37: a download saved as
        "Episode 1" there would read as season 1."""
        c = support.case("aot")
        scan = support.match_library(c, support.use_library(c))
        self.assertEqual(sorted(streaming.entry_files(scan, 20958)[0]), list(range(1, 13)))
        self.assertIsNone(streaming.entry_files(scan, 20958)[1])


class OnlineOnly(unittest.TestCase):
    def test_online_only_show_syncs_its_release(self):
        """A release watched online only (no folder) is its own entry for
        progress sync and completion."""
        link = {"media_id": 5, "episodes": ["1", "2", "2.5"], "meta": {"episodes": 12}, "title": "x",
                "query": "x", "mode": "sub", "episodes_ts": 0}
        show = streaming._stream_show(link, {}, None)
        units = mapping.release_units(streaming.trackable(show))
        self.assertEqual([(u["media_id"], [n for _, n in u["eps"]], u["total"]) for u in units], [(5, [1, 2], 12)])


class WatchOrder(unittest.TestCase):
    def entry(self, mid, year, fmt="TV", edges=()):
        return {"id": mid, "title": {"romaji": f"Show {mid}"}, "format": fmt, "status": "FINISHED",
                "startDate": {"year": year},
                "relations": {"edges": [{"relationType": r, "node": {"type": "ANIME", "format": "TV", **n}}
                                        for r, n in edges]}}

    def test_series_beats_its_movie_version(self):
        # Demon Slayer: Season 1's sequels are the movie and its TV cut.
        rows = pages.watch_order([
            self.entry(1, 2019, edges=[("SEQUEL", {"id": 2}), ("SEQUEL", {"id": 3})]),
            self.entry(2, 2020, "MOVIE", edges=[("SEQUEL", {"id": 4}), ("ALTERNATIVE", {"id": 3})]),
            self.entry(3, 2021, edges=[("ALTERNATIVE", {"id": 2})]),
            self.entry(4, 2021, edges=[("PREQUEL", {"id": 3})])])
        # The series is the main story; its movie sits small beside it.
        self.assertEqual([(r["id"], r["main"], r["note"]) for r in rows],
                         [(1, True, None), (3, True, None), (2, False, "Other version"), (4, True, None)])

    def test_movie_without_a_series_stays_in_the_story(self):
        rows = pages.watch_order([self.entry(1, 2012, edges=[("SEQUEL", {"id": 2})]),
                                  self.entry(2, 2017, "MOVIE", edges=[("SEQUEL", {"id": 3})]), self.entry(3, 2018)])
        self.assertEqual([r["id"] for r in rows if r["main"]], [1, 2, 3])

    def test_extras_follow_what_they_link_to_not_their_date(self):
        spin = {"id": 9, "startDate": {"year": 2015}, "title": {"english": "Spin"},
                "coverImage": {"extraLarge": "/spin.jpg"}}
        rows = pages.watch_order([
            self.entry(1, 2013, edges=[("SEQUEL", {"id": 2}), ("SUMMARY", {"id": 3}), ("SPIN_OFF", spin)]),
            self.entry(2, 2014, edges=[("SIDE_STORY", {"id": 5})]),
            self.entry(3, 2020, "SPECIAL"),
            self.entry(5, 2010, "OVA"),
            self.entry(6, 2011, "OVA", edges=[("PARENT", {"id": 5})]),
            self.entry(7, 2012, "OVA")])
        self.assertEqual([(r["id"], r["note"]) for r in rows],
                         [(1, None), (3, "Recap"), (2, None), (5, "Side story"), (6, None), (7, None), (9, "Spin-off")])
        self.assertEqual((rows[-1]["poster"], rows[-1]["on_page"]), ("/spin.jpg", False))

    def test_on_the_page(self):
        page = page_of(161645)
        self.assertEqual({r["id"] for r in page["order"] if r["on_page"]}, {e["id"] for e in page["entries"]})


class Pure(unittest.TestCase):
    def setUp(self):
        c = support.case("apothecary")
        self.scan = support.match_library(c, support.use_library(c))
        self.entries = franchise.franchise_of(161645)[1]

    def slots(self, mid, **kw):
        page = pages.franchise_page(self.entries, self.scan, kw.get("links", {}), {}, kw.get("arts", {}),
                                  True, kw.get("missed", frozenset()))
        return next(e for e in page["entries"] if e["id"] == mid)["slots"]

    def test_linked_episode_list_wins(self):
        link = {"media_id": 176301, "episodes": ["1", "2", "12.5"], "mode": "sub"}
        slots = self.slots(176301, links={176301: link})
        self.assertEqual([s["number"] for s in slots], list(range(1, 11)) + [12.5])
        self.assertEqual(slots[-1]["id"], "stream:176301:12.5")

    def test_no_online_match(self):
        self.assertEqual([s["source"] for s in self.slots(176301, missed={176301})], ["local"] * 10)

    def test_stills_and_titles(self):
        slots = self.slots(176301, arts={176301: {"thumbs": {"11": "/epimg/z176301.11.jpg"}, "titles": {"1": "t"}}})
        self.assertEqual((slots[0]["title"], slots[10]["thumb"]), ("t", "/epimg/z176301.11.jpg"))

    def test_other_local_files(self):
        c = support.case("aot")
        scan = support.match_library(c, support.use_library(c))
        page = pages.franchise_page(franchise.franchise_of(16498)[1], scan, {}, {}, {}, False)
        self.assertEqual([(o["label"], len(o["episodes"])) for o in page["other_local"]], [("Specials", 3)])


class SourcePreferenceAndModeSwitch(unittest.TestCase):
    """TODO 324: Disk | Online switch on downloaded shows, Settings rule on
    Sub/Dub switch, and auto-linking Sub/Dub on first open."""

    def setUp(self):
        c = support.case("apothecary")
        self.scan = support.match_library(c, support.use_library(c))
        for mod, name in ((streaming, "stream_resolve_async"), (pages, "franchise_build_async"),
                          (mapping, "refresh_entry_art")):
            p = mock.patch.object(mod, name)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(anicli, "anicli_path", return_value="/usr/bin/ani-cli")
        p.start()
        self.addCleanup(p.stop)
        # S7-1: the switch probes one episode for a real source
        p = mock.patch.object(anicli, "anicli_has_source", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def _seed_link(self, mid=176301, mode="sub", count=24):
        with database.db() as c:
            c.execute("""INSERT OR REPLACE INTO stream_links
                         (media_id, query, title, idx, mode, episodes, episodes_ts, meta, updated_at, matched_by)
                         VALUES(?, 'apothecary', 'Apothecary S2', 1, ?, ?, ?, '{}', '2026-12-21T00:00:00Z', 'auto')""",
                      (mid, mode, json.dumps([str(n) for n in range(1, count + 1)]), time.time()))

    def entry(self, page, mid):
        return next(e for e in page["entries"] if e["id"] == mid)

    def test_prefer_online_flips_slot_ids_prepare_and_season_cross(self):
        self._seed_link(176301, "dub")
        show = support.folder(self.scan, "The Apothecary Diaries")
        s1 = support.season(show, "Season 1")["episodes"]
        s2 = support.season(show, "Season 2")["episodes"]

        # Default: Disk wins for E1-E10
        page = pages.franchise_view(176301)
        e = self.entry(page, 176301)
        self.assertEqual(e["online"]["source"], "local")
        self.assertEqual(e["slots"][0]["source"], "local")
        self.assertEqual(e["slots"][0]["id"], s2[0]["id"])

        # Switch to Online: E1-E10 now play stream ids while keeping local metadata
        streaming.source_pref_set(176301, "online")
        page = pages.franchise_view(176301)
        e = self.entry(page, 176301)
        self.assertEqual(e["online"]["source"], "online")
        self.assertEqual({s["source"] for s in e["slots"][:10]}, {"online"})
        self.assertEqual(e["slots"][0]["id"], "stream:176301:1")
        self.assertEqual(e["slots"][0]["local"]["id"], s2[0]["id"])

        # prepare_next_slot warms the online episode even though E1 is on disk
        with mock.patch.object(streaming, "prepare_page") as prep:
            pages.prepare_next_slot(page, 176301)
        prep.assert_called_once_with("stream:176301:1")

        # Crossing from Season 1 on disk into Season 2 set to Online plays Online
        self.assertEqual(player.next_up(s1[-1]["id"])["id"], "stream:176301:1")
        # Playing a Season 2 disk file directly still continues on disk
        self.assertEqual(player.next_up(s2[0]["id"])["id"], s2[1]["id"])

        # Switch back to Disk
        streaming.source_pref_set(176301, "local")
        e = self.entry(pages.franchise_view(176301), 176301)
        self.assertEqual(e["online"]["source"], "local")
        self.assertEqual(e["slots"][0]["id"], s2[0]["id"])

    def test_mode_switch_flips_downloaded_show_to_online_and_back_to_disk(self):
        self._seed_link(176301, "sub")
        self.assertEqual(settings.stream_mode_switch(), "online")

        # Sub -> Dub on local Sub files switches playback to Online
        with mock.patch.object(streaming, "stream_refresh", return_value={"ok": True, "episodes": 24}):
            r = streaming.stream_switch_mode(176301, "dub")
        self.assertEqual(r, {"ok": True, "mode": "dub", "episodes": 24, "source": "online", "source_changed": True})
        self.assertEqual(streaming.source_pref_get(176301), "online")

        # Dub -> Sub returns to Disk because local files match Sub
        with mock.patch.object(streaming, "stream_refresh", return_value={"ok": True, "episodes": 24}):
            r = streaming.stream_switch_mode(176301, "sub")
        self.assertEqual(r, {"ok": True, "mode": "sub", "episodes": 24, "source": "local", "source_changed": True})
        self.assertEqual(streaming.source_pref_get(176301), "local")

        # Failed switch leaves both mode and source preference untouched
        with mock.patch.object(streaming, "stream_refresh", return_value={"error": "empty"}):
            r = streaming.stream_switch_mode(176301, "dub")
        self.assertIn("error", r)
        self.assertEqual(streaming.stream_link_get(176301)["mode"], "sub")
        self.assertEqual(streaming.source_pref_get(176301), "local")

    def test_mode_switch_respects_stay_on_disk_setting(self):
        self._seed_link(176301, "sub")
        settings.set_setting("stream_mode_switch", "local")
        with mock.patch.object(streaming, "stream_refresh", return_value={"ok": True, "episodes": 24}):
            r = streaming.stream_switch_mode(176301, "dub")
        self.assertEqual(r, {"ok": True, "mode": "dub", "episodes": 24, "source": "local", "source_changed": False})
        self.assertEqual(streaming.source_pref_get(176301), "local")

    def test_mode_switch_autolinks_unlinked_show_on_first_open(self):
        self.assertIsNone(streaming.stream_link_get(176301))

        def fake_autolink(mid):
            self._seed_link(mid, "sub")
            return streaming.stream_link_get(mid)

        with mock.patch.object(streaming, "stream_autolink", side_effect=fake_autolink) as auto, \
                mock.patch.object(streaming, "stream_refresh", return_value={"ok": True, "episodes": 24}):
            r = streaming.stream_switch_mode(176301, "dub")
        auto.assert_called_once_with(176301)
        self.assertTrue(r["ok"])
        self.assertEqual((r["mode"], r["source"], r["source_changed"]), ("dub", "online", True))

    def test_peersync_episode_for_slot_respects_source_pref(self):
        disk_id = support.season(support.folder(self.scan, "The Apothecary Diaries"), "Season 2")["episodes"][0]["id"]
        self.assertEqual(peersync.episode_for_slot("176301:1"), disk_id)
        streaming.source_pref_set(176301, "online")
        self.assertEqual(peersync.episode_for_slot("176301:1"), "stream:176301:1")
        self.assertEqual(peersync.episode_for_slot("176301:1", online=False), disk_id)

    def test_http_stream_source_and_mode_switch_setting_routes(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]
        p = mock.patch.object(config, "PORT", port)
        p.start()
        self.addCleanup(p.stop)
        base = "http://127.0.0.1:%d" % port

        def post(path, body):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read())

        res = post("/api/stream/source", {"media_id": 176301, "source": "online"})
        self.assertEqual(res, {"ok": True, "media_id": 176301, "source": "online"})
        with urllib.request.urlopen(base + "/api/franchise?id=176301") as r:
            page = json.loads(r.read())
        self.assertEqual(self.entry(page, 176301)["online"]["source"], "online")
        with urllib.request.urlopen(base + "/api/library") as r:
            lib = json.loads(r.read())
        self.assertEqual(lib["source_prefs"]["176301"]["source"], "online")

        # Settings route accepts stream_mode_switch
        post("/api/settings", {"stream_mode_switch": "local"})
        with urllib.request.urlopen(base + "/api/settings") as r:
            st = json.loads(r.read())
        self.assertEqual(st["stream"]["mode_switch"], "local")

        # Validation rejects bogus values
        for path, body in (("/api/stream/source", {"media_id": 176301, "source": "bogus"}),
                           ("/api/stream/source", {"media_id": 0, "source": "online"}),
                           ("/api/settings", {"stream_mode_switch": "nope"})):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req)
            self.assertEqual(e.exception.code, 400)
            e.exception.close()


if __name__ == "__main__":
    unittest.main()
