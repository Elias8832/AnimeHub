"""Downloads past the happy path. A film Elias downloaded (Demon Slayer:
Mugen Train, 2026-10-31) sat under Needs a look with 69 leftover files beside
it: yt-dlp gave up part way, ani-cli fetched the film again with ffmpeg, and
the one try at matching the new folder didn't land. Three things hold now:
the folder's release is written down before AniList is asked, a finished
episode keeps no pieces, and a download the last close cut off is tidied at
the next start."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support
from tests.test_real_tools import STAND_IN, wait_for
from animehub import anicli, database, downloader, library, metadata, settings, streaming, system
from animehub.config import apply_config, config, CONFIG

FILM = {"id": 112151, "format": "MOVIE", "episodes": 1,
        "title": {"english": "Demon Slayer -Kimetsu no Yaiba- The Movie: Mugen Train",
                  "romaji": "Kimetsu no Yaiba: Mugen Ressha-hen"}}
# yt-dlp's half, then the whole file: what ani-cli leaves when its second way works.
GAVE_UP = STAND_IN.replace(
    b'    cp "$HUB_TEST_FILE" "$ANI_CLI_DOWNLOAD_DIR/Test Show Episode $episode.mp4"\n',
    b'    f="$ANI_CLI_DOWNLOAD_DIR/Test Show Episode $episode"\n'
    b'    for piece in mp4.part mp4.part-Frag7 mp4.part-Frag8.part mp4.ytdl vtt; do echo x >"$f.$piece"; done\n'
    b'    cp "$HUB_TEST_FILE" "$f.mp4"\n')


class Downloads(unittest.TestCase):
    def setUp(self):
        self.assertNotEqual(GAVE_UP, STAND_IN)
        base = Path(tempfile.mkdtemp(dir=support.TMP))
        self.lib = base / "library"
        self.lib.mkdir()
        self.addCleanup(apply_config, dict(CONFIG))
        apply_config(dict(CONFIG, library_root=self.lib, data_dir=base / "data"))
        for d in (config.DATA, config.CACHE, config.POSTERS, config.EPIMGS):
            d.mkdir(parents=True, exist_ok=True)
        database.init_db()
        self.clear()
        self.addCleanup(self.clear)  # other suites read the list (/api/now)

    def clear(self):
        with downloader._dl_cv:
            downloader._downloads.clear()

    def folder(self, name, *files):
        d = self.lib / name
        d.mkdir()
        for f in files:
            (d / f).write_bytes(b"x")
        return d

    def note(self, dest, token, **more):
        settings.set_setting(downloader.RUNNING_KEY, json.dumps(
            dict(media_id=900010, token=token, mode="sub", show="Test Show", dest=str(dest), **more)))


class Adopt(Downloads):
    def setUp(self):
        super().setUp()
        self.name = " ".join(system.folder_name(FILM["title"]["english"]).split())
        self.dest = self.folder(self.name, "Demon Slayer Movie Mugen Train Episode 1.mp4")
        self.show = library.scan_library()[0]

    def matched(self):
        with database.db() as c:
            row = c.execute("SELECT anilist_id FROM shows_meta WHERE show_id=?", (self.show["id"],)).fetchone()
        return row and row[0]

    def test_the_title_matcher_gives_a_show_no_film(self):
        """Why the download has to say which release it was: one file named
        "… Episode 1" reads as a show, and a show never gets a film."""
        self.assertEqual(self.show["kind"], "show")
        self.assertIsNone(metadata.pick_candidate([FILM], self.show, 1))

    def test_a_match_anilist_did_not_answer_is_made_on_the_next_pass(self):
        with mock.patch.object(metadata, "fetch_media_full", side_effect=OSError("AniList is busy")):
            downloader._dl_adopt(FILM["id"], self.dest)
        self.assertIsNone(self.matched())
        self.assertEqual(metadata.load_overrides().get(self.show["path"]), {"anilistId": FILM["id"]})
        with mock.patch.object(metadata, "fetch_media_full", return_value=FILM) as fetch, \
                mock.patch.object(metadata.time, "sleep"), \
                mock.patch.object(metadata.franchise, "refresh_franchises"), \
                mock.patch.object(metadata.mapping, "refresh_entry_art"), \
                mock.patch.object(metadata, "refresh_art"):
            metadata.refresh_meta()
        fetch.assert_called_with(id=FILM["id"])
        self.assertEqual(self.matched(), FILM["id"])

    def test_a_folder_that_has_a_match_keeps_it(self):
        with database.db() as c:
            c.execute("INSERT INTO shows_meta(show_id, anilist_id, title) VALUES(?,?,?)", (self.show["id"], 7, "Other"))
        with mock.patch.object(metadata, "fetch_media_full", return_value=FILM):
            downloader._dl_adopt(FILM["id"], self.dest)
        self.assertEqual(self.matched(), 7)
        self.assertEqual(metadata.load_overrides(), {})


class Pieces(Downloads):
    def test_a_finished_episode_keeps_no_pieces(self):
        """The whole run, through the shell: yt-dlp's half goes, the episode,
        its subtitle and another episode's pieces stay."""
        script = self.lib.parent / "ani-cli"
        script.write_bytes(GAVE_UP)
        script.chmod(0o755)
        clip = self.lib.parent / "clip.mp4"
        clip.write_bytes(b"x" * 2000)
        for patcher in (mock.patch.object(anicli, "anicli_path", return_value=str(script)),
                        mock.patch.dict(os.environ, {"HUB_TEST_FILE": system.shell_path(clip)}),
                        mock.patch.object(downloader, "_dl_adopt")):
            patcher.start()
            self.addCleanup(patcher.stop)
        other = self.folder("Test Show", "Test Show Episode 11.mp4.part", "Test Show Episode 11.mp4.ytdl")
        streaming.stream_link_set(900010, "Test Show", "Test Show", 1, None, "Test Show")
        queued = downloader.download_enqueue(900010, ["1"])
        self.assertEqual(queued.get("queued"), 1, queued)
        job = wait_for(lambda: next((j for j in downloader.downloads_payload() if j["status"] not in ("queued", "running")), None), 30)
        self.assertEqual(job and job["status"], "done", job)
        self.assertEqual(Path(queued["dest"]), other)
        self.assertEqual(sorted(os.listdir(other)), ["Test Show Episode 1.mp4", "Test Show Episode 1.vtt",
                                                     "Test Show Episode 11.mp4.part", "Test Show Episode 11.mp4.ytdl"])
        # The job reads "done" a moment before the worker clears its note.
        self.assertTrue(wait_for(lambda: not settings.get_setting(downloader.RUNNING_KEY), 5),
                        settings.get_setting(downloader.RUNNING_KEY))

    def test_tmp_dir_matches_download_dir_and_stale_title_rematches(self):
        """ani-cli 5.2+ writes yt-dlp temp files to ANI_CLI_TMP_DIR (default
        '.'), and provider switches can change titles (Invalid anime selection)."""
        seen_tmp = self.lib.parent / "tmp-seen.txt"
        script = self.lib.parent / "ani-cli-52"
        script.write_bytes(STAND_IN.replace(
            b'printf \'1 Test Show\\n\' | "$ANI_CLI_MENU" "Select anime: " >/dev/null || exit 1\n',
            b'printf \'1 Test Show\\n\' | "$ANI_CLI_MENU" "Select anime: " >/dev/null || '
            b'{ printf "\\033[1;31mInvalid anime selection\\033[0m\\n" >&2; exit 1; }\n'
        ).replace(
            b'if [ -n "$download" ]; then\n',
            b'if [ -n "$download" ]; then\n'
            b'    printf "%s" "$ANI_CLI_TMP_DIR" >"$HUB_TMP_SEEN"\n'))
        script.chmod(0o755)
        clip = self.lib.parent / "clip.mp4"
        clip.write_bytes(b"x" * 2000)
        dest = self.lib / "Test Show"
        job = {"media_id": 900011, "token": "1", "mode": "sub", "show": "Test Show",
               "dest": str(dest), "status": "running", "percent": 0, "error": None}
        old_link = {"media_id": 900011, "query": "Test Show", "title": "Old 5.1 Title", "idx": 1,
                    "mode": "sub", "episodes": ["1"], "meta": {}}
        new_link = {"media_id": 900011, "query": "Test Show", "title": "Test Show", "idx": 1,
                    "mode": "sub", "episodes": ["1"], "meta": {}}
        with mock.patch.object(anicli, "anicli_path", return_value=str(script)), \
                mock.patch.dict(os.environ, {"HUB_TEST_FILE": system.shell_path(clip),
                                             "HUB_TMP_SEEN": system.shell_path(seen_tmp)}), \
                mock.patch.object(streaming, "stream_link_get", return_value=old_link), \
                mock.patch.object(streaming, "stream_autolink", return_value=new_link) as rematch, \
                mock.patch.object(downloader, "_dl_adopt"):
            downloader._dl_run(job)
        rematch.assert_called_once_with(900011, rematch=True)
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(seen_tmp.read_text(), system.shell_path(dest))
        self.assertTrue((dest / "Test Show Episode 1.mp4").is_file())


