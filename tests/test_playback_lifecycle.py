"""Playback session lifecycle (TODO 24, READINESS B4).

One session transition, one generation guard, one resume rule:

- a retired watcher (superseded by start_play's SIGTERM) must have NO
  effects: no DB writes, no percent overwrite, no completion bookkeeping;
- a session that ended naturally (EOF, user quit, skip marker) still
  completes its bookkeeping even if a same-episode replay raced it;
- start_play's supersede→spawn→register is serialized, one live mpv;
- resume follows the same >1 %/92 % rule the UI labels with;
- seasons order exactly as the UI ranks them, so autoplay's "next" is the
  section the user sees next;
- auto-next carries the chosen file version; missing mpv is an actionable
  error, not a traceback."""
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path, PureWindowsPath
from unittest.mock import MagicMock, Mock, patch

from tests import support
from animehub import anicli, database, library, player, server, streaming, system
from animehub.config import config


def row(ep_id, db):
    with support.sqlite(db) as c:
        return c.execute(
            "SELECT watched, position, duration, last_played FROM episodes WHERE id=?",
            (ep_id,)).fetchone()


class LifecycleBase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "hub.db"
        self.database = patch.object(config, "DB", self.db)
        self.database.start()
        self.addCleanup(self.database.stop)
        database.init_db()
        # No signal ever leaves a test: a fake process's group is no real
        # group, and os.killpg(1) is kill(-1), which logs the user out (TODO 54).
        self.killpg = patch.object(os, "killpg", create=True)  # create: Windows has none
        self.killpg.start()
        self.addCleanup(self.killpg.stop)
        # No skip thread outlives the test: it reads the database, and
        # Windows can't delete a database that is still open.
        self.skips = patch.object(player, "send_skips")
        self.skips.start()
        self.addCleanup(self.skips.stop)

    def tearDown(self):
        with player._active_lock:
            player._active.clear()
        player._session_error.update(ep_id=None, error=None, ts=0.0)

    # Fake processes spell out the session flags hub sets on a real Popen:
    # a bare Mock would invent them — a pty fd for anicli_release to close,
    # and a truthy hub_retired that silences every watcher.
    def register(self, ep_id, proc, version=0):
        with player._active_lock:
            player._active[ep_id] = {"proc": proc, "ep_id": ep_id,
                                  "show_title": "Show", "label": "S1 · E1",
                                  "percent": 0, "version": version}

    def seed(self, ep_id, watched=0, position=0.0, duration=1440.0):
        with database.db() as c:
            c.execute("INSERT INTO episodes(id,watched,position,duration) VALUES(?,?,?,?)",
                      (ep_id, watched, position, duration))


@unittest.skipIf(system.WINDOWS, "POSIX only (TODO 74)")
class ProcessGroupGuardTests(LifecycleBase):
    """stop_process_group only signals a real child's group (TODO 54):
    os.killpg(1) is kill(-1) — every process the user owns — and a test's
    MagicMock pid reads as 1. os.killpg is mocked (LifecycleBase), so a
    regression fails here instead of logging the user out."""

    def stop(self, pid):
        proc = Mock(pid=pid)
        anicli.stop_process_group(proc)
        return proc

    def test_fake_pids_never_reach_killpg(self):
        for pid in (MagicMock(), Mock(), None, 1, 0, -1, os.getpgrp()):
            with self.subTest(pid=pid):
                os.killpg.reset_mock()
                proc = self.stop(pid)
                os.killpg.assert_not_called()
                proc.send_signal.assert_called_once_with(signal.SIGTERM)

    def test_a_real_child_group_is_signalled(self):
        pid = os.getpgrp() + 1000003
        proc = self.stop(pid)
        os.killpg.assert_called_once_with(pid, signal.SIGTERM)
        proc.send_signal.assert_not_called()


class RetiredWatcherTests(LifecycleBase):
    """start_play terminates the replaced mpv with SIGTERM → returncode
    -SIGTERM marks the watcher retired: zero effects, the replacement owns
    tracking (READINESS B4's repro: the old session overwrote the new
    session's 5 % with its own 80 % and marked the episode watched)."""

    def test_retired_watcher_has_no_effects(self):
        old = Mock(hub_pty=None, hub_retired=False)
        old.poll.return_value = -signal.SIGTERM
        old.wait.return_value = -signal.SIGTERM
        new = Mock(hub_pty=None, hub_retired=False)
        self.register("ep1", new, version=0)
        self.seed("ep1", watched=0, position=5.0)  # new session's fresh write
        player.watch_process(old, "ep1", Path(self.directory.name) / "absent.sock")
        watched, position, duration, last_played = row("ep1", self.db)
        self.assertEqual(watched, 0)
        self.assertEqual(position, 5.0)
        self.assertIsNone(last_played)  # retired watcher wrote nothing
        with player._active_lock:
            self.assertIs(player._active.get("ep1", {}).get("proc"), new)  # not popped

    def test_superseded_mid_session_stops_writing(self):
        """The generation guard: an active watcher whose slot is taken over
        stops writing position/percent at the next poll, not at cleanup."""
        sock = Path(self.directory.name) / "fake.sock"
        sock.write_text("")
        old = Mock(hub_pty=None, hub_retired=False)
        old.poll.side_effect = [None, None, None]
        old.wait.side_effect = [subprocess.TimeoutExpired("mpv", 2), 0]
        self.register("ep1", old)
        self.seed("ep1", watched=0, position=0.0)

        reads = {"n": 0}

        def fake_ipc(sock_path, cmd):
            if cmd[:2] == ["set_property", "pause"]:
                return {}
            if cmd[:2] == ["get_property", "duration"]:
                return {"data": 1440.0}
            if cmd[:2] != ["get_property", "time-pos"]:
                return {}  # the skip ranges' chapter-list read
            reads["n"] += 1
            if reads["n"] == 2:
                # The replacement takes the slot between the two polls.
                with player._active_lock:
                    player._active["ep1"]["proc"] = Mock(hub_pty=None, hub_retired=False)
                return {"data": 200.0}
            return {"data": 100.0}

        with patch.object(player, "mpv_ipc", side_effect=fake_ipc):
            player.watch_process(old, "ep1", sock)
        watched, position, duration, last_played = row("ep1", self.db)
        self.assertEqual(position, 100.0)  # only the owned poll wrote
        self.assertEqual(watched, 0)
        with player._active_lock:
            self.assertIsNot(player._active["ep1"]["proc"], old)
            # Not overwritten with the unowned poll's 200 s percent — the
            # last owned value (100 s) stands.
            self.assertAlmostEqual(player._active["ep1"]["percent"], 100 / 1440 * 100, places=5)


