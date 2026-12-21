"""Findings of the post-v0.6 code review (TODO 313): online matching, season
map / matcher, library scanner, playback / subtitles / skips, AniList sync /
outbox / reconcile, remote pairing and phone relay hardening."""

from tests import support

import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from animehub import (
    anicli, anilist, database, franchise, library, mapping, metadata,
    pages, phoneplay, player, progress, remote, server, skips, streaming,
    subtitles, sync, tracks,
)
from animehub.config import config


class SameTitleResults(unittest.TestCase):
    """Remakes share a title ("Berserk" 1997 and 2016): the second result
    can be found, linked and played by its own position."""

    MENU = "1 Berserk\n2 Berserk\n3 Berserk: The Golden Age Arc\n"

    def answer(self, link):
        sh = shutil.which("sh")
        if not sh:
            self.skipTest("no sh")
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        helper = os.path.join(d, "menu.sh")
        with open(helper, "wb") as f:
            f.write(anicli.ANICLI_MENU_SH.encode())
        env = {k: v for k, v in os.environ.items() if not k.startswith("HUB_ANICLI_")}
        env.update((k, v) for k, v in anicli.anicli_env(link).items() if k.startswith("HUB_ANICLI_"))
        out = subprocess.run([sh, helper, "Select anime: "], input=self.MENU, capture_output=True,
                             text=True, env=env, timeout=10)
        return out.stdout.strip()

    def test_the_helper_picks_the_links_position_among_equal_titles(self):
        self.assertEqual(self.answer({"query": "Berserk", "title": "Berserk", "idx": 2}), "2 Berserk")

    def test_a_moved_result_is_still_found_by_title(self):
        self.assertEqual(self.answer({"query": "Berserk", "title": "Berserk", "idx": 3}), "1 Berserk")

    def test_a_link_without_a_title_goes_by_position(self):
        self.assertEqual(self.answer({"query": "Berserk", "title": None, "idx": 3}),
                         "3 Berserk: The Golden Age Arc")

    def test_the_second_same_titled_result_is_probed_and_linked(self):
        m = {"title": {"english": "Berserk", "romaji": "Berserk"}, "synonyms": [], "format": "TV",
             "status": "FINISHED", "episodes": 12}
        results = {"results": [{"index": 1, "title": "Berserk"}, {"index": 2, "title": "Berserk"}]}

        def episodes(link):
            return [str(n) for n in range(1, (26 if link["idx"] == 1 else 13))]
        with mock.patch.object(streaming.anicli, "anicli_search", return_value=results), \
             mock.patch.object(streaming.anicli, "anicli_episodes", side_effect=episodes):
            found = streaming.stream_match(m)
        self.assertEqual(found[1:3], ("Berserk", 2))


class FailedProbesAreNoVerdict(unittest.TestCase):
    def test_every_episode_probe_failing_raises_instead_of_a_miss(self):
        m = {"title": {"english": "Show", "romaji": "Show"}, "synonyms": [], "format": "TV",
             "status": "FINISHED", "episodes": 12}
        results = {"results": [{"index": 1, "title": "Show"}, {"index": 2, "title": "Show!"}]}
        with mock.patch.object(streaming.anicli, "anicli_search", return_value=results), \
             mock.patch.object(streaming.anicli, "anicli_episodes",
                               side_effect=anicli.AniCliError("ani-cli: Blocked by cloudflare.")):
            with self.assertRaises(anicli.AniCliError):
                streaming.stream_match(m)

    def test_a_list_that_was_read_and_does_not_fit_is_still_a_miss(self):
        m = {"title": {"english": "Show", "romaji": "Show"}, "synonyms": [], "format": "TV",
             "status": "FINISHED", "episodes": 12}
        results = {"results": [{"index": 1, "title": "Show"}]}
        with mock.patch.object(streaming.anicli, "anicli_search", return_value=results), \
             mock.patch.object(streaming.anicli, "anicli_episodes", return_value=["1", "2"]):
            self.assertIsNone(streaming.stream_match(m))


