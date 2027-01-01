"""Damaged episodes (Decision 137): what counts as damaged, and above all what
never happens: a file replaced by another version of the episode."""

import json
import os
import re
import shutil
import struct
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import support
from animehub import damage, database, downloader, library, settings, streaming
from animehub.config import config


def box(kind, *parts):
    body = b"".join(parts)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def track(kind, times, lang="und", scale=1000, height=1080):
    code = 0
    for ch in lang:
        code = code << 5 | ord(ch) - 0x60
    n = sum(a * b for a, b in times)
    return box(b"trak", box(b"tkhd", bytes(80), struct.pack(">I", height << 16)),
               box(b"mdia", box(b"mdhd", bytes(12), struct.pack(">IIHH", scale, n, code, 0)),
                   box(b"hdlr", bytes(8), kind, bytes(13)),
                   box(b"minf", box(b"stbl", box(b"stts", bytes(4), struct.pack(">I", len(times)),
                                                 *(struct.pack(">II", *t) for t in times))))))


def mp4(pic=((36000, 40),), snd=((72000, 20),), index=True, tail=b"", **kw):
    """1440 s by default: 25 frames a second, sound in 20 ms steps."""
    parts = [box(b"ftyp", b"isom", bytes(4)), box(b"mdat", b"video")]
    if index:
        parts.append(box(b"moov", box(b"mvhd", bytes(100)), track(b"vide", pic, **kw), track(b"soun", snd, kw.get("lang", "und"))))
    return b"".join(parts) + tail


def put(rel, data, old=True):
    p = config.LIBRARY / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if old:
        t = time.time() - 86400
        os.utime(p, (t, t))
    return p


class Inspect(unittest.TestCase):
    def look(self, data, name="a.mp4"):
        p = support.TMP / name
        p.write_bytes(data)
        self.addCleanup(p.unlink, True)
        info = damage.inspect(p)
        return info, damage.problem(info, 1440)

    def test_a_whole_file(self):
        info, p = self.look(mp4(lang="jpn"))
        self.assertEqual((info["state"], info["secs"], info["height"], info["langs"]), ("ok", 1440, 1080, ["jpn"]))
        self.assertIsNone(p)

    def test_a_file_without_its_index_does_not_open(self):
        self.assertEqual(self.look(mp4(index=False))[1], {"kind": "broken"})
        self.assertEqual(self.look(bytes(5000))[1], {"kind": "broken"})  # an unfinished torrent

    def test_a_file_that_ends_inside_its_data(self):
        front = box(b"ftyp", b"isom", bytes(4)) + mp4()[mp4().index(b"moov") - 4:] + box(b"mdat", bytes(500))  # its index first
        self.assertIsNone(self.look(front)[1])
        self.assertEqual(self.look(front[:-100])[1], {"kind": "cut"})

    def test_a_file_that_stops_early(self):
        self.assertEqual(self.look(mp4(((4500, 40),), ((9000, 20),)))[1], {"kind": "short", "secs": 180, "of": 1440})

    def test_a_missing_piece_is_a_gap_in_picture_and_sound(self):
        pic, snd = ((12500, 40), (1, 5000), (23375, 40)), ((25010, 20), (1, 4900), (46700, 20))
        p = self.look(mp4(pic, snd))[1]
        self.assertEqual((p["kind"], p["at"], p["secs"]), ("gap", 500, 4.9))

    def test_short_gaps_of_only_one_are_left_alone(self):
        self.assertIsNone(self.look(mp4(((12500, 40), (1, 5000), (23375, 40))))[1])
        self.assertIsNone(self.look(mp4(snd=((25000, 20), (1, 2000), (46900, 20))))[1])
        p = self.look(mp4(((12500, 40), (1, 90000), (21250, 40))))[1]
        self.assertEqual((p["kind"], p["at"], p["secs"]), ("video", 500, 90))

    def test_silence_after_the_credits_is_no_damage(self):
        long = mp4(snd=((83000, 20),))  # 220 s more sound than picture, as Mugen Train
        for quiet, want in ((219.0, None), (None, None), (100.0, "video")):
            with mock.patch.object(damage, "_loud", return_value=quiet):
                p = self.look(long)[1]
                self.assertEqual(p and p["kind"], want, quiet)

    def test_sound_that_stops_before_the_picture(self):
        p = self.look(mp4(snd=((67000, 20),)))[1]
        self.assertEqual((p["kind"], p["at"], p["secs"]), ("audio", 1340, 100))

    def test_what_it_cannot_read_is_never_called_damaged(self):
        for data, name in ((b"RIFF" + bytes(200), "a.avi"), (b"\x1aE\xdf\xa3" + bytes(200), "a.mp4"),
                           (b"x", "c.mkv")):
            info, p = self.look(data, name)
            self.assertIsNone(p, (name, info))
        frag = box(b"ftyp", b"isom", bytes(4)) + box(b"moov", box(b"mvex", bytes(8)))
        self.assertEqual(self.look(frag)[0]["state"], "unknown")

    def test_an_mkv_shorter_than_it_says(self):
        head = b"\x1aE\xdf\xa3\x84" + bytes(4) + b"\x18S\x80g"
        self.assertEqual(self.look(head + b"\x40\x64" + bytes(100), "a.mkv")[0]["state"], "unknown")
        self.assertEqual(self.look(head + b"\x40\x64" + bytes(60), "a.mkv")[1], {"kind": "cut"})
        self.assertEqual(self.look(head + b"\x01" + b"\xff" * 7 + bytes(60), "a.mkv")[0]["state"], "unknown")


