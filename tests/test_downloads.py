"""Downloads past the happy path. A film Elias downloaded (Demon Slayer:
Mugen Train, 2026-10-31) sat under Needs a look with 69 leftover files beside
it: yt-dlp gave up part way, ani-cli fetched the film again with ffmpeg, and
the one try at matching the new folder didn't land. Three things hold now:
the folder's release is written down before AniList is asked, a finished
episode keeps no pieces, and a download the last close cut off is tidied at
the next start."""

import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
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


# What ani-cli 5.2 hands ffmpeg when the sound comes apart from the picture.
def apart(url, out):
    way = ["-extension_picky", "0", "-referer", "http://site/", "-headers", "Origin: http://site"]
    return [*way, "-loglevel", "error", "-stats", "-i", url + "v.m3u8", *way, "-i", url + "a.m3u8", "-c", "copy", str(out)]


class Holes(Downloads):
    """The Ramparts of Ice E4 (Elias, 2026-12-27): 91 s of picture gone at
    12:17, the ending's sound gone, downloaded as "done"; 10 of 14 episodes.
    ffmpeg goes past the pieces it can't get, and ani-cli mutes it."""

    def script(self, path, text):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(text.encode())
        path.chmod(0o755)

    def shim(self, args, *dirs):
        env = dict(os.environ, HUB_LOG=system.shell_path(self.lib.parent / "log.txt"), **system.script_env())
        helper = anicli.anicli_ffmpeg_helper()
        env["PATH"] = os.pathsep.join([str(helper.parent), *map(str, dirs), env["PATH"]])
        return subprocess.run([*system.script_argv(str(helper)), *args], env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)

    def fakes(self, ytdlp=True, ok=0):
        """An ffmpeg and a yt-dlp that write down how they were called."""
        d = self.lib.parent / "fakes"
        self.script(d / "ffmpeg", '#!/bin/sh\nfor a; do printf "%s|" "$a"; o=$a; done >>"$HUB_LOG"\n'
                                  'echo >>"$HUB_LOG"\necho video >"$o"\n')
        if ytdlp:
            self.script(d / "yt-dlp", '#!/bin/sh\nprintf "yt-dlp|" >>"$HUB_LOG"\nfor a; do printf "%%s|" "$a"; '
                        '[ "$p" = -o ] && o=$a; p=$a; done >>"$HUB_LOG"\necho >>"$HUB_LOG"\n'
                        'o=$(printf "%%s" "$o" | sed "s/%%%%/%%/g"); echo piece >"$o"; exit %d\n' % ok)
        return d

    def log(self):
        return (self.lib.parent / "log.txt").read_text().splitlines()

    def test_yt_dlp_gets_both_halves_and_ffmpeg_joins_them(self):
        out = self.lib / "100% Show Episode 4.mp4"
        r = self.shim(apart("http://127.0.0.1:9/", system.shell_path(out)), self.fakes())
        self.assertEqual(r.returncode, 0, r.stdout)
        sound, picture, join = self.log()
        for line, url in ((sound, "a.m3u8"), (picture, "v.m3u8")):
            self.assertTrue(line.startswith("yt-dlp|--referer|http://site/|--add-header|Origin: http://site|"), line)
            self.assertIn("|--no-skip-unavailable-fragments|", line)
            self.assertTrue(line.endswith("http://127.0.0.1:9/%s|" % url), line)
        self.assertIn("100% Show Episode 4.picture.part|-i|", join)
        self.assertNotIn("http", join)
        self.assertEqual(os.listdir(self.lib), [out.name])

    def test_ffmpeg_does_it_alone_when_it_must_and_says_what_it_skipped(self):
        """No yt-dlp, or one that gave up. Files on disk are left as asked."""
        out = self.lib / "Show Episode 4.mp4"
        self.shim(apart("http://127.0.0.1:9/", system.shell_path(out)), self.fakes(ok=1))
        expected = []
        raw = apart("http://127.0.0.1:9/", system.shell_path(out))
        i = 0
        while i < len(raw):
            if raw[i] == "-i" and i + 1 < len(raw) and raw[i + 1].startswith(("http://", "https://")):
                expected += ["-reconnect", "1", "-reconnect_on_network_error", "1",
                             "-reconnect_on_http_error", "429,500,502,503,504",
                             "-reconnect_delay_max", "4", "-reconnect_max_retries", "4", "-i", raw[i + 1]]
                i += 2
            else:
                expected.append("level+warning" if i > 0 and raw[i - 1] == "-loglevel" and raw[i] == "error" else raw[i])
                i += 1
        self.assertEqual(self.log()[-1], "|".join(expected) + "|")
        self.assertEqual(os.listdir(self.lib), [out.name])
        joined = system.shell_path(self.lib / "x.mkv")
        self.shim(["-loglevel", "error", "-i", "a b.mp4", joined], self.fakes())
        self.assertEqual(self.log()[-1], "-loglevel|error|-i|a b.mp4|%s|" % joined)

    @unittest.skipUnless(system.find_program("ffmpeg"), "needs ffmpeg")
    def test_a_real_ffmpeg_names_the_pieces_it_skipped(self):
        """The words the hub looks for are ffmpeg's own."""
        web = self.lib.parent / "web"
        web.mkdir()
        subprocess.run([system.find_program("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "sine=d=40", "-c:a", "aac",
                        "-hls_time", "4", "-hls_playlist_type", "vod", "-hls_segment_filename", "a%d.ts", "a.m3u8"],
                       cwd=web, check=True, stdin=subprocess.DEVNULL)
        shutil.copy(web / "a.m3u8", web / "v.m3u8")

        class Site(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a):
                super().__init__(*a, directory=str(web))

            def do_GET(self):
                if self.path in ("/a4.ts", "/a5.ts"):
                    return self.send_error(503)
                super().do_GET()

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        d = self.lib.parent / "no-yt-dlp"
        self.script(d / "yt-dlp", "#!/bin/sh\nexit 1\n")
        args = apart("http://127.0.0.1:%d/" % srv.server_port, system.shell_path(self.lib / "Show Episode 4.mp4"))
        r = self.shim([a for a in args if a not in ("-extension_picky", "0")], d)  # an older ffmpeg doesn't know it
        self.assertGreaterEqual(len(anicli.FFMPEG_HOLE_RE.findall(r.stdout.decode(errors="replace"))), 2, r.stdout)

    def download(self, holes):
        """A download whose ffmpeg skips a piece in the first `holes` runs."""
        runs = self.lib.parent / "runs.txt"
        script = self.lib.parent / "ani-cli-holes"
        cp = b'    cp "$HUB_TEST_FILE" "$ANI_CLI_DOWNLOAD_DIR/Test Show Episode $episode.mp4"\n'
        self.script(script, STAND_IN.replace(cp, cp + (
            '    echo run >>"%s"\n'
            '    [ "$(wc -l <"%s")" -gt %d ] || echo "[hls @ 0x1] [warning] Segment 7 of playlist 0 failed too many times, skipping"\n'
            '    exit 0\n' % (system.shell_path(runs), system.shell_path(runs), holes)).encode()).decode())
        clip = self.lib.parent / "clip.mp4"
        clip.write_bytes(b"x" * 2000)
        job = {"media_id": 900012, "token": "4", "mode": "sub", "show": "Test Show",
               "dest": str(self.lib / "Test Show"), "status": "running", "percent": 0, "error": None}
        link = {"media_id": 900012, "query": "Test Show", "title": "Test Show", "idx": 1,
                "mode": "sub", "episodes": ["4"], "meta": {}}
        with mock.patch.object(anicli, "anicli_path", return_value=str(script)), \
                mock.patch.dict(os.environ, {"HUB_TEST_FILE": system.shell_path(clip)}), \
                mock.patch.object(streaming, "stream_link_get", return_value=link), \
                mock.patch.object(anicli, "can_fallback", return_value=False), \
                mock.patch.object(downloader, "_dl_adopt"):
            downloader._dl_run(job)
        return job, len(runs.read_text().split())

    def test_an_episode_with_holes_is_fetched_once_more(self):
        job, runs = self.download(1)
        self.assertEqual((job["status"], runs), ("done", 2), job)
        self.assertEqual(os.listdir(self.lib / "Test Show"), ["Test Show Episode 4.mp4"])

    def test_an_episode_that_keeps_its_holes_is_not_kept(self):
        job, runs = self.download(9)
        self.assertEqual((job["status"], runs), ("failed", 2), job)
        self.assertIn("Parts of E4 didn't arrive", job["error"])
        self.assertFalse((self.lib / "Test Show").exists())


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

    def test_every_version_counts_and_goes(self):
        """TODO 353: an episode with a sub and a dub file counted and deleted
        only the first."""
        sub = self._add("Show A", "E01.mp4", b"a" * 500)
        dub = self._add("Show A", "E01 (Dub).mp4", b"b" * 300)
        self._add("Show A", "E01 (Dub).vtt", b"WEBVTT\n")
        two = self._add("Show A", "E02.mp4", b"c" * 700)
        eps = {e["number"]: e["id"] for e in library.scan_library()[0]["seasons"][0]["episodes"]}
        self.assertEqual(library.storage()["episodes"], {eps[1]: 807, eps[2]: 700})
        ask = library.delete_episode_files([eps[1], eps[2]], dry_run=True)
        self.assertEqual((ask["episodes"], ask["files"], ask["subs"], ask["bytes"]), (2, 3, 1, 1507))
        self.assertEqual(sorted(ask["versions"]), ["E01 (Dub).mp4", "E01.mp4"])  # E02 has only one: not named
        res = library.delete_episode_files([eps[1]])
        self.assertEqual((res["deleted"], res["files"], res["freed_bytes"]), (1, 2, 807))
        self.assertEqual([p.name for p in sorted(sub.parent.iterdir())], [two.name])
        self.assertFalse(dub.exists())

    def test_versions_named_alike_share_one_subtitle(self):
        self._add("Show A", "E01.mkv", b"a" * 500)
        self._add("Show A", "E01.mp4", b"b" * 300)
        self._add("Show A", "E01.vtt", b"WEBVTT\n")
        ep = library.scan_library()[0]["seasons"][0]["episodes"][0]["id"]
        self.assertEqual(library.storage()["episodes"], {ep: 807})
        ask = library.delete_episode_files([ep], dry_run=True)
        self.assertEqual((ask["bytes"], ask["subs"]), (807, 1))
        self.assertEqual(library.delete_episode_files([ep])["freed_bytes"], 807)

    def test_an_episode_with_a_version_left_is_not_deleted(self):
        self._add("Show A", "E01.mp4", b"a" * 500)
        dub = self._add("Show A", "E01 (Dub).mp4", b"b" * 300)
        ep = library.scan_library()[0]["seasons"][0]["episodes"][0]["id"]
        unlink = Path.unlink

        def held(p, *a, **k):  # Windows: the player has it open
            if p.name == dub.name:
                raise PermissionError
            return unlink(p, *a, **k)
        with mock.patch.object(Path, "unlink", held):
            res = library.delete_episode_files([ep])
        self.assertEqual((res["deleted"], res["files"]), (0, 1))
        self.assertIn(dub.name, res["errors"][0])
        self.assertTrue(dub.exists())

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