class NaturalEndTests(LifecycleBase):
    def test_eof_completion_survives_same_episode_replay(self):
        """A session that reached the end completes its bookkeeping even if
        the user immediately replayed the episode (replacement owns the
        slot, but the EOF was real)."""
        sock = Path(self.directory.name) / "fake.sock"
        sock.write_text("")
        old = Mock(hub_pty=None, hub_retired=False)
        old.poll.side_effect = [None, None]
        old.wait.return_value = 0
        self.register("ep1", Mock(hub_pty=None, hub_retired=False))  # already replaced
        self.seed("ep1", watched=0, position=0.0)

        def fake_ipc(sock_path, cmd):
            if cmd[:2] == ["set_property", "pause"]:
                return {}
            if cmd[:2] == ["get_property", "time-pos"]:
                return {"data": 1438.0}
            if cmd[:2] == ["get_property", "duration"]:
                return {"data": 1440.0}
            return {}

        with patch.object(player, "mpv_ipc", side_effect=fake_ipc):
            player.watch_process(old, "ep1", sock)
        watched, position, duration, last_played = row("ep1", self.db)
        self.assertEqual(watched, 1)
        self.assertEqual(position, 1438.0)

    def test_mpv_dying_before_playback_records_session_error(self):
        """A play click that produced nothing explains itself: the watcher
        records the failure for /api/now instead of failing silently."""
        sock = Path(self.directory.name) / "fake.sock"
        proc = Mock(hub_pty=None, hub_retired=False)
        proc.poll.return_value = 1  # died before the socket appeared
        proc.wait.return_value = 3
        self.register("ep1", proc)
        player.watch_process(proc, "ep1", sock)
        self.assertIn("mpv", player._session_error["error"])
        self.assertEqual(player._session_error["ep_id"], "ep1")

    def test_session_error_not_recorded_for_retired_watcher(self):
        proc = Mock(hub_pty=None, hub_retired=False)
        proc.poll.return_value = -15
        proc.wait.return_value = -15
        self.register("ep1", Mock(hub_pty=None, hub_retired=False))  # someone else owns the slot
        player.watch_process(proc, "ep1", Path(self.directory.name) / "absent.sock")
        self.assertIsNone(player._session_error["error"])

    def test_autoplay_carries_chosen_version(self):
        sock = Path(self.directory.name) / "fake.sock"
        sock.write_text("")
        proc = Mock(hub_pty=None, hub_retired=False)
        proc.poll.side_effect = [None, None]
        proc.wait.return_value = 0
        self.register("ep1", proc, version=2)
        self.seed("ep1", watched=0, position=0.0)

        def fake_ipc(sock_path, cmd):
            if cmd[:2] == ["set_property", "pause"]:
                return {}
            if cmd[:2] == ["get_property", "time-pos"]:
                return {"data": 1439.0}
            if cmd[:2] == ["get_property", "duration"]:
                return {"data": 1440.0}
            return {}

        with patch.object(player, "mpv_ipc", side_effect=fake_ipc), \
                patch.object(player, "autoplay_next") as auto:
            player.watch_process(proc, "ep1", sock)
        auto.assert_called_once_with("ep1", 2, expected_gen=player.play_gen())

    def test_episode_picked_in_mpv_starts_after_it_quits(self):
        """Decision 52: the Episodes list quits mpv with the id in a file.
        The pick is no finish: nothing is marked and the id must be one the
        hub offered."""
        menu = {"ep2": {"online": False, "number": 2}}
        sock = str(Path(self.directory.name) / "s")
        go = system.ipc_go(sock)
        go.write_text("ep2", encoding="utf-8")
        self.assertEqual(player._picked_episode(sock, menu), "ep2")
        self.assertFalse(go.exists())
        go.write_text("somewhere-else", encoding="utf-8")
        self.assertIsNone(player._picked_episode(sock, menu))
        self.assertIsNone(player._picked_episode(sock, menu))  # no file, nothing picked

    def test_controls_are_told_what_plays(self):
        proc = object()
        episodes = [{"id": "ep1", "number": 1, "title": None, "watched": False, "online": False}]
        self.addCleanup(player._active.clear)
        player._active["ep1"] = {"proc": proc, "show_title": "Show", "label": "Season 1 · E1"}
        with patch.object(player, "episode_menu", return_value=episodes), patch.object(player, "mpv_ipc") as ipc:
            player._send_info(proc, "ep1", "sock")
            player._send_info(object(), "ep1", "sock")  # a replaced session stays quiet
        self.assertEqual(ipc.call_count, 1)
        sent = json.loads(ipc.call_args[0][1][2])
        self.assertEqual((sent["title"], sent["current"], sent["episodes"]), ("Show", "ep1", [{**episodes[0], "still": None}]))
        self.assertEqual(player._active["ep1"]["menu"], {"ep1": {**episodes[0], "still": None}})

    def test_the_players_list_gets_pictures_as_files(self):
        """mpv can't load "/epimg/...": it gets the file, and nothing where
        there is none (or where hide_spoilers took the picture out)."""
        config.EPIMGS.mkdir(parents=True, exist_ok=True)
        (config.EPIMGS / "9.1.still.jpg").write_bytes(b"x")
        self.addCleanup((config.EPIMGS / "9.1.still.jpg").unlink)
        got = player._with_stills([{"id": n, "thumb": t} for n, t in enumerate(
            ("/epimg/9.1.still.jpg", "/epimg/9.2.gone.jpg", None, "/epimg/../config.json", "https://x/y.jpg"))])
        self.assertEqual([x["still"] for x in got], [str(config.EPIMGS / "9.1.still.jpg"), None, None, None, None])
        self.assertEqual(got[0]["thumb"], "/epimg/9.1.still.jpg")

    def test_screenshot_folder_reaches_mpv_with_forward_slashes(self):
        """mpv makes a missing parent only between "/": with backslashes,
        no folder and no picture (seen on real Windows, run 41492559848)."""
        calls = []

        def ipc(sock, command):
            calls.append(command)
            return {"data": ""} if command[0] == "get_property" else {"error": "success"}

        with patch.object(player.system, "pictures_dir", return_value=PureWindowsPath(r"C:\Users\Me\My Pictures")), \
                patch.object(player, "mpv_ipc", side_effect=ipc):
            player.screenshots_folder("sock")
        self.assertEqual(calls[-1], ["set_property", "screenshot-directory", "C:/Users/Me/My Pictures/AnimeHub"])

    def test_screenshot_folder_survives_a_busy_pipe(self):
        replies = [OSError("no answer"), {"data": ""}, {"error": "success"}]
        with patch.object(player, "mpv_ipc", side_effect=replies) as ipc, patch.object(player.time, "sleep"):
            player.screenshots_folder("sock")
        self.assertEqual(ipc.call_args[0][1][0], "set_property")

    def test_mpv_list_hides_titles_of_unstarted_episodes(self):
        """Decision 57: the switch reaches mpv's Episodes panel too."""
        slots = [{"id": "a", "number": 1, "title": "Seen", "watched": True, "local": True},
                 {"id": "b", "number": 2, "title": "Playing", "watched": False, "local": True},
                 {"id": "c", "number": 3, "title": "Started", "watched": False, "local": True, "position": 60, "duration": 1440},
                 {"id": "d", "number": 4, "title": "The Twist", "watched": False, "local": True, "position": 0, "duration": 1440},
                 {"id": "e", "number": 5, "title": "Never Played", "watched": False, "local": True}]
        page = {"entries": [{"id": 7, "slots": slots, "online": {"available": False}}]}

        def titles(hide):
            with patch.object(player, "entry_of_episode", return_value=(7, 2)), \
                    patch.object(player.pages, "franchise_view", return_value=page), \
                    patch.object(player.settings, "automation_enabled", return_value=hide):
                return [x["title"] for x in player.episode_menu("b")]

        self.assertEqual(titles(False), ["Seen", "Playing", "Started", "The Twist", "Never Played"])
        self.assertEqual(titles(True), ["Seen", "Playing", "Started", None, None])

    def test_phone_list_has_the_stills_spoilers_kept_back(self):
        """The phone player's Episodes tab shows the show page's stills, online ones too
        (Elias: the list showed no pictures); hide_spoilers keeps them back like titles."""
        slots = [{"id": "a", "number": 1, "thumb": "/epimg/1.jpg", "watched": True, "local": True},
                 {"id": "b", "number": 2, "thumb": "/epimg/2.jpg", "watched": False, "local": False, "online": {"id": "s2"}},
                 {"id": "c", "number": 3, "thumb": "/epimg/3.jpg", "watched": False, "local": False, "online": {"id": "s3"}}]
        page = {"entries": [{"id": 7, "slots": slots, "online": {"available": True}}]}

        def thumbs(hide):
            with patch.object(player, "entry_of_episode", return_value=(7, 2)), \
                    patch.object(player.pages, "franchise_view", return_value=page), \
                    patch.object(player.settings, "automation_enabled", return_value=hide):
                return [x["thumb"] for x in player.episode_menu("b")]

        self.assertEqual(thumbs(False), ["/epimg/1.jpg", "/epimg/2.jpg", "/epimg/3.jpg"])
        self.assertEqual(thumbs(True), ["/epimg/1.jpg", "/epimg/2.jpg", None])

    def test_hide_spoilers_keeps_current_online_episode_on_hybrid_slot(self):
        """A slot with both local and online ids keeps its own title/thumb when
        played online (`pid == ep_id` even though `x["id"]` is the local id)."""
        slots = [{"id": "loc1", "number": 1, "title": "E1", "thumb": "/epimg/1.jpg", "watched": True, "local": True, "online": {"id": "stream:7:1"}},
                 {"id": "loc2", "number": 2, "title": "Now Playing", "thumb": "/epimg/2.jpg", "watched": False, "local": True, "online": {"id": "stream:7:2"}},
                 {"id": "loc3", "number": 3, "title": "Spoiler", "thumb": "/epimg/3.jpg", "watched": False, "local": True, "online": {"id": "stream:7:3"}}]
        page = {"entries": [{"id": 7, "slots": slots, "online": {"available": True}}]}
        with patch.object(player, "entry_of_episode", return_value=(7, 2)), \
                patch.object(player.pages, "franchise_view", return_value=page), \
                patch.object(player.settings, "automation_enabled", return_value=True):
            menu = player.episode_menu("stream:7:2")
        self.assertEqual([x["title"] for x in menu], ["E1", "Now Playing", None])
        self.assertEqual([x["thumb"] for x in menu], ["/epimg/1.jpg", "/epimg/2.jpg", None])

    def test_sleep_timer_outlives_the_episode(self):
        """Decision 53: each episode is its own mpv, so the hub keeps the time."""
        self.addCleanup(player.set_sleep, 0)
        player.set_sleep(30)
        self.assertEqual(player.sleep_info()["minutes"], 30)
        self.assertFalse(player.sleep_due())
        player._sleep["at"] = 1  # long past
        self.assertTrue(player.sleep_due())
        self.assertFalse(player.sleep_due())  # once only
        self.assertIsNone(player.sleep_info())

    def test_accent_is_a_colour_or_nothing(self):
        with patch.object(player, "entry_of_episode", return_value=(7, 1)):
            player.remember_accent("ep1", "#f2a46f")
            player.remember_accent("ep1", "red; drop")
        self.addCleanup(player._accents.clear)
        self.assertEqual(player._accents, {7: "#f2a46f"})

    def test_stop_after_this_episode_skips_autoplay(self):
        """The phone remote's "Stop after this episode" (Decision 43): the
        episode still counts as watched, nothing plays next."""
        sock = Path(self.directory.name) / "fake.sock"
        sock.write_text("")
        proc = Mock(hub_pty=None, hub_retired=False)
        proc.poll.side_effect = [None, None]
        proc.wait.return_value = 0
        self.register("ep1", proc)
        player._active["ep1"]["stop_after"] = True
        self.seed("ep1", watched=0, position=0.0)

        def fake_ipc(sock_path, cmd):
            return {"data": {"time-pos": 1439.0, "duration": 1440.0}.get(cmd[1])} if cmd[0] == "get_property" else {}

        with patch.object(player, "mpv_ipc", side_effect=fake_ipc), \
                patch.object(player, "autoplay_next") as auto, \
                patch.object(player.progress, "completion_for_episode"), \
                patch.object(player.progress, "auto_track_after_play"):
            player.watch_process(proc, "ep1", sock)
        auto.assert_not_called()
        with database.db() as c:
            self.assertEqual(c.execute("SELECT watched FROM episodes WHERE id='ep1'").fetchone()[0], 1)