class Names(Downloads):
    def test_adaptive_fragments_are_pieces(self):
        stem = " Episode 1"
        for n in ("S Episode 1.mp4.part", "S Episode 1.mp4.ytdl", "S Episode 1.f137.mp4.part",
                  "S Episode 1.f140.m4a.part", "S Episode 1.mp4.part-Frag3", "S Episode 1.f137.mp4.ytdl"):
            self.assertTrue(downloader._dl_pieces(n, stem), n)
        for n in ("S Episode 1.mp4", "S Episode 1.vtt", "S Episode 11.mp4.part", "S Episode 1.5.mp4"):
            self.assertFalse(downloader._dl_pieces(n, stem), n)

    def test_any_video_format_counts_as_the_file(self):
        d = self.folder("A", "Show Episode 3.mkv", "Show Episode 4.vtt", "Show Episode 5.WEBM")
        self.assertTrue(downloader._dl_has_file(d, "3"))
        self.assertFalse(downloader._dl_has_file(d, "4"))
        self.assertTrue(downloader._dl_has_file(d, "5"))
        self.assertFalse(downloader._dl_has_file(d, "33"))

    def test_a_dub_takes_its_subtitle_along(self):
        d = self.folder("B", "Show Episode 2.mp4", "Show Episode 2.vtt", "Show Episode 1.vtt")
        downloader._dl_mark_dub(d, "2")
        self.assertEqual(sorted(os.listdir(d)), ["Show Episode 1.vtt", "Show Episode 2 (Dub).mp4",
                                                 "Show Episode 2 (Dub).vtt"])

    def test_cancel_kills_what_ignores_the_polite_signal(self):
        proc, sent = mock.Mock(), []
        job = {"id": 77, "status": "running", "proc": proc}
        with downloader._dl_cv:
            downloader._downloads.append(job)
        with mock.patch.object(downloader, "CANCEL_GRACE", 0.05), \
                mock.patch.object(anicli, "stop_process_group", lambda p, sig=None: sent.append(sig)):
            self.assertEqual(downloader.download_cancel(77), {"ok": True})
            self.assertTrue(wait_for(lambda: len(sent) == 2, 5), sent)
        import signal
        self.assertEqual(sent[0], None)
        self.assertEqual(sent[1], getattr(signal, "SIGKILL", signal.SIGTERM))

    def test_a_run_that_stopped_in_time_is_not_killed(self):
        proc, sent = mock.Mock(), []
        job = {"id": 78, "status": "running", "proc": proc}
        with downloader._dl_cv:
            downloader._downloads.append(job)
        with mock.patch.object(downloader, "CANCEL_GRACE", 0.05), \
                mock.patch.object(anicli, "stop_process_group", lambda p, sig=None: sent.append(sig)):
            downloader.download_cancel(78)
            with downloader._dl_cv:
                job.pop("proc")
            import time
            time.sleep(0.2)
        self.assertEqual(sent, [None])

    def test_cancel_many_cancels_queued_and_running_atomically(self):
        proc, sent = mock.Mock(), []
        j1 = {"id": 81, "status": "running", "proc": proc}
        j2 = {"id": 82, "status": "queued"}
        j3 = {"id": 83, "status": "queued"}
        j4 = {"id": 84, "status": "done"}
        with downloader._dl_cv:
            downloader._downloads.extend([j1, j2, j3, j4])
        with mock.patch.object(downloader, "CANCEL_GRACE", 5), \
                mock.patch.object(anicli, "stop_process_group", lambda p, sig=None: sent.append(p)):
            r = downloader.download_cancel_many([81, 82, 83, 84])
            with downloader._dl_cv:
                j1.pop("proc", None)
        self.assertEqual(r, {"ok": True, "cancelled": 3})
        self.assertTrue(j1.get("cancel"))
        self.assertEqual((j2["status"], j3["status"], j4["status"]), ("cancelled", "cancelled", "done"))
        self.assertEqual(sent, [proc])


