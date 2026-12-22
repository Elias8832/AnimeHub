"""Discord status (Decision 126): what friends see, and the talk with the
Discord app, against a stand-in one on a real socket (a real named pipe on
Windows)."""

import json
import os
import struct
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401
from animehub import database, discord, player, settings, system
from animehub.config import config

MEDIA = {"title": {"english": "Frieren: Beyond Journey's End", "romaji": "Sousou no Frieren"}, "episodes": 28,
         "format": "TV", "coverImage": {"extraLarge": "https://s4.anilist.co/cover.jpg"}}


class FakeDiscord:
    """Answers like Discord's local server, one client after another."""

    def __init__(self, test, refuse=False, ping=None):
        self.refuse, self.ping, self.got, self.closed, self.conn = refuse, ping, [], threading.Event(), None
        if system.WINDOWS:
            self.path = system.PIPE_PREFIX + "discord-ipc-test-" + uuid.uuid4().hex[:8]
            self.pipe = self._new_pipe()
        else:
            import socket
            d = tempfile.TemporaryDirectory()
            test.addCleanup(d.cleanup)
            self.path = str(Path(d.name) / "discord-ipc-0")
            self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.srv.bind(self.path)
            self.srv.listen(1)
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        test.addCleanup(lambda: self.conn and self.thread.join(5))
        if not system.WINDOWS:
            test.addCleanup(self.srv.close)

    def _new_pipe(self):
        import _winapi
        return _winapi.CreateNamedPipe(self.path, _winapi.PIPE_ACCESS_DUPLEX, _winapi.PIPE_WAIT, 1,
                                       65536, 65536, 0, 0)  # byte mode, as Discord's

    def _accept(self):
        if system.WINDOWS:
            import _winapi
            import msvcrt
            try:
                _winapi.ConnectNamedPipe(self.pipe)
            except OSError as e:
                if e.winerror != 535:  # already connected
                    raise
            return os.fdopen(msvcrt.open_osfhandle(self.pipe, os.O_BINARY), "r+b", buffering=0)
        conn, _ = self.srv.accept()
        f = conn.makefile("rwb", buffering=0)
        conn.close()
        return f

    def send(self, op, obj):
        body = json.dumps(obj).encode()
        self.conn.write(struct.pack("<II", op, len(body)) + body)

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.conn.read(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    def run(self):
        try:
            self.conn = self._accept()
            while True:
                op, n = struct.unpack("<II", self._read(8))
                msg = json.loads(self._read(n))
                self.got.append((op, msg))
                if op == discord.HANDSHAKE and self.refuse:
                    self.send(discord.CLOSE, {"code": 4000, "message": "Invalid Client ID"})
                elif op == discord.HANDSHAKE:
                    self.send(discord.FRAME, {"cmd": "DISPATCH", "evt": "READY", "data": {}})
                elif op == discord.FRAME:
                    self.send(discord.FRAME, {"cmd": msg["cmd"], "evt": None, "nonce": msg["nonce"], "data": {}})
                    if self.ping is not None:
                        self.send(discord.PING, self.ping)
                        self.ping = None
                elif op == discord.PONG:  # these tests ping it last: Discord quits
                    return
        except (EOFError, OSError):
            pass
        finally:
            if self.conn:
                try:
                    self.conn.close()
                except OSError:
                    pass
            self.closed.set()

    def shown(self):
        return [m["args"]["activity"] for op, m in self.got if op == discord.FRAME]


class Case(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.dict(os.environ, {"ANIME_HUB_DISCORD_APP": "1234"}),
                  mock.patch.dict(player._active, {}, clear=True),
                  mock.patch.object(discord, "MIN_GAP", 0)):
            p.start()
            self.addCleanup(p.stop)
        discord._shows.clear()
        config.DATA.mkdir(parents=True, exist_ok=True)
        database.init_db()
        self.genres, self.media, self.slot, self.lists = ["Adventure"], dict(MEDIA), "154587:8", None
        for target, name, fn in ((discord.peersync, "slot_of", lambda ep: self.slot),
                                 (discord.anilist, "media_about", lambda mid: {"genres": self.genres}),
                                 (discord.anilist, "anilist_cache_stale", lambda: self.lists),
                                 (discord.franchise, "media_entry", lambda mid: self.media)):
            p = mock.patch.object(target, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def play(self, **over):
        player._active.clear()
        player._active["ep"] = {"ep_id": "ep", "loading": False, "position": 600.0, "duration": 1440.0,
                                "paused": False, "speed": 1.0, **over}

    def status(self, *fakes):
        p = mock.patch.object(discord, "addresses", lambda: [f.path for f in fakes])
        p.start()
        self.addCleanup(p.stop)
        s = discord.Status()
        self.addCleanup(s.drop)
        return s


class WhatFriendsSee(Case):
    def test_show_episode_cover_and_time(self):
        self.play()
        a = discord.activity(discord.show_of("ep"), player._active["ep"], 10_000)
        self.assertEqual((a["type"], a["status_display_type"]), (3, 2))
        self.assertEqual((a["details"], a["state"]), ("Frieren: Beyond Journey's End", "Episode 8 of 28"))
        self.assertEqual(a["assets"]["large_image"], "https://s4.anilist.co/cover.jpg")
        self.assertEqual(a["timestamps"], {"start": 9_400, "end": 10_840})

    def test_paused_has_no_clock_and_speed_moves_the_end(self):
        self.play(paused=True)
        a = discord.activity(discord.show_of("ep"), player._active["ep"], 10_000)
        self.assertEqual(a["state"], "Paused · Episode 8 of 28")
        self.assertNotIn("timestamps", a)
        self.play(speed=2.0)
        self.assertEqual(discord.activity(discord.show_of("ep"), player._active["ep"], 10_000)["timestamps"]["end"], 10_420)

    def test_movie_and_unknown_length(self):
        self.media.update(format="MOVIE", episodes=1)
        self.assertEqual(discord.show_of("ep")["episode"], "")
        self.media.update(format="TV", episodes=None)
        self.assertEqual(discord.show_of("ep")["episode"], "Episode 8")

    def test_the_users_own_lists_answer_without_asking_anilist(self):
        self.lists = {"entries": [{"id": 154587, "title": "Frieren", "format": "TV", "episodes": 28,
                                   "genres": ["Drama"], "poster": "https://x/y.jpg"}]}
        with mock.patch.object(discord.anilist, "media_about", side_effect=OSError("out of requests")):
            self.assertEqual(discord.show_of("ep"), {"title": "Frieren", "episode": "Episode 8 of 28",
                                                     "cover": "https://x/y.jpg"})
            self.lists["entries"][0]["genres"] = ["Hentai"]
            self.assertEqual(discord.show_of("ep"), {"hidden": "adult"})

    def test_never_shown(self):
        self.genres = ["Hentai"]
        self.assertEqual(discord.show_of("ep"), {"hidden": "adult"})
        self.genres, self.slot = [], None  # a folder AniList doesn't know: its name stays here
        self.assertEqual(discord.show_of("ep"), {"hidden": "unmatched"})
        self.slot = "1:1"
        with mock.patch.object(discord.anilist, "media_about", side_effect=OSError("offline")):
            self.assertEqual(discord.show_of("ep"), {"hidden": "unknown"})  # 18+ or not can't be told


class TheTalk(Case):
    def test_shows_once_then_again_on_pause_and_seek(self):
        fake = FakeDiscord(self)
        s = self.status(fake)
        self.play()
        s.step(1000)
        self.assertEqual(s.state, "showing")
        self.assertEqual(fake.got[0], (discord.HANDSHAKE, {"v": 1, "client_id": "1234"}))
        self.play(position=603.0)
        s.step(1003)  # just played on
        self.assertEqual(len(fake.shown()), 1)
        self.play(position=900.0)
        s.step(1006)
        self.play(position=900.0, paused=True)
        s.step(1009)
        self.assertEqual([a["state"] for a in fake.shown()], ["Episode 8 of 28"] * 2 + ["Paused · Episode 8 of 28"])

    def test_ends_with_playback_but_not_between_episodes(self):
        fake = FakeDiscord(self)
        s = self.status(fake)
        self.play()
        s.step(1000)
        player._active.clear()
        s.step(1003)
        self.assertFalse(fake.closed.wait(0.1))
        s.step(1003 + discord.IDLE_CLOSE)
        self.assertTrue(fake.closed.wait(5))  # Discord clears the status with the connection
        self.assertEqual(s.state, "idle")

    def test_long_pause_clears_it(self):
        fake = FakeDiscord(self)
        s = self.status(fake)
        self.play(paused=True)
        s.step(1000)
        s.step(1000 + discord.PAUSE_CLEAR)
        self.assertTrue(fake.closed.wait(5))

    def test_a_hidden_show_replaces_the_one_before_with_nothing(self):
        fake = FakeDiscord(self)
        s = self.status(fake)
        self.play()
        s.step(1000)
        discord._shows.clear()
        self.genres = ["Hentai"]
        s.step(1003)
        self.assertTrue(fake.closed.wait(5))
        self.assertEqual(s.state, "adult")

    def test_ping_is_answered_and_a_restart_is_noticed(self):
        # Sent from the server's own thread: a Windows synchronous named pipe
        # blocks writes on the handle while another thread is reading it.
        fake, second = FakeDiscord(self, ping={"x": 1}), FakeDiscord(self)
        s = self.status(fake)
        self.play()
        s.step(1000)
        deadline = time.time() + 5
        while not s.client.t.waiting() and time.time() < deadline:
            time.sleep(0.01)
        s.step(1001)
        self.assertTrue(fake.closed.wait(5))
        self.assertIn((discord.PONG, {"x": 1}), fake.got)
        s.step(1002)
        self.assertEqual(s.state, "missing")
        with mock.patch.object(discord, "addresses", lambda: [second.path]):
            s.step(1003)  # not at once
            self.assertEqual((s.state, second.got), ("missing", []))
            s.step(1002 + discord.RETRY)
        self.assertEqual((s.state, len(second.shown())), ("showing", 1))

    def test_no_discord_and_a_refusal(self):
        s = self.status()
        self.play()
        s.step(1000)
        self.assertEqual(s.state, "missing")
        with mock.patch.object(discord.util, "log"):
            s = self.status(FakeDiscord(self, refuse=True))
            s.step(1000)
        self.assertEqual(s.state, "refused")


class TheSwitch(Case):
    def test_off_by_default_and_the_switch_runs_the_worker(self):
        with mock.patch.object(discord, "addresses", lambda: []), mock.patch.object(discord, "TICK", 0.01):
            self.assertEqual(settings.settings_payload()["discord"], {"ok": True, "on": False, "state": "off", "text": ""})
            discord.refresh()
            self.assertIsNone(discord._worker["thread"])
            settings.set_automation("discord_status", True)
            self.addCleanup(settings.set_automation, "discord_status", False)
            discord.refresh()
            t = discord._worker["thread"]
            self.assertTrue(t.is_alive())
            self.assertEqual(discord.payload()["state"], "missing")
            settings.set_automation("discord_status", False)
            discord.refresh()
            t.join(5)
            self.assertFalse(t.is_alive())

    def test_not_offered_without_an_app_or_on_android(self):
        with mock.patch.object(system, "ANDROID", True):
            self.assertFalse(discord.payload()["ok"])
        with mock.patch.dict(os.environ, {"ANIME_HUB_DISCORD_APP": ""}), mock.patch.object(discord, "APP_ID", ""):
            self.assertFalse(discord.payload()["ok"])

    @unittest.skipIf(system.WINDOWS, "sockets are files on POSIX only")
    def test_finds_sandboxed_discords_and_skips_plain_files(self):
        import socket
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {"XDG_RUNTIME_DIR": d, "TMPDIR": d, "TMP": d, "TEMP": d}):
            sub = Path(d) / "app/com.discordapp.Discord"
            sub.mkdir(parents=True)
            (Path(d) / "discord-ipc-0").write_text("not a socket")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.bind(str(sub / "discord-ipc-0"))
                self.assertEqual([a for a in discord.addresses() if a.startswith(d)], [str(sub / "discord-ipc-0")])