class StartSteps(LifecycleBase):
    """How far a start is, for the Play button (Decision 152)."""

    def setUp(self):
        super().setUp()
        self.sock = Path(self.directory.name) / "s.sock"
        marker = patch.object(system, "ipc_marker", lambda sock: Path(str(sock) + ".skip"))
        marker.start()
        self.addCleanup(marker.stop)
        self.addCleanup(player.came, self.sock)

    def entry(self, **more):
        self.register("ep1", Mock())
        player._active["ep1"].update({"loading": True, "starts": self.sock, **more})
        return player._active["ep1"]

    def test_the_socket_answering_is_not_the_window(self):
        a = self.entry()
        self.assertEqual((player.start_step("ep1"), player.start_step("other")), ("wait", ""))
        a["loading"] = False  # mpv's socket answers
        self.assertEqual((player.start_step("ep1"), player.is_loading(a)), ("wait", True))
        system.ipc_opened(self.sock).touch()
        self.assertEqual((player.start_step("ep1"), player.is_loading(a)), ("open", True))
        system.ipc_shown(self.sock).touch()
        self.assertEqual((player.start_step("ep1"), player.is_loading(a)), ("shown", False))
        player._remove_ipc_files(self.sock)
        self.assertEqual(list(Path(self.directory.name).glob("s.sock.skip*")), [])
        self.assertFalse(player.is_loading(a))  # once there, it stays

    def test_an_mpv_that_tells_nothing_counts_once_it_plays(self):
        a = self.entry(loading=False)
        a["seen"] = time.monotonic()
        self.assertTrue(player.is_loading(a))
        a["seen"] -= 2
        system.ipc_opened(self.sock).touch()
        self.assertEqual(player.start_step("ep1"), "open")  # its script runs: a slow stream, the window is still to come
        system.ipc_opened(self.sock).unlink()
        self.assertFalse(player.is_loading(a))

    def test_a_kept_player_starts_at_open(self):
        """It had its window before; the click brings it back before the session is registered."""
        system.ipc_opened(self.sock).touch()
        system.ipc_shown(self.sock).touch()
        player.coming("ep1", self.sock)
        self.assertEqual(player.start_step("ep1"), "open")
        system.ipc_shown(self.sock).touch()
        self.assertEqual(player.start_step("ep1"), "shown")
        player.came(self.sock)
        self.assertEqual(player.start_step("ep1"), "")

    def test_the_route_answers_at_the_next_step(self):
        self.entry()
        sent, asked = [], Mock(path="/api/start?id=ep1&step=wait", remote_device=None)
        asked.send_json = lambda body, **kw: sent.append(body)
        t = threading.Thread(target=server.Handler._get, args=(asked,))
        t.start()
        time.sleep(0.15)
        self.assertEqual(sent, [])
        system.ipc_opened(self.sock).touch()
        t.join(5)
        self.assertEqual(sent, [{"step": "open"}])


class StartPlayTransitionTests(LifecycleBase):
    def setUp(self):
        super().setUp()
        self.popen = patch.object(subprocess, "Popen")
        self.popen_mock = self.popen.start()
        self.addCleanup(self.popen.stop)
        self.watcher = patch.object(player, "watch_process", Mock())
        self.watcher.start()
        self.addCleanup(self.watcher.stop)
        self.lua = patch.object(player, "SKIP_CREDITS_LUA",
                                Path(self.directory.name) / "absent.lua")
        self.lua.start()
        self.addCleanup(self.lua.stop)
        self.data = patch.object(config, "DATA", Path(self.directory.name) / "data")
        self.data.start()
        self.addCleanup(self.data.stop)
        (Path(self.directory.name) / "lib" / "Show").mkdir(parents=True)
        (Path(self.directory.name) / "lib" / "Show" / "E01.dub.mkv").write_bytes(b"")
        (Path(self.directory.name) / "lib" / "Show" / "E01.sub.mkv").write_bytes(b"")
        self.library = patch.object(config, "LIBRARY", Path(self.directory.name) / "lib")
        self.library.start()
        self.addCleanup(self.library.stop)
        self.ep = {"id": "ep1", "number": 1,
                   "files": [{"path": "Show/E01.sub.mkv", "label": "sub"},
                             {"path": "Show/E01.dub.mkv", "label": "dub"}]}
        self.show = {"title": "Show", "seasons": [
            {"label": "Season 1", "season": 1, "episodes": [self.ep]}]}
        self.lookup = patch.object(library, "episode_by_id", lambda eid: (self.show, self.ep))
        self.lookup.start()
        self.addCleanup(self.lookup.stop)

    def args(self):
        return self.popen_mock.call_args[0][0]

    def test_version_reaches_mpv_and_active_entry(self):
        res = player.start_play("ep1", version=1)
        self.assertTrue(res["ok"])
        self.assertEqual(self.args()[1], str(Path(self.directory.name) / "lib" / "Show" / "E01.dub.mkv"))
        with player._active_lock:
            self.assertEqual(player._active["ep1"]["version"], 1)

    def test_second_play_supersedes_the_first(self):
        """One live session: the second play terminates the first process
        and owns the single slot (serialized transition). A fake process is
        no real process group, so stop_process_group signals the process
        itself (TODO 54) — never os.killpg."""
        player.start_play("ep1")
        first = self.popen_mock.return_value
        self.popen_mock.return_value = Mock()
        player.start_play("ep1", version=0)
        first.send_signal.assert_called_once_with(signal.SIGTERM)
        os.killpg.assert_not_called()
        with player._active_lock:
            self.assertEqual(len(player._active), 1)
            self.assertIs(player._active["ep1"]["proc"], self.popen_mock.return_value)

    def test_no_mpv_watch_later_state_is_created(self):
        """hub.db is the only resume store (TODO 24): mpv's own
        --save-position-on-quit would fight an intentional restart/reset."""
        player.start_play("ep1")
        self.assertFalse(any(a.startswith("--save-position-on-quit") for a in self.args()))

    def test_missing_mpv_is_an_actionable_error(self):
        self.popen_mock.side_effect = FileNotFoundError()
        res = player.start_play("ep1")
        self.assertIn("error", res)
        self.assertIn("mpv", res["error"])
        with player._active_lock:
            self.assertEqual(player._active, {})
        self.popen_mock.side_effect = None

    def test_mpv_stderr_is_captured_not_discarded(self):
        player.start_play("ep1")
        log = Path(self.directory.name) / "data" / "mpv-stderr.log"
        self.assertTrue(log.exists())
        self.assertIn(b"===", log.read_bytes())