class CutOff(Downloads):
    PIECES = ("Test Show Episode 2.mp4.part", "Test Show Episode 2.mp4.part-Frag7", "Test Show Episode 2.mp4.part-Frag8.part",
              "Test Show Episode 2.mp4.ytdl", "Test Show Episode 2.vtt")

    def test_the_next_start_tidies_and_says_so(self):
        d = self.folder("Test Show", "Test Show Episode 1.mp4", "Test Show Episode 2.mp4", *self.PIECES)
        self.note(d, "2", had_file=False, created=False)
        downloader.recover()
        self.assertEqual(os.listdir(d), ["Test Show Episode 1.mp4"])
        self.assertFalse(settings.get_setting(downloader.RUNNING_KEY))
        job, = downloader.downloads_payload()
        self.assertEqual((job["status"], job["error"], job["show"], job["token"], job["media_id"]),
                         ("failed", downloader.CLOSED, "Test Show", "2", 900010))
        downloader.recover()  # once
        self.assertEqual(len(downloader.downloads_payload()), 1)

    def test_a_folder_the_download_made_goes_with_it(self):
        d = self.folder("Test Show", "Test Show Episode 2.mp4", *self.PIECES)
        self.note(d, "2", had_file=False, created=True)
        downloader.recover()
        self.assertFalse(d.exists())

    def test_an_episode_that_was_there_before_stays(self):
        d = self.folder("Test Show", "Test Show Episode 2.mp4", *self.PIECES)
        self.note(d, "2", had_file=True, created=False)
        downloader.recover()
        self.assertEqual(os.listdir(d), ["Test Show Episode 2.mp4"])

    def test_a_folder_made_for_a_download_that_never_started_goes(self):
        """ani-cli refusing to start (too old, missing) leaves no empty show folder."""
        dest = self.lib / "New Show"
        job = {"media_id": 900010, "token": "1", "mode": "sub", "show": "New Show", "dest": str(dest)}
        link = {"media_id": 900010, "query": "New Show", "title": "New Show", "idx": 1, "mode": "sub",
                "episodes": ["1"], "meta": {}}
        with mock.patch.object(streaming, "stream_link_get", return_value=link), \
                mock.patch.object(anicli, "anicli_spawn", side_effect=anicli.AniCliError("too old")):
            with self.assertRaises(anicli.AniCliError):
                downloader._dl_run(job)
        self.assertFalse(dest.exists())
        self.assertFalse(settings.get_setting(downloader.RUNNING_KEY))

    def test_nothing_was_running(self):
        for value in ("", "not json", "[]", "{}"):
            settings.set_setting(downloader.RUNNING_KEY, value)
            downloader.recover()
        self.assertEqual(downloader.downloads_payload(), [])

    def test_remake_does_not_download_into_another_shows_same_named_folder(self):
        """S6-3: a same-titled remake (e.g. Berserk 2016 vs 1997) gets its own folder."""
        old = self.folder("Berserk", "Berserk Episode 1.mp4")
        scan = library.scan_library()
        with mock.patch.object(streaming, "entry_files",
                               lambda sc, mid: ({1: {}}, old) if mid == 33 else ({}, None)):
            link_2016 = {"media_id": 21560, "meta": {"title": "Berserk", "year": 2016},
                         "title": "Berserk", "query": "berserk"}
            dest = downloader.stream_download_dir(link_2016, scan)
            self.assertNotEqual(dest, old)
            self.assertEqual(dest.name, "Berserk (2016)")
            # Without a year, falls back to [anilist-<id>].
            link_noyear = {"media_id": 21560, "meta": {"title": "Berserk"},
                           "title": "Berserk", "query": "berserk"}
            dest2 = downloader.stream_download_dir(link_noyear, scan)
            self.assertEqual(dest2.name, "Berserk [anilist-21560]")