class SeasonMap(unittest.TestCase):
    def scan(self, base, name, library):
        c = dict(support.case(base))
        c["name"] = name
        c["library"] = library
        return support.use_library(c)

    def test_a_guessed_recap_number_never_moves_the_next_season(self):
        scan = self.scan("made-in-abyss", "mia-recap-313", [
            {"dir": "Made in Abyss/Season 1", "eps": [1, 13]},
            {"dir": "Made in Abyss/Season 1", "files": ["Made in Abyss - 06.5 (Recap).mkv"]},
            {"dir": "Made in Abyss/Season 2", "eps": [1, 12]}])
        show = next(s for s in scan if s["path"] == "Made in Abyss")
        got = mapping.map_folder(show, 97986, franchise.build_franchise(97986, support.anilist))
        self.assertEqual({k: support.ranges(v) for k, v in got.items()},
                         {"1|Season 1": [[1, None, 97986, 0]], "2|Season 2": [[1, None, 114745, 0]]})
        units = {u["media_id"]: sorted(n for _, n in u["eps"]) for u in mapping.release_units(dict(show, seasons=[
            dict(sea, releases=got.get(mapping.season_key(sea), [])) for sea in show["seasons"]]))}
        self.assertEqual(units[97986], list(range(1, 14)))  # the recap counts for nothing

    def test_a_folder_inside_a_season_folder_is_no_next_season(self):
        scan = self.scan("frieren", "frieren-extras-313", [
            {"dir": "Frieren/Season 1", "eps": [1, 28]},
            {"dir": "Frieren/Season 1/Extras", "files": ["NCOP.mkv", "NCED.mkv"]}])
        got = mapping.map_folder(scan[0], 154587, franchise.build_franchise(154587, support.anilist))
        self.assertEqual({k: support.ranges(v) for k, v in got.items()},
                         {"1|Season 1": [[1, None, 154587, 0]]})

    def test_season_2_alone_never_lands_on_a_one_entry_line(self):
        scan = self.scan("frieren", "frieren-s2-only-313", [{"dir": "Frieren/Season 2", "eps": [1, 10]}])
        self.assertEqual(mapping.map_folder(scan[0], 154587, [support.anilist(154587)]), {})


class Matcher(unittest.TestCase):
    def test_the_season_hop_steps_through_a_movie(self):
        c = dict(support.case("made-in-abyss"))
        c["name"] = "mia-s2-only-313"
        c["library"] = [{"dir": "Made in Abyss/Season 2", "eps": [1, 12]}]
        show = support.use_library(c)[0]
        for mid in (97986, 100643, 114745, 101343, 101344):
            database.cache_put(f"media:v1:id:{mid}", {"media": support.anilist(mid)})
        for q in metadata.search_candidates(show, 2):
            database.cache_put("media-candidates:v1:" + q.lower(), [support.anilist(97986)])
        with mock.patch.object(metadata.time, "sleep"):
            m = metadata.resolve_match(show)
        self.assertEqual(m["id"], 114745)

    def cands(self):
        return [{"id": 101922, "format": "TV", "episodes": 26,
                 "title": {"romaji": "Kimetsu no Yaiba", "english": "Demon Slayer", "native": "鬼滅の刃"}},
                {"id": 142329, "format": "TV", "episodes": 11,
                 "title": {"romaji": "Kimetsu no Yaiba: Yuukaku-hen", "english": None, "native": "鬼滅の刃 遊郭編"}},
                {"id": 145139, "format": "TV", "episodes": 11,
                 "title": {"romaji": "Kimetsu no Yaiba: Katanakaji no Sato-hen", "english": None,
                           "native": "鬼滅の刃 刀鍛冶の里編"}}]

    def show(self, title):
        return {"title": title, "kind": "show", "collection": None, "seasons": [{"episodes": []}]}

    def test_a_japanese_folder_name_matches_its_native_title(self):
        self.assertEqual(metadata.pick_candidate(self.cands(), self.show("鬼滅の刃 刀鍛冶の里編"), 11)["id"], 145139)

    def test_a_name_in_another_script_never_matches_just_anything(self):
        unrelated = [{"id": 5, "format": "TV", "episodes": 30,
                      "title": {"romaji": "Totally Unrelated", "english": None, "native": "全然違う"}}]
        self.assertIsNone(metadata.pick_candidate(unrelated, self.show("Ромео"), 3))
        self.assertIsNone(metadata.pick_candidate(self.cands(), self.show("!!!"), 3))