class ResumeRuleTests(LifecycleBase):
    """The 1 % rule is shared with the UI's resumable() (TODO 24): a
    'Resume' label always actually resumes — the old 60 s floor disagreed
    in the 1–60 s zone."""

    def setUp(self):
        super().setUp()
        self.popen = patch.object(subprocess, "Popen")
        self.popen_mock = self.popen.start()
        self.addCleanup(self.popen.stop)
        self.watcher = patch.object(player, "watch_process", Mock())
        self.watcher.start()
        self.addCleanup(self.watcher.stop)
        self.lua = patch.object(player, "SKIP_CREDITS_LUA",
                                Path(self.directory.name) / "absent.lua")
        self.lua.start()
        self.addCleanup(self.lua.stop)
        (Path(self.directory.name) / "lib" / "Show").mkdir(parents=True)
        (Path(self.directory.name) / "lib" / "Show" / "E01.mp4").write_bytes(b"")
        self.library = patch.object(config, "LIBRARY", Path(self.directory.name) / "lib")
        self.library.start()
        self.addCleanup(self.library.stop)
        self.ep = {"id": "ep1", "number": 1, "files": [{"path": "Show/E01.mp4", "label": "default"}]}
        self.show = {"title": "Show", "seasons": [
            {"label": "Season 1", "season": 1, "episodes": [self.ep]}]}
        self.lookup = patch.object(library, "episode_by_id", lambda eid: (self.show, self.ep))
        self.lookup.start()
        self.addCleanup(self.lookup.stop)

    def start_arg(self):
        starts = [a for a in self.popen_mock.call_args[0][0] if a.startswith("--start=")]
        return starts[0] if starts else None

    def test_small_position_resumes(self):
        """28.8 s of a 24-minute episode (2 %): the UI says Resume, so the
        backend must resume — the old 60 s floor restarted instead."""
        self.seed("ep1", watched=0, position=28.8)
        player.start_play("ep1")
        self.assertEqual(self.start_arg(), "--start=0:28")

    def test_sub_percent_position_restarts(self):
        self.seed("ep1", watched=0, position=7.2)  # 0.5 %
        player.start_play("ep1")
        self.assertIsNone(self.start_arg())

    def test_unwatched_past_cutoff_still_resumes(self):
        """Acceptance check 2: pos >= 92 % without watched=1 is resumable."""
        self.seed("ep1", watched=0, position=1350.0)
        player.start_play("ep1")
        self.assertEqual(self.start_arg(), "--start=22:30")

    def test_play_from_the_start_skips_the_saved_point(self):
        """The episode menu's "Play from the start" (Elias, 2026-10-24)."""
        self.seed("ep1", watched=0, position=600.0)
        player.start_play("ep1", from_start=True)
        self.assertIsNone(self.start_arg())

    def test_stopped_rewatch_resumes(self):
        """A watched episode stopped under 92 % resumes — the tile shows that point too."""
        self.seed("ep1", watched=1, position=185.0)
        player.start_play("ep1")
        self.assertEqual(self.start_arg(), "--start=3:5")


class SeasonOrderTests(LifecycleBase):
    """One authoritative order (TODO 24): backend seasons sort exactly as
    the UI's seasonRank — seasons first, then parts, then the rest — so
    autoplay chains Season 2 after Season 1, not Part 1."""

    def build(self):
        lib = Path(self.directory.name) / "lib"
        for d in ("Show/Season 1", "Show/Season 2", "Show/Part 1", "Show/Part 2"):
            (lib / d).mkdir(parents=True, exist_ok=True)
        (lib / "Show/Season 1/Show E01.mkv").write_bytes(b"")
        (lib / "Show/Season 1/Show E02.mkv").write_bytes(b"")
        (lib / "Show/Season 2/Show E01.mkv").write_bytes(b"")
        (lib / "Show/Part 1/Show E01.mkv").write_bytes(b"")
        (lib / "Show/Part 2/Show E01.mkv").write_bytes(b"")
        self.library = patch.object(config, "LIBRARY", lib)
        self.library.start()
        self.addCleanup(self.library.stop)

    def test_scan_orders_seasons_like_the_ui(self):
        self.build()
        scan = library.scan_library()
        show = next(s for s in scan if s["title"] == "Show")
        self.assertEqual([sea["label"] for sea in show["seasons"]],
                         ["Season 1", "Season 2", "Part 1", "Part 2"])

    def test_autoplay_next_after_season_is_next_season(self):
        """The old backend order (parts first, sharing Season 1's key) made
        the last Season 1 episode chain into Part 1."""
        self.build()
        scan = library.scan_library()
        show = next(s for s in scan if s["title"] == "Show")
        s1 = next(sea for sea in show["seasons"] if sea["label"] == "Season 1")
        nxt = player.next_up(s1["episodes"][-1]["id"])["id"]  # an episode id
        s2 = next(sea for sea in show["seasons"] if sea["label"] == "Season 2")
        self.assertEqual(nxt, s2["episodes"][0]["id"])


class QuietFailureTests(LifecycleBase):
    """A session that ends without playing says why, and no session
    outlives its watcher (full code review, 2026-11)."""

    def connected_then(self, rc, failure=None):
        sock = Path(self.directory.name) / "fake.sock"
        sock.write_text("")
        proc = Mock(hub_pty=None, hub_retired=False)
        proc.poll.side_effect = [None, None]  # connects, then one poll
        proc.wait.return_value = rc  # exits before mpv ever reports a position
        self.register("ep1", proc)
        with patch.object(player, "mpv_ipc", return_value={}):
            player.watch_process(proc, "ep1", sock, failure=failure)
        return sock

    def test_mpv_failing_after_its_socket_opened_says_so(self):
        self.connected_then(2)
        self.assertIn("exit code 2", player._session_error["error"])
        self.assertEqual(player._session_error["ep_id"], "ep1")

    def test_a_stream_failing_after_its_socket_opened_reports_or_retries(self):
        failure = Mock(return_value="Couldn't play E3.")
        self.connected_then(2, failure)
        failure.assert_called_once_with(2)
        self.assertEqual(player._session_error["error"], "Couldn't play E3.")

    def test_quitting_while_it_loads_is_no_error(self):
        self.connected_then(0)
        self.assertIsNone(player._session_error["error"])

    def test_a_player_that_never_starts_is_ended_and_explained(self):
        proc = Mock(hub_pty=None, hub_retired=False)
        proc.poll.return_value = None  # still running, never opens a socket
        proc.wait.return_value = -9
        self.register("ep1", proc)
        with patch.object(anicli, "stop_process_group") as stop:
            player.watch_process(proc, "ep1", Path(self.directory.name) / "absent.sock", startup=0)
        stop.assert_called_once_with(proc, system.SIGKILL)
        self.assertIn("didn't start within 0 s", player._session_error["error"])
        with player._active_lock:
            self.assertNotIn("ep1", player._active)

    def test_a_watcher_error_leaves_no_ghost_session(self):
        import sqlite3
        sock = Path(self.directory.name) / "fake.sock"
        sock.write_text("")
        proc = Mock(hub_pty=None, hub_retired=False)
        proc.poll.return_value = None
        proc.wait.return_value = 0
        self.register("ep1", proc)

        def fake_ipc(sock_path, cmd):
            return {"data": 100.0} if cmd[:2] == ["get_property", "time-pos"] else \
                {"data": 1440.0} if cmd[:2] == ["get_property", "duration"] else {}

        with patch.object(player, "mpv_ipc", side_effect=fake_ipc), patch.object(player, "send_info"), \
                patch.object(player, "save_position", side_effect=sqlite3.OperationalError("database is locked")):
            player.watch_process(proc, "ep1", sock)
        with player._active_lock:
            self.assertNotIn("ep1", player._active)
        if not system.WINDOWS:  # Windows talks over a named pipe: nothing to delete
            self.assertFalse(sock.exists())
        proc.wait.assert_called_with()  # it waited for the player to end first

    def test_autoplay_that_cannot_start_says_why(self):
        with patch.object(player, "start_play", return_value={"error": "file missing"}), \
                patch.object(player, "aniskip_question", return_value=False):
            player._chain_to("ep1", {"id": "ep2", "source": "local"}, 0)
        self.assertEqual((player._session_error["ep_id"], player._session_error["error"]), ("ep2", "file missing"))

    def test_unmatched_folder_menu_shows_what_was_watched(self):
        eps = [{"id": "a", "number": 1, "watched": True}, {"id": "b", "number": 2, "watched": False}]
        show = {"seasons": [{"episodes": eps}]}
        with patch.object(player, "entry_of_episode", return_value=None), \
                patch.object(player.library, "episode_by_id", return_value=(show, eps[1])):
            self.assertEqual([x["watched"] for x in player.episode_menu("b")], [True, False])



