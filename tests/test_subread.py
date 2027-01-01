"""Subtitles you can read in time (Decision 159): longer lines, telling signs
and dub scripts from full subtitles, and taking another server's."""

import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401
from animehub import downloader, phoneplay, player, subread, subtitles
from animehub.subread import Cue


def cue(start, end, text, an=None):
    return Cue(start, end, an, text)


def full(n=300, shift=0.0):
    """Made-up subtitles of an episode: unevenly spaced, every line 2.5 s."""
    rng, at, out = random.Random(7), 3.0, []
    for i in range(n):
        out.append(cue(round(at + shift, 2), round(at + shift + 2.5, 2), f"Line {i} is spoken here."))
        at += 2.6 + rng.random() * 3
    return out


def signs():
    return [cue(c.start, c.end, f"SIGN {i} UP") for i, c in enumerate(full()[3::20])]


def dub():
    return [c._replace(end=c.start + (.8 if i % 4 == 0 else 2.0), text=f"Dubbed {i}, you know?") for i, c in enumerate(full())]


class Longer(unittest.TestCase):
    def test_a_short_line_stays_through_the_empty_time_after_it(self):
        got = subread.easier([cue(1, 1.6, "That is quite a skill."), cue(9, 11, "Next one is fine.")])
        self.assertAlmostEqual(got[0].end, 1 + 22 / 17, places=2)
        self.assertEqual(got[1], cue(9, 11, "Next one is fine."))

    def test_it_ends_before_the_next_line_and_starts_a_little_sooner_instead(self):
        long = "This one is a good deal too long for its time.\nAnd it has two rows."
        got = subread.easier([cue(5, 6, long), cue(6.1, 9, "The next line\nalso has two rows.")])
        self.assertAlmostEqual(got[0].start, 4.7)
        self.assertLessEqual(got[0].end, 6.1)
        self.assertEqual(got[1].start, 6.1)

    def test_writing_in_the_picture_and_speech_share_the_time(self):
        speech = "If hiding your feelings hurts this much, tell."
        got = subread.easier([cue(10, 10.9, speech), cue(11, 13, "TRAIN DELAYED"), cue(13.1, 15, "I think so too.")])
        self.assertGreater(got[0].end, 11.5)
        self.assertEqual((got[1].an, got[1].start), (8, 11))

    def test_every_sign_is_at_the_top(self):
        got = subread.easier([cue(1, 3, "TRAIN DELAYED"), cue(10, 10.9, "Oh, all right then."), cue(20, 22, "So.")])
        self.assertEqual([c.an for c in got], [8, None, None])

    def test_two_short_rows_come_together(self):
        got = subread.easier([cue(1, 1.8, "All I'm asking in return"), cue(1.9, 2.7, "is that you trust him."), cue(2.8, 5, "Why?\nTell me.")])
        self.assertEqual(got[0].text, "All I'm asking in return\nis that you trust him.")
        self.assertEqual((round(got[0].start, 2), got[0].end), (.7, 2.7))
        self.assertEqual(len(got), 2)

    def test_a_second_row_is_not_given_away_early(self):
        cues = [cue(1, 4, "He waits for a long time."), cue(4.1, 4.7, "It was you all along!"), cue(4.8, 7, "What?\nNo.")]
        self.assertEqual(len(subread.easier(cues)), 3)

    def test_readable_subtitles_stay_as_they_are(self):
        self.assertEqual(subread.easier(full()), full())

    def test_all_capitals_throughout_is_speech(self):
        cues = [cue(i * 3, i * 3 + .7, "HELLO OUT THERE MY FRIEND") for i in range(20)]
        self.assertFalse(any(c.an for c in subread.easier(cues)))

    def test_vtt_and_back(self):
        cues = [cue(1, 2, "<i>Salt & pepper</i> <3\ntwo", 8), cue(3661.5, 3662, "x")]
        text = subread.to_vtt(cues)
        self.assertIn("00:00:01.000 --> 00:00:02.000 line:0%\n<i>Salt &amp; pepper</i> &lt;3\ntwo", text)
        self.assertEqual(subread.parse(text), cues)