class DeleteEpisodeFiles(unittest.TestCase):
    """Deleting downloaded / local episode files frees space cleanly while
    keeping watched progress, removing empty folders, and blocking remotes."""

    def setUp(self):
        base = Path(tempfile.mkdtemp(dir=support.TMP))
        self.lib = base / "library"
        self.lib.mkdir()
        self.addCleanup(apply_config, dict(CONFIG))
        self.addCleanup(shutil.rmtree, base, True)
        apply_config(dict(CONFIG, library_root=self.lib, data_dir=base / "data"))
        for d in (config.DATA, config.CACHE, config.POSTERS, config.EPIMGS):
            d.mkdir(parents=True, exist_ok=True)
        database.init_db()

    def _add(self, show, name, data=b"x" * 1024):
        d = self.lib / show
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_bytes(data)
        return p

    def test_delete_single_episode_removes_video_vtt_and_empty_folder(self):
        from animehub import progress
        vid = self._add("Test Show", "Test Show Episode 1.mp4", b"v" * 2048)
        vtt = self._add("Test Show", "Test Show Episode 1.vtt", b"WEBVTT\n")
        scan = library.scan_library()
        ep = scan[0]["seasons"][0]["episodes"][0]
        progress.set_watched(ep["id"], True)
        preview = library.delete_episode_files([ep["id"]], dry_run=True)
        self.assertEqual(preview, {"ok": True, "dry_run": True, "episodes": 1, "files": 1, "subs": 1,
                                   "bytes": 2048 + len(b"WEBVTT\n")})
        self.assertTrue(vid.exists() and vtt.exists())  # dry_run touches nothing on disk
        res = library.delete_episode_files([ep["id"]])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(res["files"], 1)
        self.assertEqual(res["freed_bytes"], 2048 + len(b"WEBVTT\n"))
        self.assertFalse(vid.exists())
        self.assertFalse(vtt.exists())
        self.assertFalse((self.lib / "Test Show").exists())  # empty show folder pruned
        self.assertTrue(self.lib.exists())  # library root stays
        self.assertEqual(library.scan_library(), [])  # scan cache invalidated
        # Watched progress stays in DB
        with database.db() as c:
            row = c.execute("SELECT watched FROM episodes WHERE id=?", (ep["id"],)).fetchone()
        self.assertEqual(row[0], 1)

    def test_storage_says_what_deleting_frees(self):
        """Decision 136: Library → Storage. One size per episode, its .vtt
        included, and the drive counted once."""
        self._add("Show A", "Show A Episode 1.mp4", b"a" * 500)
        self._add("Show A", "Show A Episode 1.vtt", b"WEBVTT\n")
        self._add("Show A", "Show A Episode 2.mp4", b"b" * 700)
        eps = {e["number"]: e["id"] for e in library.scan_library()[0]["seasons"][0]["episodes"]}
        got = library.storage()
        self.assertEqual(got["episodes"], {eps[1]: 507, eps[2]: 700})
        self.assertEqual(got["total"], shutil.disk_usage(self.lib).total)
        self.assertEqual(library.delete_episode_files([eps[1]], dry_run=True)["bytes"], 507)

    def test_delete_keeps_other_episodes_and_folder(self):
        v1 = self._add("Show A", "Show A Episode 1.mp4", b"a" * 500)
        v2 = self._add("Show A", "Show A Episode 2.mp4", b"b" * 700)
        eps = library.scan_library()[0]["seasons"][0]["episodes"]
        e1 = next(e for e in eps if e["number"] == 1)
        res = library.delete_episode_files([e1["id"]])
        self.assertTrue(res["ok"])
        self.assertFalse(v1.exists())
        self.assertTrue(v2.exists())
        self.assertEqual(len(library.scan_library()[0]["seasons"][0]["episodes"]), 1)

    def test_delete_refuses_symlinks_and_unknown_ids_and_remote_blocks_it(self):
        from animehub import remote
        self.assertIn("/api/delete-files", remote.BLOCKED)
        self.assertIn("error", library.delete_episode_files(["nonexistent-id"]))
        outside = Path(tempfile.mkdtemp(prefix="animehub-out-"))
        self.addCleanup(shutil.rmtree, outside, True)
        secret = outside / "keep.mp4"
        secret.write_bytes(b"important")
        if not system.WINDOWS:
            d = self.lib / "Linked Show"
            d.mkdir()
            link = d / "Linked Show Episode 1.mp4"
            link.symlink_to(secret)
            eps = library.scan_library()[0]["seasons"][0]["episodes"]
            res = library.delete_episode_files([eps[0]["id"]])
            self.assertIn("error", res)
            self.assertTrue(secret.exists())
            self.assertTrue(link.is_symlink())


if __name__ == "__main__":
    unittest.main()