class StreamingMediumFixes(unittest.TestCase):
    def test_releasing_without_schedule_and_hiatus_fit(self):
        eps = [str(n) for n in range(1, 11)]
        for status in ("RELEASING", "HIATUS"):
            m = {"status": status, "episodes": 24, "nextAiringEpisode": None}
            self.assertEqual(streaming.release_aired(m), 0)
            self.assertTrue(streaming._count_fits(eps, m))
            self.assertFalse(streaming._count_fits([str(n) for n in range(1, 40)], m))

    def test_lone_hit_index_refused_when_menu_grows(self):
        sh = shutil.which("sh")
        if not sh:
            self.skipTest("no sh")
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        helper = os.path.join(d, "menu.sh")
        with open(helper, "wb") as f:
            f.write(anicli.ANICLI_MENU_SH.encode())
        env = {k: v for k, v in os.environ.items() if not k.startswith("HUB_ANICLI_")}
        env.update((k, v) for k, v in anicli.anicli_env({"query": "Kaiju", "title": None, "idx": 1}).items()
                   if k.startswith("HUB_ANICLI_"))
        # Single-line menu still works; two-line menu refuses so stream_refresh can re-match by title.
        r1 = subprocess.run([sh, helper, "Select anime: "], input="1 Kaiju No. 8\n",
                            capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(r1.returncode, 0)
        self.assertEqual(r1.stdout.strip(), "1 Kaiju No. 8")
        r2 = subprocess.run([sh, helper, "Select anime: "], input="1 Kaiju No. 8 Season 2\n2 Kaiju No. 8\n",
                            capture_output=True, text=True, env=env, timeout=10)
        self.assertNotEqual(r2.returncode, 0)


class LibraryAndMetadataFixes(unittest.TestCase):
    def test_dash_number_with_numbered_episode_title(self):
        self.assertEqual(library.parse_ep_number("Show - 02 - 1 Year Later.mkv"), 2)
        self.assertEqual(library.parse_ep_number("Show - 05 - 3 Days Later.mkv"), 5)
        self.assertEqual(library.parse_ep_number("Show - 05 - E3 Expo.mkv"), 5)
        self.assertEqual(library.parse_ep_number("Mob Psycho 100 - 03 - 100 percent.mkv"), 3)

    def test_adding_second_version_keeps_tracked_episode_id(self):
        c = {"name": "ver-id-313", "library": [{"dir": "Show/Season 1", "files": [
            "[SubsPlease] Show - 05 (1080p) [ABCD1234].mkv"]}]}
        scan1 = support.use_library(c)
        ep1 = scan1[0]["seasons"][0]["episodes"][0]
        with database.db() as conn:
            conn.execute("INSERT INTO episodes(id, watched, position) VALUES(?, 1, 0)", (ep1["id"],))
        # Drop a second file that would sort earlier (no parentheses).
        (config.LIBRARY / "Show/Season 1/[Erai-raws] Show - 05 [1080p][HEVC].mkv").touch()
        library._scan_memo["sig"] = None
        scan2 = library.scan_library()
        library.merge_db(scan2)
        ep2 = scan2[0]["seasons"][0]["episodes"][0]
        self.assertEqual(ep2["id"], ep1["id"])
        self.assertTrue(ep2["watched"])
        self.assertEqual(len(ep2["files"]), 2)

    def test_refresh_meta_reruns_when_called_mid_pass(self):
        started = threading.Event()
        gate = threading.Event()
        calls = []

        def fake_scan():
            calls.append(1)
            if len(calls) == 1:
                started.set()
                gate.wait(5)
            return []

        with mock.patch.object(library, "scan_library", side_effect=fake_scan), \
             mock.patch.object(library, "merge_db"), \
             mock.patch.object(metadata, "load_overrides", return_value={}), \
             mock.patch.object(metadata, "kept_local", return_value=set()), \
             mock.patch.object(franchise, "refresh_franchises"), \
             mock.patch.object(pages, "drop_premature_links"), \
             mock.patch.object(mapping, "refresh_entry_art"), \
             mock.patch.object(metadata, "refresh_art"):
            t = threading.Thread(target=metadata.refresh_meta)
            t.start()
            self.assertTrue(started.wait(5))
            metadata.refresh_meta()  # asked while pass 1 runs -> must queue pass 2
            gate.set()
            t.join(5)
        self.assertEqual(len(calls), 2)

    def test_instant_media_candidates_uses_batched_cache(self):
        row = (1, "show", "show", "TV", 2024, 12, "Show")
        with mock.patch.object(metadata, "_title_hits", return_value=[(row, 0)]), \
             mock.patch.object(database, "cache_get_ts_many", return_value={}) as batch, \
             mock.patch.object(database, "cache_get", side_effect=AssertionError("per-key cache_get")):
            res = metadata.instant_media_candidates("Show")
        self.assertEqual(len(res), 1)
        batch.assert_called_once()


class PlaybackSubtitlesAndSkipsFixes(unittest.TestCase):
    def setUp(self):
        database.init_db()

    def test_non_utf8_subtitles_keep_original_bytes_and_vtt_decodes_shift_jis(self):
        raw = "1\n00:00:01,000 --> 00:00:03,000\nこんにちは、世界\n".encode("shift_jis")
        sub = subtitles.add_subtitle("ep:test313", "jp.srt", raw)
        self.assertEqual(subtitles.file_path(sub["id"]).read_bytes(), raw)
        self.assertIn("こんにちは、世界", subtitles.vtt_text(sub["id"]))

        raw_ru = "1\n00:00:01,000 --> 00:00:03,000\nПривет, мир\n".encode("cp1251")
        sub_ru = subtitles.add_subtitle("ep:test313", "ru.srt", raw_ru)
        self.assertEqual(subtitles.file_path(sub_ru["id"]).read_bytes(), raw_ru)

    def test_chapter_segments_handles_tied_timestamps(self):
        prefs = {"op": "prompt", "ed": "prompt"}
        chapters = [{"title": "Prologue", "time": 0.0}, {"title": "Opening", "time": 0.0},
                    {"title": "Part A", "time": 90.0}, {"title": "Ending", "time": 1300.0}]
        segs = skips.chapter_segments(chapters, 1420.0, prefs)
        self.assertEqual([(s["kind"], s["start"], s["end"]) for s in segs],
                         [("op", 0.0, 90.0), ("ed", 1300.0, 1420.0)])
        # Reverse tie order too ("Opening" before "Prologue" at 0.0)
        chapters2 = [chapters[1], chapters[0], chapters[2], chapters[3]]
        segs2 = skips.chapter_segments(chapters2, 1420.0, prefs)
        self.assertEqual([(s["kind"], s["start"], s["end"]) for s in segs2],
                         [("op", 0.0, 90.0), ("ed", 1300.0, 1420.0)])

    def test_next_up_stops_on_gap_in_season_and_next_season(self):
        def slot(n):
            return {"number": n, "id": f"file{n}", "local": {"id": f"file{n}"}, "online": None}

        e1 = {"id": 100, "group": "main", "label": "Season 1", "aired": 12,
              "online": {"available": False}, "slots": [slot(n) for n in (1, 2, 3, 4, 6)]}
        e2 = {"id": 101, "group": "main", "label": "Season 2", "aired": 12,
              "online": {"available": False}, "slots": [slot(2)]}
        page = {"title": "Show", "entries": [e1, e2]}
        with mock.patch.object(player, "entry_of_episode", return_value=(100, 4)), \
             mock.patch.object(pages, "franchise_view", return_value=page):
            self.assertEqual(player.next_up("file4"), {"id": None, "source": "missing"})
        # Next season missing E1 (starts at E2): stop instead of jumping to S2E2.
        e1_done = dict(e1, aired=4, slots=[slot(n) for n in (1, 2, 3, 4)])
        page2 = {"title": "Show", "entries": [e1_done, e2]}
        with mock.patch.object(player, "entry_of_episode", return_value=(100, 4)), \
             mock.patch.object(pages, "franchise_view", return_value=page2):
            self.assertEqual(player.next_up("file4"), {"id": None, "source": "missing"})

    def test_track_memory_remembers_external_sidecar_switched_back_on(self):
        def tl(sub_on):
            return [{"id": 1, "type": "audio", "lang": "jpn", "selected": True},
                    {"id": 1, "type": "sub", "lang": "eng", "title": None, "external": True,
                     "external-filename": "/anime/Show/Show - 01.en.ass", "selected": sub_on}]
        state = {}
        with mock.patch.object(player, "track_shows", return_value=["show:ext313"]), \
             mock.patch.object(player, "mpv_ipc", return_value=None):
            player.follow_tracks("sock", "ep1", state, tl(True))
            player.follow_tracks("sock", "ep1", state, tl(False))
            player.follow_tracks("sock", "ep1", state, tl(True))
        self.assertEqual(tracks.load(["show:ext313"]), {"sub": {"lang": "eng", "title": None}})
        self.assertEqual(tracks.changes(tl(True), tracks.load(["show:ext313"])), {})

    def test_autoloaded_fuzzy_and_subs_folder_sidecars_not_captured(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            video = d / "Show - 01.mkv"
            video.write_bytes(b"x")
            (d / "Subs").mkdir()
            body = "1\n00:00:01,000 --> 00:00:02,000\nHi\n"
            sub_dir_file = d / "Subs" / "Show - 01.srt"
            fuzzy_file = d / "Show - 01 [Full Subs].srt"
            sub_dir_file.write_text(body)
            fuzzy_file.write_text(body)
            with mock.patch.object(subtitles, "primary_slot_for_episode", return_value="ep:sidecar313"):
                self.assertIsNone(subtitles.capture_mpv_external("sidecar313", str(sub_dir_file), video_path=str(video)))
                self.assertIsNone(subtitles.capture_mpv_external("sidecar313", str(fuzzy_file), video_path=str(video)))

            # Also verify initial seeding in follow_custom_subs ignores arbitrary startup external tracks.
            unrelated = d / "other_auto_loaded.srt"
            unrelated.write_text(body)
            dropped = d / "dropped_later.srt"
            dropped.write_text(body + "2\n")
            cstate = {"map": {}, "seen_ext": set(), "delays": {}, "active": None, "seeded": False}
            t1 = [{"id": 1, "type": "sub", "external": True, "external-filename": str(unrelated), "selected": True}]
            t2 = t1 + [{"id": 2, "type": "sub", "external": True, "external-filename": str(dropped), "selected": True}]
            with mock.patch.object(subtitles, "primary_slot_for_episode", return_value="ep:seed313"), \
                 mock.patch.object(player, "mpv_ipc", return_value={"error": "success"}):
                player.follow_custom_subs("sock", "seed313", cstate, t1, 0.0)
                self.assertEqual(subtitles.list_for_slots(["ep:seed313"]), [])
                player.follow_custom_subs("sock", "seed313", cstate, t2, 0.0)
                self.assertEqual(len(subtitles.list_for_slots(["ep:seed313"])), 1)


class SyncAndAnilistFixes(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        d = Path(self.td.name)
        self.p_db = mock.patch.object(config, "DB", d / "hub.db")
        self.p_cache = mock.patch.object(config, "ANILIST_CACHE", d / "anilist_cache.json")
        self.p_db.start()
        self.p_cache.start()
        self.addCleanup(self.p_db.stop)
        self.addCleanup(self.p_cache.stop)
        database.init_db()

    def test_account_switch_mid_outbox_flush_stops_old_rows(self):
        tok = {"access_token": "tokA", "expires_at": None, "user_id": 42, "user_name": "A"}
        sent = []

        def save(mid, patch):
            sent.append((mid, tok["user_id"]))
            if mid == 1:
                tok.update(access_token="tokB", user_id=99, user_name="B")
                sync.outbox_discard_other_accounts(99)
            return {"media_id": mid, "entry": {}}

        with mock.patch.object(anilist, "load_token", side_effect=lambda: dict(tok)), \
             mock.patch.object(anilist, "auth_status", return_value={"connected": True}), \
             mock.patch.object(anilist, "anilist_entry_save", side_effect=save), \
             mock.patch.object(anilist, "bump_lists_stamp"):
            sync.outbox_enqueue(1, patch={"progress": 3}, wake=False)
            sync.outbox_enqueue(2, patch={"progress": 5}, wake=False)
            sync.outbox_flush()
        self.assertEqual(sent, [(1, 42)])

    def test_reconcile_never_pushes_first_run_into_repeating(self):
        from tests.test_reconcile import entry_fixture, show_fixture
        tok = {"access_token": "t", "expires_at": None, "user_id": 42, "user_name": "E"}
        e = entry_fixture(11061, status="REPEATING", progress=3, eps=12)
        with mock.patch.object(anilist, "load_token", return_value=dict(tok)), \
             mock.patch.object(anicli, "anicli_path", return_value=None), \
             mock.patch.object(library, "scan_library", return_value=[show_fixture(n_eps=12, watched=tuple(range(1, 13)))]), \
             mock.patch.object(library, "merge_db"), \
             mock.patch.object(anilist, "anilist_user_data",
                               return_value={"user": {"name": "X"}, "score_format": "POINT_10", "entries": [e]}):
            sync.reconcile_mark_pending(42)
            res = sync.reconcile_analyze()
        self.assertEqual(res["facts"], [])
        self.assertEqual(sync.outbox_count(), 0)

    def test_score_from100_half_up_and_reconcile_settles(self):
        from tests.test_reconcile import entry_fixture, show_fixture
        self.assertEqual(anilist.score_from100(85, "POINT_10"), 9)
        self.assertEqual(anilist.score_from100(65, "POINT_10"), 7)
        self.assertEqual(anilist.score_from100(90, "POINT_5"), 5)
        self.assertEqual(anilist.score_from100(85, "POINT_5"), 4)
        self.assertEqual(anilist.score_from100(85, "POINT_10_DECIMAL"), 8.5)
        tok = {"access_token": "t", "expires_at": None, "user_id": 42, "user_name": "E"}
        e = dict(entry_fixture(11061, progress=3), score=9, score100=85)
        library.curation_set("aid:11061", {"score": 8, "prefs": {"score_format": "POINT_10"}})
        with mock.patch.object(anilist, "load_token", return_value=dict(tok)), \
             mock.patch.object(anicli, "anicli_path", return_value=None), \
             mock.patch.object(library, "scan_library", return_value=[show_fixture(watched=(1, 2, 3))]), \
             mock.patch.object(library, "merge_db"), \
             mock.patch.object(anilist, "anilist_user_data",
                               return_value={"user": {"name": "X"}, "score_format": "POINT_10", "entries": [e]}):
            sync.reconcile_mark_pending(42)
            self.assertEqual(len(sync.reconcile_analyze()["conflicts"]), 1)
            sync.reconcile_apply([{"media_id": 11061, "winner": "anilist"}])
            self.assertEqual(library.curation_get("aid:11061")["score"], 9)
            sync.reconcile_mark_pending(42)
            self.assertEqual(sync.reconcile_analyze()["conflicts"], [])

    def test_viewer_score_format_used_without_list_cache(self):
        tok = {"access_token": "t", "expires_at": None, "user_id": 42, "user_name": "E"}
        ans = {"Media": {"id": 5114, "format": "TV", "episodes": 64,
                         "mediaListEntry": {"status": "CURRENT", "score": 8, "score100": 85, "progress": 3}},
               "Viewer": {"mediaListOptions": {"scoreFormat": "POINT_100"}, "favourites": {"anime": {"nodes": []}}}}
        with mock.patch.object(anilist, "load_token", return_value=dict(tok)), \
             mock.patch.object(anilist, "anilist_mutation", return_value=ans):
            st = anilist.anilist_entry_state(5114)
        self.assertEqual((st["score_format"], st["score_max"], st["entry"]["score"]), ("POINT_100", 100, 85))

    def test_committed_save_survives_failed_confirm_read(self):
        tok = {"access_token": "t", "expires_at": None, "user_id": 42, "user_name": "E"}

        def mut(q, v=None):
            if q.startswith("mutation"):
                return {"SaveMediaListEntry": {"id": 1}}
            raise anilist.AniListTransientError("timed out")

        with mock.patch.object(anilist, "load_token", return_value=dict(tok)), \
             mock.patch.object(anilist, "auth_status", return_value={"connected": True}), \
             mock.patch.object(anilist, "anilist_mutation", side_effect=mut):
            sync.outbox_enqueue(5114, patch={"progress": 7}, wake=False)
            sync.outbox_flush()
        self.assertEqual(sync.outbox_count(), 0)

    def test_outbox_tick_keeps_backoff_for_rejected_rows(self):
        tok = {"access_token": "t", "expires_at": None, "user_id": 42, "user_name": "E"}
        with mock.patch.object(anilist, "load_token", return_value=dict(tok)), \
             mock.patch.object(anilist, "auth_status", return_value={"connected": True}), \
             mock.patch.object(anilist, "anilist_entry_save", side_effect=ValueError("rejected")):
            sync.outbox_enqueue(5114, patch={"progress": 7}, wake=False)
            seen = sync._last_ok()
            for i in range(5):
                with mock.patch.object(anilist, "last_ok", time.time() + i + 1):
                    seen = sync.outbox_tick(seen)
        with database.db() as c:
            attempts = c.execute("SELECT attempts FROM outbox").fetchone()[0]
        self.assertEqual(attempts, 1)

    def test_outbox_raise_progress_returns_false_when_row_vanished(self):
        tok = {"access_token": "t", "expires_at": None, "user_id": 42, "user_name": "E"}
        with mock.patch.object(anilist, "load_token", return_value=dict(tok)):
            sync.outbox_enqueue(7, patch={"progress": 5}, wake=False)
            with database.db() as c:
                row_id, payload_s = c.execute("SELECT id, payload FROM outbox").fetchone()
            read, go = threading.Event(), threading.Event()
            real_loads = json.loads

            def slow_loads(s, *a, **k):
                out = real_loads(s, *a, **k)
                if threading.current_thread().name == "raiser" and not read.is_set():
                    read.set()
                    go.wait(5)
                return out

            res = {}
            with mock.patch.object(sync.json, "loads", side_effect=slow_loads):
                t = threading.Thread(target=lambda: res.setdefault("r", sync.outbox_queue_progress(7, 6)),
                                     name="raiser")
                t.start()
                self.assertTrue(read.wait(5))
                sync._delete_sent(row_id, payload_s)
                go.set()
                t.join(5)
        self.assertTrue(res["r"])
        self.assertEqual(sync.outbox_count(), 1)

    def test_inflight_list_fetch_preserves_recent_save(self):
        tok = {"access_token": "t", "expires_at": None, "user_id": 42, "user_name": "me"}
        entry = {"id": 1, "title": "Show", "status": "CURRENT", "progress": 4, "score": 0, "score100": 0,
                 "popularity": 1, "repeat": 0, "started_at": None, "completed_at": None}
        old = {"user": {"name": "me"}, "score_format": "POINT_10", "entries": [dict(entry)], "favourites": []}
        asked, gate = threading.Event(), threading.Event()

        def slow_lists():
            snap = json.loads(json.dumps(old))
            asked.set()
            gate.wait(5)
            return snap

        with mock.patch.object(anilist, "load_token", return_value=dict(tok)), \
             mock.patch.object(anilist, "_anilist_lists", side_effect=slow_lists):
            # A minute old: Windows' clock can tick only every 15 ms, and a cache
            # stamped in the same tick counts as "read meanwhile", so no fetch runs.
            with mock.patch.object(anilist.time, "time", return_value=time.time() - 60):
                anilist._list_cache_write(dict(old), "anilist")
            t = threading.Thread(target=anilist.anilist_user_data, kwargs={"force": True})
            t.start()
            self.assertTrue(asked.wait(5))
            anilist.list_cache_apply(1, {"entry": {"status": "COMPLETED", "progress": 5}, "score_format": "POINT_10"})
            gate.set()
            t.join(5)
            final = anilist.anilist_cache_stale()["entries"][0]
        self.assertEqual((final["status"], final["progress"]), ("COMPLETED", 5))


class RemoteAndRelayFixes(unittest.TestCase):
    def setUp(self):
        database.init_db()

    def test_pairing_accepts_fullwidth_digits_and_rejects_non_ascii_without_500(self):
        code = remote.new_code()
        self.assertFalse(remote.peek("é"))
        self.assertIsNone(remote.pair("é", "iPhone"))
        full = "".join(chr(0xFF10 + int(d)) for d in code)
        self.assertTrue(remote.peek(full))
        self.assertIsNotNone(remote.pair(full, "iPhone"))

    def test_unpaired_remote_handler_hides_internal_errors(self):
        sent = []
        h = server.RemoteHandler.__new__(server.RemoteHandler)
        h.command = "GET"
        h.path = "/pair"
        h._answered = False
        h.remote_device = None
        h.send_json = lambda data, code=200: sent.append((code, data))
        with mock.patch.object(server.traceback, "print_exc"), mock.patch.object(server.util, "log"):
            h._guarded(lambda: (_ for _ in ()).throw(RuntimeError("secret-internal-path")))
        self.assertEqual(sent, [(500, {"error": "Internal server error"})])

    def no_machine_proxy(self):
        # X4-5: build_opener's ProxyHandler reads the machine's proxy (env,
        # Windows registry); with one set these tests went through it.
        p = mock.patch("urllib.request.getproxies", return_value={})
        p.start()
        self.addCleanup(p.stop)

    def test_relay_pins_dns_against_rebinding(self):
        self.no_machine_proxy()
        answers = {"n": 0}
        real_gai = socket.getaddrinfo

        def fake_gai(host, *a, **k):
            if host == "rebind.example":
                answers["n"] += 1
                ip = "93.184.216.34" if answers["n"] <= 3 else "192.168.1.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))]
            return real_gai(host, *a, **k)

        connected = []
        base = "https://cdn.provider.example/ep1/master.m3u8"
        tok = "T" * 22
        phoneplay._links[tok] = {"ep_id": "stream:1:1", "url": base, "referrer": "", "origin": "", "audio": "",
                                 "subs": [], "allowed": {base}, "playlists": {base}, "ts": time.time()}
        self.addCleanup(phoneplay._links.pop, tok, None)
        with mock.patch.object(phoneplay, "urlopen", phoneplay._REAL_URLOPEN), \
             mock.patch.object(socket, "getaddrinfo", side_effect=fake_gai), \
             mock.patch.object(socket, "create_connection", side_effect=lambda addr, *a, **k: connected.append(addr)):
            phoneplay.rewrite_playlist(tok, base, "#EXTM3U\n#EXTINF:4,\nhttp://rebind.example/cgi-bin/reboot.cgi\n")
            with self.assertRaises(phoneplay.RelayRefused):
                phoneplay.relay_open(tok, "http://rebind.example/cgi-bin/reboot.cgi")
        self.assertEqual(connected, [])

    def test_the_links_own_host_is_vetted_too(self):
        # Second pass S3-2: the link's host was outside when it was handed
        # over; resolving inside later is a rebind, not a reason to let it in.
        self.no_machine_proxy()
        answers = {"n": 0}

        def fake_gai(host, *a, **k):
            answers["n"] += 1
            ip = "93.184.216.34" if answers["n"] <= 2 else "192.168.1.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))]

        connected = []
        base = "http://rebind.example/ep1/master.m3u8"
        with mock.patch.object(socket, "getaddrinfo", side_effect=fake_gai):
            self.assertFalse(phoneplay._inside("rebind.example"))  # what start_online saw
        tok = "R" * 22
        phoneplay._links[tok] = {"ep_id": "stream:1:1", "url": base, "referrer": "", "origin": "", "audio": "",
                                 "subs": [], "allowed": {base}, "playlists": {base}, "ts": time.time()}
        self.addCleanup(phoneplay._links.pop, tok, None)
        with mock.patch.object(phoneplay, "urlopen", phoneplay._REAL_URLOPEN), \
             mock.patch.object(socket, "getaddrinfo", side_effect=fake_gai), \
             mock.patch.object(socket, "create_connection", side_effect=lambda addr, *a, **k: connected.append(addr)):
            with self.assertRaises(phoneplay.RelayRefused):
                phoneplay._relay_open_url(base, phoneplay.Request("http://rebind.example/cgi-bin/reboot.cgi"))
        self.assertEqual(connected, [])

    def test_relay_https_handler_works_on_py312_plus_and_with_proxy(self):
        # P6-3: _PinnedHTTPSHandler must not access removed _check_hostname on Python 3.12+.
        self.no_machine_proxy()
        base = "https://cdn.provider.example/ep1/master.m3u8"
        real_gai = socket.getaddrinfo

        def fake_gai(host, *a, **k):
            if host == "cdn.provider.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
            return real_gai(host, *a, **k)

        seen_addr = []

        def stop_connect(addr, *a, **k):
            seen_addr.append(addr)
            raise OSError("stopped before TLS handshake")

        req = phoneplay.Request(base)
        with mock.patch.object(phoneplay, "urlopen", phoneplay._REAL_URLOPEN), \
             mock.patch.object(socket, "getaddrinfo", side_effect=fake_gai), \
             mock.patch.object(socket, "create_connection", side_effect=stop_connect):
            # Must reach socket.create_connection (URLError), NOT AttributeError on _check_hostname.
            with self.assertRaises(OSError) as ctx:
                phoneplay._relay_open_url(base, req, timeout=5)
            self.assertNotIsInstance(ctx.exception, phoneplay.RelayRefused)
        self.assertEqual(seen_addr, [("93.184.216.34", 443)])

        # P6-4: when an HTTP_PROXY on 127.0.0.1 is set, the proxy address is not refused as LAN.
        req_p = phoneplay.Request("http://cdn.provider.example/seg.ts")
        req_p.set_proxy("127.0.0.1:3128", "http")
        seen_proxy = []
        with mock.patch.object(phoneplay, "urlopen", phoneplay._REAL_URLOPEN), \
             mock.patch.object(socket, "getaddrinfo", side_effect=fake_gai), \
             mock.patch.object(socket, "create_connection",
                               side_effect=lambda addr, *a, **k: (seen_proxy.append(addr), (_ for _ in ()).throw(OSError("stop")))):
            with self.assertRaises(OSError) as ctx:
                phoneplay._relay_open_url(base, req_p, timeout=5)
            self.assertNotIsInstance(ctx.exception, phoneplay.RelayRefused)
        self.assertEqual(seen_proxy, [("127.0.0.1", 3128)])


if __name__ == "__main__":
    unittest.main()