class Which(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual([subread.kind(c) for c in (full(), signs(), dub(), [])], ["full", "signs", "dub", "signs"])

    def _better(self, cues, *others):
        return subread.better(cues, range(len(others)), lambda i: subread.to_vtt(others[i]))

    def test_signs_and_dub_scripts_are_replaced(self):
        for cues in (signs(), dub()):
            self.assertEqual(len(self._better(cues, signs(), full())), 300)

    def test_speech_from_the_dub_beats_no_speech(self):
        self.assertEqual(len(self._better(signs(), dub())), 300)
        self.assertIsNone(self._better(dub(), dub()))

    def test_full_subtitles_are_never_touched(self):
        self.assertIsNone(self._better(full(), full()))

    def test_another_cut_is_moved_into_place(self):
        got = self._better(dub(), full(shift=12))
        self.assertAlmostEqual(got[5].start, full()[5].start, delta=.2)

    def test_another_episode_is_refused(self):
        other = [c._replace(start=c.start * 1.37 + i % 5 * .9, end=c.end * 1.37 + i % 5 * .9) for i, c in enumerate(full())]
        self.assertIsNone(self._better(dub(), other))

    def test_a_server_that_fails_is_passed_over(self):
        def fetch(i):
            if not i:
                raise OSError("403")
            return subread.to_vtt(full())
        self.assertEqual(len(subread.better(signs(), [0, 1], fetch)), 300)


class Everywhere(unittest.TestCase):
    def setUp(self):
        subread._found.clear()
        self.offer = ("https://b.example/full.vtt", "https://b.example/", "")

    def test_ani_cli_is_asked_once_an_episode_and_never_for_a_dub(self):
        look = mock.Mock(return_value=([self.offer], lambda o: subread.to_vtt(full())))
        self.assertIsNone(subread.for_episode("stream:1:1", "dub", signs(), look))
        look.assert_not_called()
        for _ in range(2):
            self.assertEqual(len(subread.for_episode("stream:1:1", "sub", signs(), look)), 300)
        look.assert_called_once()

    def test_mpv_gets_the_full_ones_after_the_first_swap(self):
        name = "https://a.example/signs.vtt"
        found, state = {name: None}, {"map": {}, "seen_ext": set()}
        with mock.patch.object(player, "_read_sub", return_value=subread.to_vtt(signs()).encode()), \
                mock.patch.dict(player._active, {"stream:1:2": {"mode": "sub"}}, clear=True), \
                mock.patch.object(phoneplay, "sub_offers", return_value=[self.offer]) as offers, \
                mock.patch.object(phoneplay, "fetch_offer", return_value=subread.to_vtt(full())):
            player._look_at_sub("/tmp/s", found, "stream:1:2", name)
        offers.assert_called_once_with("stream:1:2", "sub", (name,))
        better = [p for p in found.values() if p]
        self.assertIn("Line 7 is spoken here.", better[-1].read_text(encoding="utf-8"))
        # Whatever mpv calls the track by then, the swap is found.
        state["placed"], cmds = found, []
        track = {"id": 2, "type": "sub", "codec": "subrip", "external-filename": list(found)[-1], "selected": True, "title": "x"}
        with mock.patch.object(player, "mpv_ipc", side_effect=lambda _s, c: cmds.append(c)):
            player.place_subs("/tmp/s", state, [track], "stream:1:2")
        self.assertEqual(cmds[1][1], better[-1].as_posix())

    def test_the_phone_gets_them_at_once(self):
        link = {"ep_id": "stream:1:3", "url": "https://a.example/v.m3u8", "referrer": "", "subs": ["https://a.example/s.vtt"],
                "mode": "sub", "others": [self.offer], "ts": phoneplay.time.time()}
        files = {"https://a.example/s.vtt": signs(), self.offer[0]: full()}
        with mock.patch.dict(phoneplay._links, {"tok": link}), \
                mock.patch.object(phoneplay, "fetch_sub", side_effect=lambda u, *a, **k: subread.to_vtt(files[u]).encode()):
            self.assertIn("Line 7 is spoken here.", phoneplay.subtitle("tok", 0))

    def test_a_download_keeps_the_full_ones(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(phoneplay, "sub_offers", return_value=[self.offer]), \
                mock.patch.object(phoneplay, "fetch_offer", return_value=subread.to_vtt(full())):
            video, sub = Path(td) / "Show Episode 4.mp4", Path(td) / "Show Episode 4.vtt"
            video.write_bytes(b"x")
            sub.write_text(subread.to_vtt(signs()), encoding="utf-8")
            downloader._dl_full_subs({"media_id": 1, "token": "4"}, Path(td), "sub")
            self.assertEqual(len(subread.parse(sub.read_text(encoding="utf-8"))), 300)
            self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["Show Episode 4.mp4", "Show Episode 4.vtt"])

    def test_every_servers_subtitles_are_offered_once(self):
        cands = [{"url": "https://a.example/1", "subs": ["https://a.example/s"], "referrer": "r"},
                 {"url": "https://a.example/2", "subs": ["https://a.example/s"], "referrer": "r"},
                 {"url": "https://b.example/1", "subs": ["https://b.example/s"], "referrer": "q", "origin": "o"},
                 {"url": "https://c.example/1", "subs": ["http://127.0.0.1/s"], "referrer": ""},
                 {"url": "https://d.example/1", "subs": [], "referrer": ""}]
        with mock.patch.object(phoneplay, "_inside", side_effect=lambda h: h == "127.0.0.1"):
            self.assertEqual(phoneplay._offers(cands, ["https://a.example/s"]), [("https://b.example/s", "q", "o")])


if __name__ == "__main__":
    unittest.main()