class Guess(unittest.TestCase):
    def test_names_and_tracks(self):
        for rel, info, want in (("Show/E01.mp4", {"langs": ["und"]}, None), ("Show/E01 (Dub).mp4", {"langs": ["und"]}, "dub"),
                                ("Show/E01.mp4", {"langs": ["jpn"]}, "sub"), ("Show/E01.mp4", {"langs": ["ger"]}, "other"),
                                ("Show/E01 (German Dub).mp4", {"langs": ["und"]}, "other"), ("Show/E01 GerDub.mp4", {}, "other"),
                                ("Show (Deutsch)/E01.mp4", {}, "other"), ("Show/E01.mp4", {"langs": ["jpn", "eng"]}, "other"),
                                ("Show/E01.mp4", {"langs": ["jpn"], "texts": 1}, "other"), ("Show/VOSTFR/E01.mp4", {}, "other")):
            self.assertEqual(damage.guess(rel, info), want, (rel, info))


class Library(unittest.TestCase):
    """A show with one episode that stops early and one that doesn't open."""
    def setUp(self):
        damage._loaded["db"] = None
        support.use_library({"name": "damage", "library": [{"dir": "Show/Season 01", "files": [f"E0{n}.mp4" for n in range(1, 7)]}]})
        self.show = library.scan_library()[0]
        self.eps = self.show["seasons"][0]["episodes"]
        for ep in self.eps:
            put(ep["rel"], mp4())
        self.short = put(self.eps[1]["rel"], mp4(((4500, 40),), ((9000, 20),)))
        self.dead = put(self.eps[2]["rel"], b"\0" * 900)
        self.addCleanup(self.clean)
        library._scan_memo["sig"] = None
        with database.db() as c:
            c.execute("DELETE FROM file_marks")
            c.execute("DELETE FROM file_checks")
        damage._loaded["db"] = None
        self.look()
        for name, value in (("find_program", lambda n: "/usr/bin/" + n),):
            p = mock.patch.object(damage.system, name, value)
            p.start()
            self.addCleanup(p.stop)

    def clean(self):
        with downloader._dl_cv:
            downloader._downloads.clear()

    def look(self):
        scan = library.scan_library()
        damage.check([r for s in scan for ep in library.eps_of(s) for r in damage.rels_of(ep)])
        # Which entry the files are isn't this test's business.
        unit = [{"media_id": 7, "eps": [(ep, ep["number"]) for ep in s["seasons"][0]["episodes"]]} for s in scan if s["id"] == self.show["id"]]
        p = mock.patch.object(damage.mapping, "release_units", lambda s: unit if s["id"] == self.show["id"] else [])
        p.start()
        self.addCleanup(p.stop)

    def row(self, path):
        return next((r for r in damage.found() if library.abs_path(r["path"]) == path), None)

    def texts(self, words, eps, start=100):
        """A subtitle file beside each episode."""
        for ep in eps:
            p = library.abs_path(ep["rel"]).with_suffix(".vtt")
            p.write_text("WEBVTT\n\n" + "".join(f"00:{(start + i * 5) // 60:02}:{(start + i * 5) % 60:02}.000 --> 00:59:00.000\n{words}\n\n"
                                                for i in range(12)), encoding="utf-8")
            self.addCleanup(p.unlink, True)
        damage._memo["key"] = None

    def test_the_other_episodes_say_what_it_likely_is(self):
        self.texts("I don't know what you want, and that is the end of it.", self.eps[3:])
        r = self.row(self.dead)
        self.assertTrue(r["ask"])
        self.assertEqual(r["guess"], "sub")
        self.assertEqual((r["near"]["n"], r["near"]["sub"], r["near"]["number"]), (5, 3, 2))  # E2 is short, but plays

    def test_german_subtitles_beside_it_are_asked_about(self):
        """The sound and the picture would be the same as online: only the
        subtitle file knows, and the new one would take its place."""
        self.assertFalse(self.row(self.short)["ask"])
        self.texts("Ich weiß nicht, was du willst, und das ist auch nicht der Punkt.", [self.eps[1]])
        r = self.row(self.short)
        self.assertEqual((r["ask"], r["guess"], r["text"]), (True, "other", "German"))

    def test_a_german_season_is_asked_about(self):
        self.texts("Ich weiß nicht, was du willst, und das ist auch nicht der Punkt.", [e for e in self.eps if e is not self.eps[1]])
        r = self.row(self.short)
        self.assertEqual((r["ask"], r["guess"], r["near"]["lang"]), (True, "other", "German"))

    def test_a_dub_with_english_subtitles_stays_a_dub(self):
        self.texts("I don't know what you want, and that is the end of it.", [self.eps[0]])
        rel = self.eps[0]["rel"]
        self.assertEqual(damage._says(rel, {"langs": []}, {}), ("sub", "English"))
        self.assertEqual(damage._says(rel, {"langs": ["eng"]}, {}), ("dub", "English"))
        self.assertEqual(damage._says(rel, {"langs": []}, {"mode": "dub"}), ("dub", "English"))

    def signs(self, ep):
        """A whole episode whose subtitle file has only the writing in the picture."""
        video = library.abs_path(ep["rel"])
        video.with_suffix(".vtt").write_text("WEBVTT\n\n00:10.000 --> 00:12.000\nSUPER S\n\n01:10.000 --> 01:12.000\nSPECIAL SALE DAY\n", encoding="utf-8")
        self.addCleanup(video.with_suffix(".vtt").unlink, True)
        self.look()
        return video

    def subs_job(self, video, offers, text=""):
        r, job = self.row(video), {}
        with mock.patch.object(downloader, "enqueue_fixes", side_effect=lambda jobs: job.update(jobs[0], id=1, status="running") or 1), \
                mock.patch.object(downloader, "not_ready", return_value=None):
            self.assertTrue(damage.fix([r["path"]])["ok"])
        with mock.patch.object(damage.streaming, "stream_autolink", return_value={"episodes": [str(r["n"])], "mode": "sub"}), \
                mock.patch.object(downloader.phoneplay, "sub_offers", return_value=offers), \
                mock.patch.object(downloader.phoneplay, "fetch_offer", return_value=text), \
                mock.patch.object(downloader, "_dl_fetch") as video_again:
            downloader._dl_run(job)
        video_again.assert_not_called()
        return job

    FULL = "WEBVTT\n\n" + "\n\n".join(f"{i // 6:02}:{i % 6}0.000 --> {i // 6:02}:{i % 6}3.000\nThis is line {i}." for i in range(1, 90))

    def test_only_signs_translated_is_found_and_gets_full_subtitles(self):
        video = self.signs(self.eps[4])
        before, r = video.stat(), self.row(video)
        self.assertEqual((r["kind"], r["ask"], r["can"]), ("signs", False, True))
        job = self.subs_job(video, ["x"], self.FULL)
        self.assertEqual((job["status"], job["error"]), ("done", None))
        self.assertIn("This is line 7.", video.with_suffix(".vtt").read_text(encoding="utf-8"))
        self.assertEqual(video.stat(), before)
        self.assertIsNone(self.row(video))

    def test_no_better_subtitles_leave_the_file_and_say_so(self):
        video = self.signs(self.eps[4])
        was = video.with_suffix(".vtt").read_bytes()
        for offers, why, note in (([], "silent", None), (["x"], "nosubs", "nosubs")):
            job = self.subs_job(video, offers, was.decode())
            self.assertEqual((job["status"], job["error"], self.row(video)["note"]), ("failed", damage.STAYS[why], note))
        self.assertEqual(video.with_suffix(".vtt").read_bytes(), was)

    def test_a_dub_needs_only_its_signs(self):
        video = self.signs(self.eps[4])
        damage.mark(video, mode="dub")
        self.assertIsNone(self.row(video))

    def job(self, path, **kw):
        r = self.row(path)
        return {"id": 1, "media_id": 7, "token": str(r["n"]), "mode": "sub", "show": "x", "dest": str(path.parent / damage.FOLDER),
                "status": "running", "fix": {"path": r["path"], "ep": r["ep"], "n": r["n"]}, **kw}

    def new(self, data=None):
        p = self.short.parent / damage.FOLDER / "x Episode 2.mp4"
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(data or mp4())
        self.addCleanup(shutil.rmtree, p.parent, True)
        return p

    def test_both_are_found_and_only_the_dead_one_needs_an_answer(self):
        rows = [r for r in damage.found() if r["show_id"] == self.show["id"]]
        self.assertEqual([(r["kind"], r["ask"], r["can"]) for r in rows], [("broken", True, True), ("short", False, True)])

    def test_nothing_here_can_compare_so_it_asks(self):
        with mock.patch.object(damage.system, "find_program", return_value=None):
            damage._gen[0] += 1
            self.assertTrue(self.row(self.short)["ask"])
            r = damage.fix([self.row(self.short)["path"]])
        self.assertEqual((r["queued"], len(r["ask"])), (0, 1))

    def test_a_fresh_unfinished_file_is_not_called_broken_yet(self):
        p = put(self.eps[3]["rel"], b"\0" * 900, old=False)
        self.assertTrue(damage.check([self.eps[3]["rel"]]))
        self.assertIsNone(self.row(p))

    def test_only_the_same_version_replaces_a_file(self):
        before = self.short.read_bytes()
        for said, want in (("sound", "version"), ("picture", "version"), ("unsure", "unsure")):
            with mock.patch.object(damage, "compare", return_value=said):
                self.assertEqual(damage.arrived(self.job(self.short), self.new()), want)
            self.assertEqual(self.short.read_bytes(), before, said)
            self.assertEqual(self.row(self.short)["note"], want)
            self.assertTrue(self.row(self.short)["ask"], "the next try asks first")
        with mock.patch.object(damage, "compare", return_value="same"):
            self.assertIsNone(damage.arrived(self.job(self.short), self.new()))
        self.assertEqual(self.short.read_bytes(), mp4())
        self.assertIsNone(self.row(self.short))

    def test_a_dub_is_tried_when_the_sub_sounds_different_but_only_once(self):
        job = self.job(self.short)
        job["fix"]["other"] = "dub"
        with mock.patch.object(damage, "compare", return_value="sound"):
            self.assertEqual(damage.arrived(job, self.new()), "other")
            self.assertEqual(damage.arrived(job, self.new()), "version")

    def test_other_subtitles_do_not_try_the_dub(self):
        job = self.job(self.short)
        job["fix"]["other"] = "dub"
        with mock.patch.object(damage, "compare", return_value="picture"):
            self.assertEqual(damage.arrived(job, self.new()), "version")

    def test_the_same_damage_again_is_the_sites_own_file(self):
        with mock.patch.object(damage, "compare", return_value="same"):
            self.assertEqual(damage.arrived(self.job(self.short), self.new(self.short.read_bytes())), "site")
            self.assertEqual(self.row(self.short)["note"], "site")
            self.assertEqual(damage.arrived(self.job(self.short), self.new(b"\0" * 50)), "damaged")

    def test_a_user_answer_is_enough_for_a_file_that_does_not_open(self):
        path = self.row(self.dead)["path"]
        with mock.patch.object(downloader, "enqueue_fixes", side_effect=lambda jobs: len(jobs)) as q:
            self.assertEqual(damage.fix([path])["ask"], [path])
            self.assertEqual(damage.fix([path], "dub")["queued"], 1)
        self.assertEqual(q.call_args[0][0][0]["mode"], "dub")
        self.assertIsNone(damage.arrived(self.job(self.dead, mode="dub"), self.new()))
        self.assertEqual(self.dead.read_bytes(), mp4())

    def test_another_language_is_never_downloaded_again(self):
        path = self.row(self.short)["path"]
        self.assertTrue(damage.answer([path], "other")["ok"])
        r = self.row(self.short)
        self.assertEqual((r["note"], r["hidden"]), ("other", True))
        with mock.patch.object(downloader, "enqueue_fixes", return_value=0) as q:
            damage.fix([path])
        self.assertEqual(q.call_args[0][0], [])
        damage.answer([path], "show")
        self.assertFalse(self.row(self.short)["hidden"])

    def test_a_name_that_says_german_is_asked_about(self):
        to = self.short.with_name(self.short.stem + " (German).mp4")
        os.replace(self.short, to)
        self.addCleanup(lambda: to.exists() and to.unlink())
        library._scan_memo["sig"] = None
        damage.check([library.rel_of(to)])
        with mock.patch.object(damage.mapping, "release_units", lambda s: []):
            r = self.row(to)
        self.assertEqual((r["guess"], r["ask"]), ("other", True))

    def test_what_the_app_downloaded_is_known_also_after_a_rename(self):
        damage.downloaded(self.dead, "sub")
        self.assertEqual((self.row(self.dead)["ask"], self.row(self.dead)["mode"]), (False, "sub"))
        damage._loaded["db"] = None  # a restart
        self.assertFalse(self.row(self.dead)["ask"])

    def test_the_stop_point_stays_and_the_length_is_the_new_ones(self):
        ep = self.row(self.short)["ep"]
        with database.db() as c:
            c.execute("INSERT OR REPLACE INTO episodes(id, watched, position, duration) VALUES(?,0,120,180)", (ep,))
        with mock.patch.object(damage, "compare", return_value="same"):
            damage.arrived(self.job(self.short), self.new())
        with database.db() as c:
            self.assertEqual(c.execute("SELECT watched, position, duration FROM episodes WHERE id=?", (ep,)).fetchone(), (0, 120, 1440))

    def test_a_locked_file_stays(self):
        with mock.patch.object(damage, "compare", return_value="same"), mock.patch.object(damage.os, "replace", side_effect=PermissionError):
            self.assertEqual(damage.arrived(self.job(self.short), self.new()), "locked")
        self.assertTrue(self.short.exists())