class SwitchTakeoverTests(LifecycleBase):
    """A Sub/Dub switch whose new player ends or never plays keeps the old
    one: it plays on and stays the tracked session (Elias, 2026-11). Only a
    new player that plays ends the old one."""

    def setUp(self):
        super().setUp()
        self.addCleanup(streaming._session_notice.update, msg=None, ts=0.0)
        self.old = Mock(hub_pty=None, hub_retired=False, hub_handoff=False)
        self.old.poll.return_value = None
        self.new = Mock(hub_pty=None, hub_retired=False)

    def hand_over(self, ep_id="e1", sock=None):
        """What start_play/start_stream do with a handoff: the old player
        stays, flagged, and the new one takes the slot."""
        player.retire_session(self.old, {"old": self.old})
        with player._active_lock:
            player._active.clear()
            player._active[ep_id] = {"proc": self.new, "ep_id": ep_id, "loading": True, "sock": sock}

    def test_a_new_player_that_dies_leaves_the_old_one_playing(self):
        self.new.poll.return_value = 2  # the dub file wouldn't open
        self.register("e1", self.old)
        with player._active_lock:
            player._active["e1"].update(sock="/old", switch="dub", percent=40)
        sent = []

        def ipc(sock, cmd, timeout=2.0):
            sent.append((sock, cmd))
            return {"data": 120.0} if cmd[:2] == ["get_property", "time-pos"] else None

        def start(ep_id, version, handoff):
            self.assertIs(handoff["old"], self.old)
            self.hand_over(ep_id)
            return {"ok": True}

        ep = {"files": [{"label": "default"}, {"label": "Dub"}]}
        with patch.object(library, "episode_by_id", return_value=({}, ep)), \
                patch.object(player, "start_play", side_effect=start), \
                patch.object(player, "mpv_ipc", side_effect=ipc), \
                patch.object(anicli, "stop_process_group") as stop:
            player._switch("e1", self.old, "/old", "dub")
        with player._active_lock:
            entry = dict(player._active["e1"])
        self.assertIs(entry["proc"], self.old)  # tracked again: /api/now, remote, progress, autoplay
        self.assertEqual((entry["sock"], entry["percent"], entry["switch"], entry["loading"]), ("/old", 40, None, False))
        self.assertFalse(self.old.hub_retired or self.old.hub_handoff)
        self.assertTrue(self.new.hub_retired)
        self.assertEqual(player._session_state("e1", self.old), "own")
        stop.assert_not_called()  # the old one was never ended (the new one had ended already)
        self.assertIn(("/old", ["set_property", "pause", False]), sent)
        notes = [json.loads(c[2]) for _, c in sent if c[:2] == ["script-message", "anime-hub-switch"]]
        self.assertEqual(notes[-1]["state"], "failed")
        self.assertEqual(notes[-1]["text"], "Couldn't switch to the English dub — kept the Japanese audio playing.")
        self.assertEqual(streaming._session_notice["msg"], notes[-1]["text"])

    def test_a_new_player_that_never_plays_is_ended_and_the_old_one_kept(self):
        self.new.poll.return_value = None
        saved = {"proc": self.old, "ep_id": "e1", "sock": "/old"}
        self.hand_over(sock="/new")
        with patch.object(player, "SWITCH_TIMEOUT", 0), patch.object(player, "mpv_ipc", return_value={}), \
                patch.object(anicli, "stop_process_group") as stop:
            self.assertEqual(player._await_takeover("e1", self.old, saved), "kept")
        stop.assert_called_once_with(self.new, system.SIGKILL)
        self.assertIs(player._active["e1"]["proc"], self.old)

    def test_a_new_player_that_plays_ends_the_old_one(self):
        self.new.poll.return_value = None
        self.hand_over(sock="/new")
        with patch.object(player, "mpv_ipc", return_value={"data": 5.0}), \
                patch.object(anicli, "stop_process_group") as stop:
            self.assertEqual(player._await_takeover("e1", self.old, {"proc": self.old}), "played")
        stop.assert_called_once_with(self.old)
        self.assertIs(player._active["e1"]["proc"], self.new)

    def test_another_episode_started_meanwhile_ends_the_old_one(self):
        self.new.poll.return_value = 2
        self.hand_over()
        with player._active_lock:
            player._active.clear()
            player._active["other"] = {"proc": Mock(hub_pty=None, hub_retired=False)}
        with patch.object(anicli, "stop_process_group") as stop:
            self.assertEqual(player._await_takeover("e1", self.old, {"proc": self.old}), "superseded")
        stop.assert_called_once_with(self.old)
        self.assertNotIn("e1", player._active)

    def test_the_old_watcher_waits_out_the_switch_and_tracks_again(self):
        """While the switch is pending the old watcher neither retires
        itself nor writes anything; given its session back, it tracks the
        episode to its end and autoplay follows."""
        sock = Path(self.directory.name) / "old.sock"
        sock.write_text("")
        self.new.poll.return_value = 2
        self.register("e1", self.old)
        self.seed("e1", watched=0, position=0.0)
        saved = dict(player._active["e1"])
        self.old.wait.side_effect = [subprocess.TimeoutExpired("mpv", 2), subprocess.TimeoutExpired("mpv", 0.5), 0, 0]
        reads = {"n": 0}

        def fake_ipc(sock_path, cmd):
            if cmd[:2] == ["get_property", "duration"]:
                return {"data": 1440.0}
            if cmd[:2] != ["get_property", "time-pos"]:
                return {}
            reads["n"] += 1
            if reads["n"] == 2:
                self.hand_over()  # the switch starts: the old watcher must wait
                return {"data": 700.0}
            if reads["n"] == 3:
                self.assertTrue(player._restore("e1", self.old, self.new, saved))
                return {"data": 1439.0}
            return {"data": 100.0}

        with patch.object(player, "mpv_ipc", side_effect=fake_ipc), patch.object(player, "send_info"), \
                patch.object(player, "autoplay_next") as auto:
            player.watch_process(self.old, "e1", sock)
        watched, position, duration, _ = row("e1", self.db)
        self.assertEqual(watched, 1)  # tracked to its end after the restore
        self.assertEqual(position, 1439.0)
        auto.assert_called_once_with("e1", 0, expected_gen=player.play_gen())