class Queue(Library):
    """The whole way through the queue with a stand-in for ani-cli."""
    def run_job(self, said, listed=("1", "2", "3")):
        fetched = []

        def spawn(args, env, stdout, stderr, download_dest=None):
            fetched.append(env["ANI_CLI_MODE"])
            (Path(download_dest) / f"x Episode {args[args.index('-e') + 1]}.mp4").write_bytes(mp4())
            return subprocess.Popen(["true"] if os.name != "nt" else ["cmd", "/c", "exit"], stdout=subprocess.PIPE)
        link = {"media_id": 7, "query": "x", "title": "x", "idx": 1, "mode": "sub", "episodes": list(listed), "meta": {}}
        job = {**self.job(self.short, mode=None), "status": "running", "percent": 0, "error": None}
        with mock.patch.object(streaming, "stream_autolink", return_value=link), mock.patch.object(downloader.anicli, "anicli_spawn", spawn), \
             mock.patch.object(downloader.anicli, "anicli_release"), mock.patch.object(downloader, "_notify_download"), \
             mock.patch.object(damage, "compare", side_effect=list(said)):
            downloader._dl_run(job)
        self.assertFalse((self.short.parent / damage.FOLDER).exists(), "nothing is left behind")
        return job, fetched

    def test_sub_then_dub_then_in(self):
        job, fetched = self.run_job(["sound", "same"])
        self.assertEqual((job["status"], fetched), ("done", ["sub", "dub"]))
        self.assertEqual(self.short.read_bytes(), mp4())
        self.assertEqual(damage._marks[damage._stamp(self.short)]["mode"], "dub")

    def test_neither_fits(self):
        before = self.short.read_bytes()
        job, fetched = self.run_job(["sound", "sound"])
        self.assertEqual((job["status"], job["error"], fetched), ("failed", damage.STAYS["version"], ["sub", "dub"]))
        self.assertEqual(self.short.read_bytes(), before)

    def test_the_download_list_can_be_shown(self):
        import threading
        r = self.row(self.short)
        with mock.patch.object(downloader, "_start_worker"), mock.patch.object(downloader, "_dl_cv", threading.Condition()):
            self.assertEqual(damage.fix([r["path"]])["queued"], 1)
            self.assertIn("error", damage.fix([r["path"]]), "it is waiting already")
            self.assertEqual(downloader.downloads_payload()[0]["fix"]["path"], r["path"])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class Compare(unittest.TestCase):
    """The real comparison on made-up episodes: same picture and music, with
    other voices or other burnt-in subtitles."""
    @classmethod
    def setUpClass(cls):
        cls.dir = support.TMP / "compare"
        cls.dir.mkdir(exist_ok=True)

        def make(name, voice, text, height=180):
            # A voice: noise switched on and off in a pattern of its own.
            snd = f"aevalsrc='0.05*sin(300*t)+0.5*(random(0)-0.5)*gt(sin(t*{voice})+sin(t*{voice}*1.7),0.3)':s=8000:d=100"
            boxes = ",".join(f"drawbox=x=iw*{x}:y=ih*0.8:w=iw*0.05:h=ih*0.1:color=white:t=fill" for x in text)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10:d=100", "-f", "lavfi", "-i", snd,
                            "-vf", f"{boxes},scale=-2:{height}", "-pix_fmt", "yuv420p", "-c:v", "mpeg4", "-q:v", "4", "-c:a", "aac", "-shortest",
                            str(cls.dir / name)], check=True, stdin=subprocess.DEVNULL)
            return cls.dir / name
        cls.sub = make("sub.mp4", 1.3, (.25, .4, .6))
        cls.small = make("small.mp4", 1.3, (.25, .4, .6), 120)
        cls.dub = make("dub.mp4", 2.1, (.25, .4, .6))
        cls.german = make("german.mp4", 1.3, (.32, .5, .7))
        # 30 seconds gone from the middle, the rest moved up.
        cls.holed = {}
        for f in (cls.sub, cls.dub):
            to = cls.holed[f.name] = cls.dir / ("holed-" + f.name)
            pick = "between(t,0,45)+gte(t,75)"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(f), "-vf", f"select='{pick}',setpts=N/10/TB", "-af",
                            f"aselect='{pick}',asetpts=N/SR/TB", "-c:v", "mpeg4", "-q:v", "4", "-c:a", "aac", str(to)],
                           check=True, stdin=subprocess.DEVNULL)

    def said(self, a, b):
        return damage.compare(a, b, damage.inspect(a), damage.inspect(b))

    def test_it(self):
        self.assertEqual(self.said(self.sub, self.small), "same")
        self.assertEqual(self.said(self.sub, self.dub), "sound")
        self.assertEqual(self.said(self.sub, self.german), "picture")

    def test_minutes_cut_out_of_the_middle(self):
        """Call of the Night E1 (Dub): 7 minutes gone at 11:50, everything
        after them moved up. Still the same version, and only that."""
        self.assertEqual(self.said(self.holed["sub.mp4"], self.sub), "same")
        self.assertEqual(self.said(self.holed["dub.mp4"], self.dub), "same")
        self.assertEqual(self.said(self.holed["dub.mp4"], self.sub), "sound")
        self.assertEqual(self.said(self.holed["sub.mp4"], self.german), "picture")