class PrematureCutoffTests(LifecycleBase):
    """A dropped HLS stream exits cleanly with rc=0 (reason 'eof') mid-episode.
    The hub detects premature EOF via skip-credits.lua's .eof marker, retries
    online streams once when VPN allows, stops looping if it drops again, and
    preserves prepared-run stderr for diagnosis."""

    def setUp(self):
        super().setUp()
        player._note_manual_start(None)
        streaming._session_notice.update(msg=None, ts=0.0)
        self.addCleanup(player._note_manual_start, None)
        self.addCleanup(streaming._session_notice.update, msg=None, ts=0.0)

    def _run_watch(self, ep_id, pos, dur, eof=None, rc=0, seed=True):
        sock = Path(self.directory.name) / f"cut-{ep_id.replace(':', '-')}.sock"
        sock.write_text("")
        if eof is not None:
            system.ipc_eof(sock).write_text(json.dumps(eof), encoding="utf-8")
        proc = Mock(hub_pty=None, hub_retired=False)
        proc.poll.side_effect = [None, None]
        proc.wait.return_value = rc
        self.register(ep_id, proc)
        if seed:
            self.seed(ep_id, watched=0, position=0.0)

        def fake_ipc(sock_path, cmd):
            if cmd[:2] == ["get_property", "time-pos"]:
                return {"data": pos}
            if cmd[:2] == ["get_property", "duration"]:
                return {"data": dur}
            return {}

        with patch.object(player, "mpv_ipc", side_effect=fake_ipc), patch.object(player, "send_info"), \
                patch.object(player, "send_skips"), patch.object(player, "next_up", return_value={"id": None, "source": None}), \
                patch.object(player.progress, "completion_for_episode"), \
                patch.object(player.progress, "auto_track_after_play"):
            player.watch_process(proc, ep_id, sock)
        return sock

    def test_online_premature_eof_reconnects_cold_and_rewinds(self):
        with patch.object(player.settings, "site_ok", return_value=True), \
                patch.object(streaming, "start_stream", return_value={"ok": True}) as start:
            sock = self._run_watch(
                "stream:141391:1", 618.3, 1429.5,
                eof={"reason": "eof", "pos": 619.7, "dur": 1429.5},
            )
        start.assert_called_once_with(
            "stream:141391:1", cold=True,
            start=619.7 - player.RECONNECT_REWIND, expected_gen=player.play_gen(),
        )
        self.assertIn("reconnecting", streaming._session_notice["msg"].lower())
        self.assertIsNone(player._session_error["error"])
        _, pos, dur, _ = row("stream:141391:1", self.db)
        self.assertAlmostEqual(pos, 619.7 - player.RECONNECT_REWIND, places=1)
        self.assertAlmostEqual(dur, 1429.5, places=1)
        self.assertFalse(system.ipc_eof(sock).exists())

    def test_repeated_cutoff_at_same_spot_stops_retrying_and_explains(self):
        with patch.object(player.settings, "site_ok", return_value=True), \
                patch.object(streaming, "start_stream", return_value={"ok": True}) as start:
            self._run_watch("stream:141391:1", 618.3, 1429.5, eof={"reason": "eof", "pos": 619.7, "dur": 1429.5})
            self._run_watch("stream:141391:1", 619.0, 1429.5, eof={"reason": "eof", "pos": 619.7, "dur": 1429.5}, seed=False)
        self.assertEqual(start.call_count, 1)
        self.assertIn("13 min left", player._session_error["error"])

    def test_online_cutoff_with_vpn_off_does_not_reconnect(self):
        with patch.object(player.settings, "site_ok", return_value=False), \
                patch.object(streaming, "start_stream") as start:
            self._run_watch("stream:141391:1", 618.3, 1429.5, eof={"reason": "eof", "pos": 619.7, "dur": 1429.5})
        start.assert_not_called()
        self.assertIn("VPN is off", player._session_error["error"])
        self.assertIn("13 min left", player._session_error["error"])

    def test_normal_user_quit_does_not_reconnect_or_error(self):
        with patch.object(player.settings, "site_ok", return_value=True), \
                patch.object(streaming, "start_stream") as start:
            self._run_watch("stream:141391:1", 618.3, 1429.5, eof=None, rc=0)
        start.assert_not_called()
        self.assertIsNone(player._session_error["error"])

    def test_natural_eof_marks_watched_and_autoplays(self):
        with patch.object(player.settings, "site_ok", return_value=True), \
                patch.object(streaming, "start_stream") as start, \
                patch.object(player, "autoplay_next") as auto:
            self._run_watch("stream:141391:1", 1428.0, 1429.5, eof={"reason": "eof", "pos": 1429.4, "dur": 1429.5})
        start.assert_not_called()
        auto.assert_called_once_with("stream:141391:1", 0, expected_gen=player.play_gen())
        self.assertIsNone(player._session_error["error"])

    def test_fast_speed_natural_eof_marks_watched_and_autoplays(self):
        """At 2x-4x speed the last 2s poll can sit >3s before EOF; skip-credits.lua's
        exact EOF position still marks watched and triggers autoplay (H11)."""
        with patch.object(player.settings, "site_ok", return_value=True), \
                patch.object(streaming, "start_stream") as start, \
                patch.object(player, "autoplay_next") as auto:
            self._run_watch("stream:141391:1", 1422.0, 1429.5, eof={"reason": "eof", "pos": 1429.4, "dur": 1429.5})
        start.assert_not_called()
        auto.assert_called_once_with("stream:141391:1", 0, expected_gen=player.play_gen())
        watched, pos, _, _ = row("stream:141391:1", self.db)
        self.assertEqual(watched, 1)
        self.assertAlmostEqual(pos, 1429.4, places=1)

    def test_stream_error_past_90_percent_does_not_mark_watched_and_reconnects(self):
        """An HLS error >=90% must NOT call finish_episode (watched/thumb/sync/popup)
        and must reconnect with an explicit start override (H11)."""
        with patch.object(player.settings, "site_ok", return_value=True), \
                patch.object(streaming, "start_stream", return_value={"ok": True}) as start, \
                patch.object(player, "clear_thumb_cache") as clear_thumbs, \
                patch.object(player, "finish_episode") as fin:
            self._run_watch(
                "stream:141391:1", 1350.0, 1440.0,
                eof={"reason": "error", "pos": 1350.0, "dur": 1440.0},
            )
        fin.assert_not_called()
        clear_thumbs.assert_not_called()
        start.assert_called_once_with(
            "stream:141391:1", cold=True,
            start=1350.0 - player.RECONNECT_REWIND, expected_gen=player.play_gen(),
        )
        # Explicit start override bypasses resume_seconds()'s >=92% watched restart rule.
        self.seed("stream:141391:2", watched=1, position=1350.0, duration=1440.0)
        self.assertEqual(player.start_args("stream:141391:2", start=1347.0), ["--start=1347.00"])

    def test_long_movie_cutoff_past_90_percent_reconnects_instead_of_marking_watched(self):
        """A 90-min movie dropping with >90s left (e.g. 5000/5400s = 92.6%) is
        premature and reconnects without falsely marking watched (H11)."""
        with patch.object(player.settings, "site_ok", return_value=True), \
                patch.object(streaming, "start_stream", return_value={"ok": True}) as start, \
                patch.object(player, "finish_episode") as fin:
            self._run_watch(
                "stream:141391:1", 5000.0, 5400.0,
                eof={"reason": "eof", "pos": 5000.0, "dur": 5400.0},
            )
        fin.assert_not_called()
        start.assert_called_once_with(
            "stream:141391:1", cold=True,
            start=5000.0 - player.RECONNECT_REWIND, expected_gen=player.play_gen(),
        )

    def test_delayed_autoplay_and_reconnect_abort_when_play_gen_advanced(self):
        """A newer start_play/start_stream bumps _play_gen so delayed autoplay,
        episode pick, or premature-exit reconnect aborts instead of killing it (H13)."""
        old_gen = player.play_gen()
        player._bump_play_gen()
        with patch.object(player, "start_play") as play, \
                patch.object(streaming, "start_stream") as stream:
            player._chain_to("ep1", {"id": "ep2", "source": "local"}, 0, expected_gen=old_gen)
            player.autoplay_next("ep1", 0, expected_gen=old_gen)
            player._handle_premature_exit(
                "stream:141391:1", 600.0, 1440.0, 0, True,
                {"reason": "eof", "pos": 600.0, "dur": 1440.0}, expected_gen=old_gen,
            )
        play.assert_not_called()
        stream.assert_not_called()
        self.assertIsNone(player._session_error["error"])

    def test_start_stream_releases_launch_lock_across_prepare_go_and_aborts_if_superseded(self):
        """prepare.go() may sleep up to SHOW_WAIT; _launch_lock must stay free so
        another play click isn't blocked, and if superseded the stale prep is ended (H13)."""
        link = {"media_id": 900, "query": "Q", "title": "Q", "idx": 1, "mode": "sub",
                "episodes": ["1"], "episodes_ts": 9e9}
        ep = {"id": "stream:900:1", "number": 1}
        show = {"id": "aid:900", "title": "Q", "seasons": [{"label": "Episodes", "episodes": [ep]}]}
        slot = {"proc": Mock(hub_pty=None, hub_retired=False), "dir": Path(self.directory.name),
                "err": Path(self.directory.name) / "err.log", "sock": "/tmp/s"}
        lock_was_free = []

        def fake_go(prep, flags):
            acquired = player._launch_lock.acquire(blocking=False)
            lock_was_free.append(acquired)
            if acquired:
                player._launch_lock.release()
            # Simulate a newer user click launching during SHOW_WAIT.
            player._bump_play_gen()
            return True

        with patch.object(system, "find_program", return_value="/x/mpv"), \
                patch.object(streaming, "stream_autolink", return_value=link), \
                patch.object(library, "episode_by_id", return_value=(show, ep)), \
                patch.object(player.prepare, "take", return_value=slot), \
                patch.object(player.prepare, "go", side_effect=fake_go), \
                patch.object(player.prepare, "end") as end_prep, \
                patch.object(player, "watch_process") as watch:
            res = streaming.start_stream("stream:900:1")
        self.assertEqual(lock_was_free, [True])
        self.assertTrue(res.get("aborted"))
        end_prep.assert_called_once_with(slot)
        watch.assert_not_called()

    def test_custom_sub_switch_to_zero_delay_and_live_attach_locking(self):
        """M10: switching to a 0.0s custom sub resets sub-delay to 0.0; live attach
        registers in custom_subs before sub-add and rolls back on IPC failure."""
        p1 = str(Path(self.directory.name) / "a.srt")
        p2 = str(Path(self.directory.name) / "b.srt")
        k1 = player._sub_path_keys(p1)
        k2 = player._sub_path_keys(p2)
        state = {
            "map": {**{k: "sub1" for k in k1}, **{k: "sub2" for k in k2}},
            "seen_ext": set(k1) | set(k2),
            "delays": {"sub1": 2.5, "sub2": 0.0},
            "active": "sub1",
        }
        tlist = [{"id": 2, "type": "sub", "external": True, "external-filename": p2, "selected": True}]
        cmds = []
        with patch.object(player, "mpv_ipc", side_effect=lambda s, c: cmds.append(c) or {"error": "success"}), \
                patch.object(player.subtitles, "set_delay") as set_delay:
            player.follow_custom_subs("/tmp/s", "ep1", state, tlist, 2.5)
        self.assertIn(["set_property", "sub-delay", 0.0], cmds)
        set_delay.assert_not_called()
        self.assertEqual(state["delays"]["sub2"], 0.0)

        # attach_live_sub registers before sub-add and rolls back if mpv_ipc fails.
        cstate = {"map": {}, "seen_ext": set(), "delays": {}, "active": "prev"}
        self.register("stream:10:1", Mock(hub_pty=None, hub_retired=False))
        with player._active_lock:
            player._active["stream:10:1"].update(sock="/tmp/s", custom_subs=cstate)
        sub_p = Path(self.directory.name) / "c.srt"
        sub_p.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8")
        seen_during_ipc = []

        def ipc_check(sock, cmd):
            if cmd[0] == "sub-add":
                seen_during_ipc.append(bool(cstate["seen_ext"]))
                raise OSError("gone")
            return {"error": "success"}

        with patch.object(player.subtitles, "file_path", return_value=sub_p), \
                patch.object(player, "mpv_ipc", side_effect=ipc_check):
            ok = player.attach_live_sub("aid:10:1", {"id": "sub3", "label": "Eng", "lang": "en", "delay": 0.0})
        self.assertFalse(ok)
        self.assertEqual(seen_during_ipc, [True])  # registered before sub-add
        self.assertEqual(cstate["map"], {})
        self.assertEqual(cstate["seen_ext"], set())
        self.assertEqual(cstate["active"], "prev")

    def test_local_file_premature_eof_explains_without_restarting(self):
        with patch.object(player, "start_play") as start:
            self._run_watch("ep1", 300.0, 1440.0, eof={"reason": "eof", "pos": 300.0, "dur": 1440.0})
        start.assert_not_called()
        self.assertIn("19 min left", player._session_error["error"])
        self.assertIn("incomplete or damaged", player._session_error["error"])

    def test_mid_playback_crash_reports_error(self):
        self._run_watch("ep1", 300.0, 1440.0, eof=None, rc=2)
        self.assertIn("exit code 2", player._session_error["error"])

    def test_player_flags_enables_hls_segment_retries(self):
        flags = streaming.player_flags("stream:141391:1", "/tmp/test.sock")
        self.assertIn("--demuxer-lavf-o-append=seg_max_retry=5", flags)
        self.assertIn("--stream-lavf-o-append=reconnect_on_http_error=429,500,502,503,504", flags)
        self.assertIn("--stream-lavf-o-append=reconnect_on_network_error=1", flags)
        self.assertTrue(any(f.startswith("--script=") and "stream-guard.lua" in f for f in flags))
        self.assertTrue(all(" " not in f for f in flags))

    def test_stream_reconnect_args_checks_curl_support(self):
        with patch.object(streaming, "_mpv_supports", return_value=True):
            self.assertIn("--curl-enabled=no", streaming.stream_reconnect_args())
        with patch.object(streaming, "_mpv_supports", return_value=False):
            self.assertNotIn("--curl-enabled=no", streaming.stream_reconnect_args())

    def test_archive_prep_stderr_keeps_errors_and_skips_empty(self):
        err = Path(self.directory.name) / "prep-stderr.log"
        err.write_text("", encoding="utf-8")
        streaming._archive_prep_stderr({"err": err}, "Show", "E1", "dub")
        log = config.DATA / "anicli-stderr.log"
        self.assertFalse(log.exists())
        err.write_text("[ffmpeg/demuxer] hls: Failed to open segment 207\n", encoding="utf-8")
        streaming._archive_prep_stderr({"err": err}, "Show", "E1", "dub")
        text = log.read_text(encoding="utf-8")
        self.assertIn("Show E1 (dub)", text)
        self.assertIn("Failed to open segment 207", text)

    def test_real_mpv_skip_credits_eof_marker_and_hls_retry(self):
        import http.server
        import os
        import shutil
        import threading
        import time
        if not (shutil.which("mpv") and shutil.which("ffmpeg")):
            self.skipTest("mpv and ffmpeg required")
        d = Path(self.directory.name) / "hls"
        d.mkdir()
        subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=duration=10:size=160x90:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "20", "-c:a", "aac",
            "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
            str(d / "index.m3u8"),
        ], check=True)
        hits, mode = {}, {"fail_from": 2, "fail_count": 99}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                name = os.path.basename(self.path)
                hits[name] = hits.get(name, 0) + 1
                if name.startswith("index") and name.endswith(".ts"):
                    if int(name[5:-3]) >= mode["fail_from"] and hits[name] <= mode["fail_count"]:
                        self.send_response(500); self.end_headers(); return
                data = (d / name).read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            # 1) Permanent segment outage -> skip-credits.lua writes .eof with premature pos < dur.
            sock = d / "cut.sock"
            env = {**os.environ, **player.mpv_env(sock)}
            subprocess.run([
                "mpv", "--no-config", "--vo=null", "--ao=null", "--speed=10",
                f"--script={player.SKIP_CREDITS_LUA}",
                f"http://127.0.0.1:{port}/index.m3u8",
            ], env=env, capture_output=True, timeout=20, check=True)
            eof = player._eof_marker(sock)
            self.assertIsNotNone(eof)
            self.assertEqual(eof["reason"], "eof")
            self.assertLess(eof["pos"], 6.0)
            self.assertGreater(eof["dur"], 9.0)

            # 2) Transient 4x error -> seg_max_retry=5 recovers and plays to the real end.
            hits.clear()
            mode.update(fail_from=2, fail_count=4)
            sock2 = d / "ok.sock"
            env2 = {**os.environ, **player.mpv_env(sock2)}
            subprocess.run([
                "mpv", "--no-config", "--vo=null", "--ao=null", "--speed=10",
                "--demuxer-lavf-o-append=seg_max_retry=5",
                f"--script={player.SKIP_CREDITS_LUA}",
                f"http://127.0.0.1:{port}/index.m3u8",
            ], env=env2, capture_output=True, timeout=20, check=True)
            eof2 = player._eof_marker(sock2)
            self.assertIsNotNone(eof2)
            self.assertGreater(eof2["pos"], 9.0)

            # 3) Normal quit (IPC ["quit"]) leaves NO .eof marker.
            mode.update(fail_from=99, fail_count=0)
            sock3 = player.ipc_socket_path()
            env3 = {**os.environ, **player.mpv_env(sock3)}
            proc = subprocess.Popen([
                "mpv", "--no-config", "--vo=null", "--ao=null",
                f"--input-ipc-server={sock3}",
                f"--script={player.SKIP_CREDITS_LUA}",
                f"http://127.0.0.1:{port}/index.m3u8",
            ], env=env3, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(player._remove_ipc_files, sock3)
            try:
                deadline = time.time() + 10
                while time.time() < deadline and proc.poll() is None:
                    if system.ipc_ready(sock3):
                        try:
                            player.mpv_ipc(sock3, ["quit"])
                            break
                        except OSError:
                            pass
                    time.sleep(0.05)
                proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            self.assertIsNone(player._eof_marker(sock3))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_real_mpv_hls_429_backoff_and_hole_guard(self):
        """HTTP 429 cooldowns on split video+audio HLS streams back off cleanly
        with zero skipped segments; a permanent 404 hole sets stream-hole so
        keep-ready.lua refuses to keep the poisoned cache."""
        import http.server
        import os
        import shutil
        import threading
        import time
        from animehub.config import KEEP_READY_LUA, STREAM_GUARD_LUA
        if not (shutil.which("mpv") and shutil.which("ffmpeg")):
            self.skipTest("mpv and ffmpeg required")
        d = Path(self.directory.name) / "hls429"
        v_dir, a_dir = d / "v", d / "a"
        v_dir.mkdir(parents=True)
        a_dir.mkdir(parents=True)
        subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=duration=12:size=160x90:rate=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "20",
            "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
            "-hls_segment_filename", str(v_dir / "seg%03d.ts"),
            str(v_dir / "index.m3u8"),
        ], check=True)
        subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
            "-c:a", "aac", "-b:a", "64k",
            "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
            "-hls_segment_filename", str(a_dir / "seg%03d.ts"),
            str(a_dir / "index.m3u8"),
        ], check=True)

        state = {"mode": "429", "ban_until": 0.0, "reqs": 0, "ok_v": set(), "ok_a": set(), "429s": 0}
        lock = threading.Lock()

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def busy(self):
                state["429s"] += 1
                self.send_response(429)
                self.send_header("Retry-After", "30")  # longer than reconnect_delay_max: FFmpeg would give up
                self.end_headers()
            def do_GET(self):
                rel = self.path.lstrip("/")
                if rel.endswith(".ts"):
                    with lock:
                        if state["mode"] == "404" and rel == "v/seg002.ts":
                            self.send_response(404); self.end_headers(); return
                        if state["mode"] == "429":
                            now = time.monotonic()
                            if now < state["ban_until"]:
                                self.busy(); return
                            state["reqs"] += 1
                            if state["reqs"] == 4:
                                state["ban_until"] = now + 2.5
                                self.busy(); return
                        if rel.startswith("v/"):
                            state["ok_v"].add(rel)
                        elif rel.startswith("a/"):
                            state["ok_a"].add(rel)
                data = (d / rel).read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            # 1) 429 cooldown with unlimited cache: reconnect backoff fetches all 6/6 video + 6/6 audio with 0 skips.
            log1 = d / "ok429.log"
            subprocess.run([
                "mpv", "--no-config", "--vo=null", "--ao=null", "--speed=10",
                f"--audio-file=http://127.0.0.1:{port}/a/index.m3u8",
                "--cache=yes", "--demuxer-readahead-secs=86400",
                "--demuxer-max-bytes=100GiB", "--demuxer-max-back-bytes=100GiB",
                "--demuxer-lavf-o-append=seg_max_retry=5",
                *streaming.stream_reconnect_args(),
                f"--script={STREAM_GUARD_LUA}",
                f"--log-file={log1}", "--msg-level=all=warn,ffmpeg/demuxer=v",
                f"http://127.0.0.1:{port}/v/index.m3u8",
            ], capture_output=True, timeout=25, check=True)
            txt1 = log1.read_text(encoding="utf-8", errors="replace")
            self.assertGreater(state["429s"], 0)
            self.assertEqual(len(state["ok_v"]), len(list(v_dir.glob("*.ts"))))
            self.assertEqual(len(state["ok_a"]), len(list(a_dir.glob("*.ts"))))
            self.assertNotIn("failed too many times, skipping", txt1)

            # 1b) Verify preloading still reaches eof while paused (and survives 429s with 0 skips).
            with lock:
                state.update(mode="429", ban_until=0.0, reqs=0, ok_v=set(), ok_a=set(), **{"429s": 0})
            obs = d / "obs.lua"
            obs.write_text(
                'mp.add_periodic_timer(0.25, function()\n'
                '  local c = mp.get_property_native("demuxer-cache-state") or {}\n'
                '  if c["eof"] then\n'
                '    print("PAUSED_PRELOAD_OK")\n'
                '    mp.command("quit")\n'
                '  end\n'
                'end)\n',
                encoding="utf-8",
            )
            r_paused = subprocess.run([
                "mpv", "--no-config", "--vo=null", "--ao=null", "--pause",
                f"--audio-file=http://127.0.0.1:{port}/a/index.m3u8",
                "--cache=yes", "--demuxer-readahead-secs=86400",
                "--demuxer-max-bytes=100GiB", "--demuxer-max-back-bytes=100GiB",
                "--demuxer-lavf-o-append=seg_max_retry=5",
                *streaming.stream_reconnect_args(),
                f"--script={STREAM_GUARD_LUA}",
                f"--script={obs}",
                f"http://127.0.0.1:{port}/v/index.m3u8",
            ], capture_output=True, text=True, timeout=25, check=True)
            self.assertIn("PAUSED_PRELOAD_OK", r_paused.stdout)
            self.assertGreater(state["429s"], 0)
            self.assertEqual(len(state["ok_v"]), len(list(v_dir.glob("*.ts"))))
            self.assertEqual(len(state["ok_a"]), len(list(a_dir.glob("*.ts"))))

            # 2) Permanent 404 hole -> stream-guard sets user-data/anime-hub/stream-hole=true
            # and keep-ready.lua refuses to hide/keep the poisoned cache.
            with lock:
                state.update(mode="404", ok_v=set(), ok_a=set())
            sock = player.ipc_socket_path()
            env = {**os.environ, **player.mpv_env(sock)}
            proc = subprocess.Popen([
                "mpv", "--no-config", "--vo=null", "--ao=null", "--pause",
                f"--input-ipc-server={sock}",
                "--cache=yes", "--demuxer-readahead-secs=86400",
                "--demuxer-lavf-o-append=seg_max_retry=1",
                *streaming.stream_reconnect_args(),
                f"--script={STREAM_GUARD_LUA}",
                f"--script={KEEP_READY_LUA}",
                f"http://127.0.0.1:{port}/v/index.m3u8",
            ], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(player._remove_ipc_files, sock)
            try:
                hole = False
                deadline = time.time() + 15
                while time.time() < deadline and proc.poll() is None:
                    if system.ipc_ready(sock):
                        try:
                            r = player.mpv_ipc(sock, ["get_property", "user-data/anime-hub/stream-hole"])
                            if r and r.get("data") is True:
                                hole = True
                                break
                        except OSError:
                            pass
                    time.sleep(0.1)
                self.assertTrue(hole, "stream-guard.lua should flag stream-hole on skipped HLS segment")
                # Asking keep-ready.lua to close must quit outright instead of creating .kept.
                player.mpv_ipc(sock, ["script-message", "anime-hub-close"])
                proc.wait(timeout=10)
                self.assertFalse(system.ipc_kept(sock).exists())
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        finally:
            srv.shutdown()
            srv.server_close()


class WatchedRuleAndSupersedeTests(LifecycleBase):
    """Decision (Blue Box S2 long outro) + S3-3 (switching to a different episode)."""

    def test_quitting_at_85_percent_or_inside_ending_marks_watched_and_clears_continue(self):
        from animehub import progress
        # 86% (1240/1440s) with no ending segment -> watched, saved at full duration
        # so resume_seconds() won't keep it in Continue watching (<92% rule).
        with patch.object(progress, "auto_track_after_play"), \
                patch.object(progress, "completion_for_episode"):
            self.assertTrue(player.finish_episode("ep86", 1240.0, 1440.0, False))
        w, pos, dur, _ = row("ep86", self.db)
        self.assertEqual(w, 1)
        self.assertAlmostEqual(pos, 1440.0)
        self.assertEqual(player.resume_seconds("ep86"), 0)

        # 80% (1152/1440s) outside an ending -> NOT watched.
        with patch.object(progress, "auto_track_after_play"), \
                patch.object(progress, "completion_for_episode"):
            self.assertFalse(player.finish_episode("ep80", 1152.0, 1440.0, False,
                                                   segments=[{"kind": "ed", "start": 1260.0, "end": 1440.0}]))
        self.assertIsNone(row("ep80", self.db))

        # 80% (1152/1440s) INSIDE a long ending starting at 1140s -> watched & clears Continue watching.
        with patch.object(progress, "auto_track_after_play"), \
                patch.object(progress, "completion_for_episode"):
            self.assertTrue(player.finish_episode("ep_ed", 1152.0, 1440.0, False,
                                                  segments=[{"kind": "ed", "start": 1140.0, "end": 1440.0}]))
        w, pos, _, _ = row("ep_ed", self.db)
        self.assertEqual(w, 1)
        self.assertAlmostEqual(pos, 1440.0)
        self.assertEqual(player.resume_seconds("ep_ed"), 0)

    def test_switching_to_different_episode_finishes_old_but_same_episode_stays_no_effects(self):
        """S3-3: replacing an episode at >=85% with a DIFFERENT episode marks
        the old one watched; replaying the SAME episode still skips effects."""
        old = {"ep_id": "ep1", "position": 1300.0, "duration": 1440.0, "segments": []}
        with patch.object(player, "finish_episode", return_value=True) as fin, \
                patch.object(player, "clear_thumb_cache"):
            player.finish_superseded(old, "ep1", handoff=False)
            fin.assert_not_called()
            player.finish_superseded(old, "ep2", handoff=True)
            fin.assert_not_called()
            player.finish_superseded(old, "ep2", handoff=False)
            fin.assert_called_once_with("ep1", 1300.0, 1440.0, False, segments=[])


if __name__ == "__main__":
    unittest.main()