@unittest.skipUnless(shutil.which("node"), "node not installed")
class Page(unittest.TestCase):
    """The list under Needs a look and the tile's line."""
    ROW = {"ep": "e1", "path": "Show/E01.mp4", "show_id": "s1", "season": "Season 1", "number": 1, "kind": "short", "secs": 960,
           "of": 1380, "can": True, "ask": False, "guess": None, "note": None, "hidden": False}

    def page(self, body, **row):
        app = (Path(__file__).parent.parent / "web" / "app.js").read_text(encoding="utf-8")
        region = re.search(r"/\* @damage:start \*/(.*?)/\* @damage:end \*/", app, re.S).group(1)
        src = """
            const S = { data: { stream_ready: true, damage: [%s] }, dl: [] };
            let wifi = false, disk = true;
            const wifiPhone = () => wifi, canDelete = () => disk, showById = () => ({ id: "s1", title: "Show", seasons: [{}], ...(S.show || {}) });
            const esc = String, ico = (n) => `<${n}>`, poster = () => "", fmtTime = (n) => `${Math.floor(n / 60)}:${String(n %% 60).padStart(2, "0")}`;
            %s
            console.log(JSON.stringify((() => { %s })()));""" % (json.dumps({**self.ROW, **row}), region, body)
        out = subprocess.run(["node", "-"], input=src, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_what_is_wrong(self):
        why = "return dmgWhy(dmgAll()[0]);"
        self.assertEqual(self.page(why), "Only 16 of 23 min")
        self.assertEqual(self.page(why, kind="broken"), "Doesn't open")
        self.assertEqual(self.page(why, kind="both", secs=4.8, at=340), "5 seconds missing at 5:40")

    def test_only_signs_gets_subtitles_not_a_download(self):
        row = """const h = dmgList(); return [dmgWhy(dmgAll()[0]), h.includes(">Get subtitles<"), h.includes("Download again"), h.includes(">Try again<"), dmgTodo().length,
            lookModel({}).buckets.map((b) => b.k), dmgAllSays([...dmgAll(), ...dmgAll()]).includes("Get all 2 subtitles"), dmgAllSays([...dmgAll(), { kind: "gap" }]).includes("Fix all 2")];"""
        self.assertEqual(self.page(row, kind="signs"), ["Only signs translated", True, False, False, 1, ["signs"], True, True])
        self.assertEqual(self.page(row, kind="signs", note="nosubs")[1:5], [False, False, True, 0])
        self.assertEqual(self.page("S.dl = [{ id: 1, status: 'running', indeterminate: true, fix: { path: 'Show/E01.mp4', subs: true } }]; return dmgTile('e1').t;", kind="signs"),
                         "Looking for subtitles")

    def test_the_row(self):
        row = "return [dmgList().includes('dmgfix'), dmgTodo().length, dmgTile('e1')?.t || null];"
        self.assertEqual(self.page(row), [True, 1, "Only 16 of 23 min"])
        for note in ("version", "site"):  # tried: it would only end the same way
            self.assertEqual(self.page(row, note=note)[:2], [False, 0])
        self.assertEqual(self.page(row, note="other"), [False, 0, None])
        self.assertEqual(self.page(row, hidden=True), [False, 0, None])
        self.assertEqual(self.page("wifi = true; " + row)[:2], [False, 0])

    def test_the_question_puts_the_likeliest_first(self):
        ask = """S.modal = { paths: ["Show/E01.mp4"] };
            Object.assign(globalThis, { dlHead: () => "", dlFoot: () => "", escBtn: () => "", dlBody: (h) => h });
            const h = DmgDlg(); return [[...h.matchAll(/data-v="(\\w+)"><span><b>[^<]*<\\/b>(?:<small>([^<]*))?/g)].map((x) => [x[1], x[2] || ""]), h.includes("<video")];"""
        near = {"n": 10, "sub": 10, "dub": 0, "other": 0, "lang": None, "ep": "e2", "ver": 0, "number": 2, "at": 300}
        rows, clip = self.page(ask, guess="sub", near=near)
        self.assertEqual([r[0] for r in rows], ["sub", "dub", "other"])
        self.assertEqual(rows[0][1], "The other 10 episodes have English subtitles")
        self.assertTrue(clip)
        rows, _ = self.page(ask, guess="dub", near={**near, "sub": 2, "dub": 8})
        self.assertEqual(rows[:2], [["dub", "8 of the other 10 episodes are dubbed"], ["sub", "2 of the other 10 episodes have English subtitles"]])
        rows, _ = self.page(ask, guess="other", near={**near, "sub": 0, "other": 10, "lang": "German"})
        self.assertEqual(rows[0], ["other", "The other 10 episodes have German subtitles"])
        rows, clip = self.page(ask, near={"n": 0, "sub": 0, "dub": 0, "other": 0, "lang": None})
        self.assertEqual(([r[0] for r in rows], clip), (["sub", "dub", "other"], False))

    def test_while_the_new_copy_comes(self):
        tile = "S.dl = [{ id: 1, status: 'running', percent: 40, fix: { path: 'Show/E01.mp4' }, %s }]; return dmgTile('e1').t;"
        self.assertEqual(self.page(tile % ""), "Downloading · 40%")
        self.assertEqual(self.page(tile % "checking: true"), "Comparing with your file")

    def test_the_rows_bar_follows_the_new_copy(self):
        """One bar in one place: the damage, then the download. Only a known share fills it."""
        bar = """S.dl = [{ id: 1, status: "running", percent: 40, fix: { path: "Show/E01.mp4" }, %s }];
            const h = dmgList(); return [h.match(/dmgbar([^"]*)"/)?.[1].trim() ?? null, h.match(/class="run" style="width:(\\d+%%)/)?.[1] || null,
              h.match(/dmglbl"><span>([^<]*)<\\/span><b>([^<]*)/)?.slice(1) || null, h.includes("dlcancel"), h.includes('data-a="dmghide"')];"""
        self.assertEqual(self.page(bar % ""), ["", "40%", ["Downloading", "40%"], True, False])
        self.assertEqual(self.page(bar % "status: 'queued', percent: 0"), ["wait", "0%", ["Waiting", ""], True, False])
        self.assertEqual(self.page(bar % "checking: true, percent: 100"), ["chk", "100%", ["Comparing with your file", ""], True, False])
        self.assertEqual(self.page(bar % "indeterminate: true, size: '88 MB', percent: 0"), ["ind", "100%", ["Downloading", "88 MB"], True, False])
        self.assertEqual(self.page(bar % "status: 'failed', error: 'x'")[1:], [None, None, False, True])

    def test_the_row_says_what_is_wrong_once(self):
        row = "return dmgList().replace(/ aria-label=\"[^\"]*\"/g, '').replace(/<[^>]*>/g, ' ').split(' min').length - 1;"
        self.assertEqual(self.page(row), 1)

    def test_a_folder_in_a_series_names_the_series(self):
        name = "S.show = %s; return dmgName(dmgAll()[0]);"
        self.assertEqual(self.page(name % "null"), "Episode 1")
        self.assertEqual(self.page(name % '{ collection: "Monogatari Series", seasons: [{}, {}] }'), "Monogatari Series · Season 1 · Episode 1")

    def test_needs_a_look_filters_and_steps(self):
        body = """
            S.data.damage = [
              { ep: "e1", path: "Show/E01.mp4", show_id: "s1", season: "Season 1", number: 1, kind: "broken", can: true, ask: true, hidden: false },
              { ep: "e2", path: "Show/E02.mp4", show_id: "s1", season: "Season 1", number: 2, kind: "short", secs: 180, of: 1440, dur: 180, can: true, ask: false, hidden: false },
              { ep: "e3", path: "Show/E03.mp4", show_id: "s1", season: "Season 1", number: 3, kind: "short", secs: 300, of: 1440, dur: 300, can: true, ask: false, hidden: false },
              { ep: "e4", path: "Show/E04.mp4", show_id: "s1", season: "Season 1", number: 4, kind: "gap", secs: 4, at: 500, dur: 1440, can: true, ask: false, hidden: false },
              { ep: "e5", path: "Show/E05.mp4", show_id: "s1", season: "Season 1", number: 5, kind: "gap", secs: 5, at: 600, dur: 1440, can: true, ask: false, hidden: true },
            ];
            const m = { unmatched: [{ id: "u1" }, { id: "u2" }], unclear: [] };
            const all = lookModel(m);
            const tabsHtml = lookTabsHTML(all);
            const listHtml = dmgList(all.rows);
            S.lookF = "short";
            const sh = lookModel(m);
            S.lookF = "un";
            const un = lookModel(m);
            S.lookF = "hid";
            const hid = lookModel(m);
            S.lookF = "unc";
            const fell = lookModel(m);
            S.modal = { paths: ["Show/E01.mp4", "Show/E02.mp4"], total: 2 };
            Object.assign(globalThis, { dlHead: (_t, _s, _a, extra) => extra, dlFoot: () => "", escBtn: () => "", dlBody: (h) => h });
            const dlg = DmgDlg();
            return {
              tabs: all.tabs.map((t) => [t.k, t.n]),
              hasSegBar: tabsHtml.includes("lookseg") && tabsHtml.includes("stdot sh"),
              hasTimeline: listHtml.includes("dmgbar brk") && listHtml.includes("--at:13%") && listHtml.includes("--at:35%") && listHtml.includes("notch"),
              hasPickBtn: listHtml.includes("Pick version") && listHtml.includes("dmgask"),
              shRows: sh.rows.length,
              shHead: lookHeadAct(sh).includes("Download all 2 again"),
              unHead: lookHeadAct(un).includes("Go through all 2"),
              hidRows: hid.rows.length,
              hidRestore: dmgList(hid.rows, { hidden: true }).includes("dmgshow"),
              fellBack: fell.cur,
              hasSteps: dlg.includes("1 of 2"),
              hasKeys: dlg.includes('<kbd class="kb">1</kbd>'),
            };"""
        res = self.page(body)
        self.assertEqual(res["tabs"], [["all", 6], ["broken", 1], ["short", 2], ["gap", 1], ["un", 2], ["hid", 1]])
        self.assertTrue(res["hasSegBar"])
        self.assertTrue(res["hasTimeline"])
        self.assertTrue(res["hasPickBtn"])
        self.assertEqual(res["shRows"], 2)
        self.assertTrue(res["shHead"])
        self.assertTrue(res["unHead"])
        self.assertEqual(res["hidRows"], 1)
        self.assertTrue(res["hidRestore"])
        self.assertEqual(res["fellBack"], "all")
        self.assertTrue(res["hasSteps"])
        self.assertTrue(res["hasKeys"])


if __name__ == "__main__":
    unittest.main()
