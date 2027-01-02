"""Settings tab + setup tour + the AniList automations (TODO 15, Decision 5):
the read/write settings surface, and `auto_track_after_play` — Decision 21's
highest-watched progress push plus Decision 5A's consent-gated auto-add, both
playback-driven, outbox-backed, and guarded by the same container rules as
reconciliation (one release ⇔ one season)."""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tests import support
from animehub import anilist, database, library, mapping, progress, server, settings, sync
from animehub.config import config


TOKEN = {"access_token": "tok", "expires_at": None, "user_id": 42, "user_name": "Elias"}


def show(sid, aid, seasons=1, eps=12, watched=(), airing_total=12):
    """A local show the way scan+merge deliver it: watched flags per episode,
    and the season ranges attach_releases gives it (a one-season folder is
    its match; several seasons map to nothing without a stored franchise)."""
    def season(i, n, watched_nums):
        return {"key": 1, "season": 1, "label": "Season 1",
                "episodes": [{"id": f"{sid}-{i}-{j}", "number": j + 1,
                              "watched": 1 if j in watched_nums else 0,
                              "last_played": "2026-10-16 10:00:00"}
                             for j in range(n)]}
    s = {"id": sid, "title": sid.title(), "collection": None, "kind": "show",
         "meta": {"anilist_id": aid} if aid else None,
         "seasons": [season(i, eps if i == 0 else eps, watched) for i in range(seasons)]}
    mapping.attach_releases([s])
    return s


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.patches = [
            patch.object(config, "DB", Path(self.directory.name) / "hub.db"),
            patch.object(config, "LIBRARY", None),
        ]
        for p in self.patches:
            p.start()
        database.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.directory.cleanup()

    def test_defaults_progress_on_autoadd_off(self):
        self.assertTrue(settings.automation_enabled("auto_progress_sync"))
        self.assertFalse(settings.automation_enabled("auto_add_watch"))

    def test_toggles_persist(self):
        settings.set_automation("auto_add_watch", True)
        self.assertTrue(settings.automation_enabled("auto_add_watch"))
        settings.set_automation("auto_add_watch", False)
        self.assertFalse(settings.automation_enabled("auto_add_watch"))

    def test_settings_payload_carries_no_token(self):
        with patch.object(anilist, "load_token", lambda: {"access_token": "SECRET"}), \
             patch.object(config, "LIBRARY", Path("/media/anime")):
            payload = settings.settings_payload()
        self.assertNotIn("SECRET", json.dumps(payload))
        self.assertEqual(payload["library_root"], str(Path("/media/anime")))
        self.assertIn("mpv", payload["tools"])
        self.assertFalse(payload["tour_done"])


class AutoTrackTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.patches = [
            patch.object(config, "DB", Path(self.directory.name) / "hub.db"),
            patch.object(config, "LIBRARY", None),
            patch.object(anilist, "load_token", lambda: dict(TOKEN)),
        ]
        for p in self.patches:
            p.start()
        database.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.directory.cleanup()

    def cache(self, entries):
        return patch.object(anilist, "anilist_cache_read",
                            lambda: {"user": {"name": "E"}, "entries": entries})

    def run_track(self, sh, ep_id="x-0-0"):
        with patch.object(library, "episode_by_id", return_value=(sh, sh["seasons"][0]["episodes"][0])):
            progress.auto_track_after_play(ep_id)

    def outbox_rows(self):
        with database.db() as c:
            return [json.loads(r[0]) for r in c.execute("SELECT payload FROM outbox")]

    def assert_only_deferred(self):
        """No franchise stored: the played episode waits in the folder's
        deferred row (TODO 59) — no patch for any entry."""
        rows = self.outbox_rows()
        self.assertEqual([(r.get("resync"), "patch" in r) for r in rows], [("s", False)])

    def test_no_token_means_no_write(self):
        with patch.object(anilist, "load_token", lambda: None), \
             patch.object(library, "episode_by_id",
                          side_effect=AssertionError("must not even look")):
            progress.auto_track_after_play("x")
        self.assertEqual(sync.outbox_count(), 0)

    def test_cold_cache_skips_silently(self):
        with patch.object(anilist, "anilist_cache_read", lambda: None), \
             patch.object(library, "episode_by_id", return_value=(show("s", 1), {})):
            progress.auto_track_after_play("x")
        self.assertEqual(sync.outbox_count(), 0)

    def test_progress_push_when_playback_advances_past_remote(self):
        """Decision 21: the published number is the highest watched episode;
        playback pushing past the cached remote progress queues the patch."""
        with self.cache([{"id": 99, "progress": 3, "episodes": 12}]):
            self.run_track(show("s", 99, watched={0, 1, 2, 3, 4}))
        rows = self.outbox_rows()
        self.assertEqual(rows, [{"patch": {"progress": 5}, "account_id": 42, "verify": {"add": False}}])

    def test_no_push_when_not_ahead(self):
        with self.cache([{"id": 99, "progress": 5, "episodes": 12}]):
            self.run_track(show("s", 99, watched={0, 1, 2}))
        self.assertEqual(sync.outbox_count(), 0)

    def test_autoadd_off_never_touches_unlisted_shows(self):
        with self.cache([]):
            self.run_track(show("s", 99, watched={0}))
        self.assertEqual(sync.outbox_count(), 0)

    def test_autoadd_on_adds_first_watch_to_watching(self):
        """Decision 5A, consent-gated: a first watch of a matched-but-unlisted
        show adds it to Watching with the mappable progress."""
        settings.set_automation("auto_add_watch", True)
        with self.cache([{"id": 8, "progress": 0, "episodes": 12}]):  # a DIFFERENT listed show
            self.run_track(show("s", 7, watched={0}))
        rows = self.outbox_rows()
        self.assertEqual(rows[0]["patch"], {"status": "CURRENT", "progress": 1})

    def test_autoadd_unmapped_container_adds_nothing(self):
        """Multi-season container whose seasons aren't mapped yet: the played
        episode belongs to no known release, so nothing is added — the old
        status-only add put the folder's first release on Watching even
        while a later season played (Decision 33). Once mapped, the
        season's own release is added (test_release_map)."""
        settings.set_automation("auto_add_watch", True)
        with self.cache([{"id": 8, "progress": 0, "episodes": 12}]):
            self.run_track(show("s", 7, seasons=2, eps=6, watched={0}))
        self.assert_only_deferred()

    def test_container_spanning_files_stay_silent(self):
        """Installed files exceeding the release total: the folder spans more
        releases than the matched one — no number may be published."""
        with self.cache([{"id": 99, "progress": 0, "episodes": 2}]):
            self.run_track(show("s", 99, eps=10, watched={0, 1, 2}))
        self.assertEqual(sync.outbox_count(), 0)

    def test_unknown_total_still_pushes(self):
        """Airing show (`episodes: null`): still one release, so Decision 21's
        highest-watched progress syncs — only the completion popup needs a
        known total (Decision 25)."""
        with self.cache([{"id": 99, "progress": 0, "episodes": None}]):
            self.run_track(show("s", 99, watched={0, 1}))
        self.assertEqual(self.outbox_rows(), [{"patch": {"progress": 2}, "account_id": 42, "verify": {"add": False}}])

    def test_unknown_total_container_stays_silent(self):
        """An unknown total never opens the multi-season guard (Decision 19)."""
        with self.cache([{"id": 99, "progress": 0, "episodes": None}]):
            self.run_track(show("s", 99, seasons=2, eps=6, watched={0}))
        self.assert_only_deferred()

    def test_pending_intent_dedupes(self):
        """One pending intent per media — an offline episode end doesn't
        stack a queue of the same patch."""
        sync.outbox_enqueue(99, patch={"progress": 5})
        with self.cache([{"id": 99, "progress": 3, "episodes": 12}]):
            self.run_track(show("s", 99, watched={0, 1, 2, 3, 4}))
        self.assertEqual(sync.outbox_count(), 1)

    def test_toggles_off_means_nothing_runs(self):
        settings.set_automation("auto_progress_sync", False)
        with self.cache([{"id": 99, "progress": 0, "episodes": 12}]):
            self.run_track(show("s", 99, watched={0, 1}))
        self.assertEqual(sync.outbox_count(), 0)


class SettingsRouteTests(unittest.TestCase):
    """/api/settings over a real server: typed validation (TODO 22's rule)
    and the toggle/tour round-trip."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.patches = [
            patch.object(config, "DB", Path(cls.directory.name) / "hub.db"),
            patch.object(config, "LIBRARY", None),
        ]
        for p in cls.patches:
            p.start()
        database.init_db()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.bound = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        for p in reversed(cls.patches):
            p.stop()
        cls.directory.cleanup()

    def get(self, path):
        req = urllib.request.Request(f"http://127.0.0.1:{self.bound}{path}",
                                     headers={"Host": "127.0.0.1:8787"})
        with urllib.request.urlopen(req, timeout=5) as res:
            return json.loads(res.read())

    def post(self, body, path="/api/settings"):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.bound}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "Host": "127.0.0.1:8787"})
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_get_settings(self):
        body = self.get("/api/settings")
        self.assertTrue(body["auto_progress_sync"])
        self.assertFalse(body["auto_add_watch"])
        self.assertFalse(body["tour_done"])
        self.assertIn("tools", body)

    def test_toggle_round_trip(self):
        code, body = self.post({"auto_add_watch": True})
        self.assertEqual(code, 200)
        self.assertTrue(body["auto_add_watch"])
        code, body = self.post({"auto_add_watch": False, "tour_done": True})
        self.assertFalse(body["auto_add_watch"])
        self.assertTrue(body["tour_done"])
        self.assertTrue(self.get("/api/settings")["tour_done"])

    def test_non_boolean_is_a_structured_400(self):
        code, body = self.post({"auto_add_watch": "yes"})
        self.assertEqual(code, 400)
        self.assertIn("error", body)

    def test_empty_patch_is_a_structured_400(self):
        code, body = self.post({})
        self.assertEqual(code, 400)

    def test_update_channel(self):
        """Decision 76: Stable or Unstable, nothing else."""
        self.assertEqual(self.get("/api/settings")["update"]["channel"], "stable")
        code, body = self.post({"update_channel": "unstable"})
        self.assertEqual((code, body["update"]["channel"]), (200, "unstable"))
        self.assertEqual(self.post({"update_channel": "nightly"})[0], 400)
        self.post({"update_channel": "stable"})

    def test_mpv_options(self):
        design = ["--osc=no", "--no-osd-bar", "--video-sync=display-vdrop", "--hwdec=auto-safe"]
        self.assertEqual(settings.mpv_flags(), ["--fs", *design])  # fullscreen and our controls by default
        code, body = self.post({"mpv_fullscreen": "off", "mpv_marks": False})
        self.assertEqual(code, 200)
        self.assertEqual({k: body["mpv"][k] for k in ("fullscreen", "design", "marks", "look")}, {"fullscreen": "off", "design": "on", "marks": False, "look": "soft"})
        self.assertEqual(settings.mpv_flags(), ["--no-fs", *design])
        self.post({"mpv_fullscreen": "own"})
        self.assertEqual(settings.mpv_flags(), design)  # fullscreen left to mpv.conf
        self.assertEqual(self.post({"mpv_fullscreen": "maybe"})[0], 400)
        self.post({"mpv_design": "off"})
        self.assertEqual(settings.mpv_flags(), ["--osc=yes", "--osd-bar", "--video-sync=display-vdrop", "--hwdec=auto-safe"])  # mpv's plain controls
        self.post({"mpv_design": "own", "mpv_smooth": "off", "mpv_hwdec": "off"})
        self.assertEqual(settings.mpv_flags(), ["--video-sync=audio", "--hwdec=no"])  # the user's own skin, mpv's own timing
        self.post({"mpv_smooth": "own", "mpv_hwdec": "own"})
        self.assertEqual(settings.mpv_flags(), [])
        self.post({"mpv_smooth": "on", "mpv_hwdec": "on"})
        self.post({"mpv_fullscreen": "on", "mpv_design": "on", "mpv_marks": True})

    def test_hardware_decoding_leaves_a_choice_in_mpv_conf(self):
        """Decision 124: on by default, but hwdec set in the user's own
        mpv.conf stays theirs until Settings says otherwise."""
        with database.db() as c:
            c.execute("DELETE FROM settings WHERE key='mpv_hwdec'")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"MPV_HOME": tmp}):
            conf = Path(tmp) / "mpv.conf"
            self.assertEqual(settings.mpv_mode("mpv_hwdec"), "on")  # no file
            for text, mode in (("fullscreen=yes\n# hwdec=no\nhwdec-codecs=all\n", "on"),
                               ("fullscreen=yes\nhwdec=no\n", "own"), ("[hq]\n  hwdec = nvdec\n", "own")):
                conf.write_text(text, encoding="utf-8")
                self.assertEqual(settings.mpv_mode("mpv_hwdec"), mode, text)
            self.assertFalse([f for f in settings.mpv_flags() if "hwdec" in f])
            self.addCleanup(self.post, {"mpv_hwdec": "on"})
            self.post({"mpv_hwdec": "on"})
            self.assertIn("--hwdec=auto-safe", settings.mpv_flags())

    def test_player_choices(self):
        """Decision 53: "My config" sends nothing; choices are a closed list."""
        keys = ("mpv_sub_size", "mpv_sub_color", "mpv_sub_outline", "mpv_sub_styled", "mpv_start_volume")
        self.addCleanup(self.post, {key: "own" for key in keys})
        before = settings.mpv_flags()
        self.post({"mpv_sub_size": "large", "mpv_sub_color": "yellow", "mpv_sub_styled": "override", "mpv_start_volume": "50"})
        self.assertEqual(settings.mpv_flags()[len(before):],
                         ["--sub-font-size=50", "--sub-color=1.0/0.9/0.3", "--sub-ass-override=force", "--volume=50"])
        self.assertTrue(all(" " not in flag for flag in settings.mpv_flags()))  # ani-cli splits on spaces
        self.assertEqual(self.post({"mpv_sub_size": "huge"})[0], 400)
        self.post({"mpv_start_volume": "last"})
        self.assertNotIn("--volume", " ".join(settings.mpv_flags()))  # nothing remembered yet
        settings.remember_volume(62.4)
        self.assertIn("--volume=62", settings.mpv_flags())
        self.addCleanup(settings.set_setting, "mpv_last_volume", "")

    def test_subtitle_look_options_and_flags(self):
        """Expanded subtitle look: font, bold, colours, outline, background/shadow,
        position, and ASS override modes — always space-free for ani-cli."""
        from animehub import fonts
        all_keys = ("mpv_alang", "mpv_slang", "mpv_sub_size", "mpv_sub_bold", "mpv_sub_color", "mpv_sub_outline",
                    "mpv_sub_outline_color", "mpv_sub_blur", "mpv_sub_spacing", "mpv_sub_back", "mpv_sub_pos",
                    "mpv_sub_styled", "mpv_sub_font")
        self.addCleanup(self.post, {**{k: "own" for k in all_keys}, "mpv_sub_sdh": False})
        before = settings.mpv_flags()

        code, body = self.post({
            "mpv_alang": "jpn_eng",
            "mpv_slang": "ger_eng",
            "mpv_sub_sdh": True,
            "mpv_sub_size": "xlarge",
            "mpv_sub_bold": "on",
            "mpv_sub_color": "cyan",
            "mpv_sub_outline": "none",
            "mpv_sub_outline_color": "navy",
            "mpv_sub_blur": "medium",
            "mpv_sub_spacing": "relaxed",
            "mpv_sub_back": "box",
            "mpv_sub_pos": "raised",
            "mpv_sub_styled": "style",
            "mpv_sub_font": "serif",
        })
        self.assertEqual(code, 200)
        self.assertIn("fonts", body)
        self.assertEqual(body["mpv"]["sub_font"], "serif")
        self.assertTrue(body["mpv"]["sub_sdh"])
        added = settings.mpv_flags()[len(before):]
        for expected in (
            "--alang=jpn,ja,jp,eng,en",
            "--slang=ger,deu,de,eng,en",
            "--sub-filter-sdh=yes",
            "--sub-font-size=62",
            "--sub-bold=yes",
            "--sub-color=0.5/0.93/1.0",
            "--sub-outline-size=0",
            "--sub-outline-color=0.05/0.09/0.16/1.0",
            "--sub-blur=0.9",
            "--sub-line-spacing=5",
            "--sub-border-style=background-box",
            "--sub-back-color=0.0/0.0/0.0/0.55",
            "--sub-pos=86",
            "--sub-ass-override=yes",
            "--sub-font=serif",
        ):
            self.assertIn(expected, added)
        self.assertTrue(all(" " not in f for f in settings.mpv_flags()))

        # Exact numeric size + custom #rrggbb colours + slang=off (--sid=no).
        code, body = self.post({"mpv_sub_size": "44", "mpv_sub_color": "#FF99AA", "mpv_sub_outline_color": "#1A1026", "mpv_slang": "off", "mpv_sub_sdh": False})
        self.assertEqual(code, 200)
        self.assertEqual(body["mpv"]["sub_size"], "44")
        self.assertEqual(body["mpv"]["sub_color"], "#ff99aa")
        self.assertEqual(body["mpv"]["sub_outline_color"], "#1a1026")
        flags = settings.mpv_flags()
        self.assertIn("--sub-font-size=44", flags)
        self.assertIn("--sub-color=#ff99aa", flags)
        self.assertIn("--sub-outline-color=#1a1026", flags)
        self.assertIn("--sid=no", flags)
        self.assertNotIn("--sub-filter-sdh=yes", flags)

        # Scale mode maps both presets and exact numeric sizes to --sub-scale.
        code, _ = self.post({"mpv_sub_styled": "scale", "mpv_sub_size": "44", "mpv_sub_back": "shadow"})
        self.assertEqual(code, 200)
        flags = settings.mpv_flags()
        self.assertIn("--sub-ass-override=scale", flags)
        self.assertIn("--sub-scale=1.16", flags)
        self.assertNotIn("--sub-font-size=44", flags)
        self.assertIn("--sub-shadow-offset=1.5", flags)

        # Invalid values are rejected atomically before saving anything in the batch.
        for bad in ({"mpv_sub_font": "../evil.ttf"}, {"mpv_sub_font": "u:missing.ttf"},
                    {"mpv_sub_size": "12"}, {"mpv_sub_size": "120"}, {"mpv_sub_color": "#123"},
                    {"mpv_sub_outline_color": "red"}, {"mpv_sub_sdh": "yes"},
                    {"mpv_alang": "klingon"}, {"mpv_slang": "elvish"}, {"mpv_sub_blur": "max"},
                    {"mpv_sub_spacing": "huge"}, {"mpv_sub_back": "glow"}, {"mpv_sub_pos": "middle"}, {"mpv_sub_bold": "maybe"}):
            self.assertEqual(self.post(bad)[0], 400, bad)
        self.assertEqual(self.post({"mpv_sub_size": "32", "mpv_sub_color": "nope"})[0], 400)
        self.assertEqual(settings.sub_size(), "44")  # rejected batch left prior size untouched

        # Bundled "app" font (Hanken Grotesk) uses --include=<space-free conf>.
        code, _ = self.post({"mpv_sub_font": "app"})
        self.assertEqual(code, 200)
        flags = settings.mpv_flags()
        self.assertTrue(all(" " not in f for f in flags))
        inc = [f for f in flags if f.startswith("--include=")]
        self.assertEqual(len(inc), 1)
        conf_text = Path(inc[0].split("=", 1)[1]).read_text(encoding="utf-8")
        self.assertIn("sub-font=Hanken Grotesk", conf_text)
        self.assertIn("sub-fonts-dir=", conf_text)

        # User-added TTF font works via u:<id> and falls back to "own" if removed.
        ttf = fonts.font_dir() / "Demo_Sub.ttf"
        ttf.parent.mkdir(parents=True, exist_ok=True)
        ttf.write_bytes(b"\x00\x01\x00\x00" + b"\x00" * 16)
        self.addCleanup(ttf.unlink, missing_ok=True)
        code, body = self.post({"mpv_sub_font": "u:Demo_Sub.ttf"})
        self.assertEqual(code, 200)
        self.assertEqual(body["mpv"]["sub_font"], "u:Demo_Sub.ttf")
        flags = settings.mpv_flags()
        inc = [f for f in flags if f.startswith("--include=")]
        self.assertEqual(len(inc), 1)
        self.assertIn("sub-font=Demo Sub", Path(inc[0].split("=", 1)[1]).read_text(encoding="utf-8"))
        ttf.unlink()
        self.assertEqual(settings.sub_font(), "own")

    def test_subtitle_profiles_presets_and_default(self):
        """Built-in presets, saved user profiles, and reset to the built-in default."""
        self.addCleanup(settings.set_setting, "mpv_sub_profiles", "[]")
        self.addCleanup(settings.set_setting, "mpv_sub_default_profile", "own")
        self.addCleanup(settings.apply_sub_profile, "own")

        # Built-in Anime Hub preset applies all 11 look keys and matches as active.
        code, body = self.post({"op": "apply", "id": "animehub"}, "/api/subtitles/profile")
        self.assertEqual(code, 200)
        self.assertEqual(body["mpv"]["sub_profile"], "animehub")
        self.assertEqual(body["mpv"]["sub_font"], "app")
        self.assertEqual(body["mpv"]["sub_styled"], "style")
        self.assertEqual(body["mpv"]["sub_outline"], "none")
        self.assertEqual(body["mpv"]["sub_blur"], "none")
        self.assertEqual(body["mpv"]["sub_spacing"], "tight")
        self.assertEqual(body["mpv"]["sub_back"], "shadow")
        self.assertEqual(body["mpv"]["sub_pos"], "bottom")

        # Tweaking a single key switches active profile to "custom".
        code, body = self.post({"mpv_sub_color": "#ff99aa", "mpv_sub_size": "46"})
        self.assertEqual(code, 200)
        self.assertEqual(body["mpv"]["sub_profile"], "custom")

        # Save the custom look; an old client's "default" flag is accepted but sets nothing.
        code, body = self.post({"op": "save", "name": "Late night", "default": True}, "/api/subtitles/profile")
        self.assertEqual(code, 200)
        saved = body["mpv"]["sub_profiles"]
        self.assertEqual(len(saved), 1)
        pid = saved[0]["id"]
        self.assertEqual(saved[0]["name"], "Late night")
        self.assertEqual(body["mpv"]["sub_profile"], pid)
        self.assertEqual(body["mpv"]["sub_default_profile"], "own")
        code, body = self.post({"op": "default", "id": pid}, "/api/subtitles/profile")
        self.assertEqual((code, body["mpv"]["sub_default_profile"]), (200, "own"))

        # Another preset, then the saved one comes back; reset goes to My config.
        code, body = self.post({"op": "apply", "id": "boxed"}, "/api/subtitles/profile")
        self.assertEqual((code, body["mpv"]["sub_profile"]), (200, "boxed"))
        code, body = self.post({"op": "apply", "id": pid}, "/api/subtitles/profile")
        self.assertEqual((body["mpv"]["sub_profile"], body["mpv"]["sub_color"], body["mpv"]["sub_size"]), (pid, "#ff99aa", "46"))
        code, body = self.post({"op": "reset"}, "/api/subtitles/profile")
        self.assertEqual((code, body["mpv"]["sub_profile"]), (200, "own"))

        # Deleting a saved profile.
        code, body = self.post({"op": "delete", "id": pid}, "/api/subtitles/profile")
        self.assertEqual(code, 200)
        self.assertEqual(body["mpv"]["sub_profiles"], [])
        self.assertEqual(body["mpv"]["sub_default_profile"], "own")

        # Built-in names and unknown ops/ids are rejected cleanly.
        for bad in ({"op": "save", "name": "Anime Hub"}, {"op": "save", "name": "   "},
                    {"op": "apply", "id": "nope"}, {"op": "delete", "id": "animehub"}, {"op": "weird"}):
            self.assertEqual(self.post(bad, "/api/subtitles/profile")[0], 400, bad)

    def test_player_profiles_presets_keys_and_default(self):
        """Settings -> Player profiles (TODO 296): presets and saved profiles both set the Keys."""
        self.addCleanup(settings.set_setting, "mpv_player_profiles", "[]")
        self.addCleanup(settings.set_setting, "mpv_player_default_profile", "animehub")
        self.addCleanup(settings.set_setting, "mpv_keys", "{}")
        self.addCleanup(settings.set_setting, "mpv_keys2", "{}")
        self.addCleanup(settings.apply_sub_profile, "own")
        url = "/api/player/profile"

        # A fresh setup is the Anime Hub preset, which is also the default.
        self.addCleanup(settings.PLAYER_PROFILES.apply, "animehub")
        body = self.get("/api/settings")
        self.assertEqual((body["mpv"]["player_profile"], body["mpv"]["player_default_profile"]), ("animehub", "animehub"))
        self.assertEqual(body["mpv"]["player_profiles"], [])

        # A moved key is "custom"; a preset puts every key back to mpv's own.
        code, body = self.post({"mpv_keys": {"pause": "p"}})
        self.assertEqual((code, body["mpv"]["player_profile"]), (200, "custom"))
        code, body = self.post({"op": "apply", "id": "animehub"}, url)
        self.assertEqual(code, 200)
        m = body["mpv"]
        self.assertEqual((m["player_profile"], m["fullscreen"], m["start_volume"], m["design"], m["look"], m["smooth"],
                          m["loaded"], m["skip_seconds"], m["priority"], m["click"], m["double"], m["right"],
                          m["right_double"], m["wheel"]),
                         ("animehub", "on", "last", "on", "soft", "on", "on", "10", "settings", "pause", "fullscreen",
                          "menu", "off", "volume"))
        self.assertEqual(m["keys"], settings.PLAYER_KEYS)
        self.post({"mpv_keys": {"pause": "p"}})
        code, body = self.post({"op": "apply", "id": "own"}, url)
        m = body["mpv"]
        self.assertEqual({m[k] for k in ("fullscreen", "design", "smooth", "start_volume", "click", "double", "right",
                                         "right_double", "wheel")}, {"own"})
        self.assertEqual((m["player_profile"], m["priority"], m["keys"]["pause"]), ("own", "config", "SPACE"))
        code, body = self.post({"op": "apply", "id": "animehub"}, url)
        self.assertEqual(body["mpv"]["player_profile"], "animehub")

        # Tweaking a choice and a key is "custom"; saving keeps the keys with it.
        code, body = self.post({"mpv_skip_seconds": "30", "mpv_keys": {"pause": "p"}})
        self.assertEqual(body["mpv"]["player_profile"], "custom")
        code, body = self.post({"op": "save", "name": "Desk"}, url)
        self.assertEqual(code, 200)
        saved = body["mpv"]["player_profiles"]
        self.assertEqual([p["name"] for p in saved], ["Desk"])
        pid = saved[0]["id"]
        self.assertEqual(saved[0]["values"]["keys"], {"pause": "p"})
        self.assertEqual((body["mpv"]["player_profile"], body["mpv"]["player_default_profile"]), (pid, "animehub"))

        # Plain mpv clears the keys; picking Desk brings its keys back.
        code, body = self.post({"op": "apply", "id": "mpv"}, url)
        self.assertEqual((body["mpv"]["player_profile"], body["mpv"]["design"], body["mpv"]["keys"]["pause"]), ("mpv", "off", "SPACE"))
        code, body = self.post({"op": "apply", "id": pid}, url)
        m = body["mpv"]
        self.assertEqual((m["player_profile"], m["skip_seconds"], m["design"], m["keys"]["pause"]), (pid, "30", "on", "p"))
        self.assertEqual(settings.mpv_choice("mpv_skip_seconds"), "30")

        # Subtitle profiles are their own: applying one leaves the player alone.
        self.post({"op": "apply", "id": "boxed"}, "/api/subtitles/profile")
        self.assertEqual(settings.PLAYER_PROFILES.active(), pid)

        # Reset always goes to Anime Hub; deleting a saved one; bad requests are refused.
        code, body = self.post({"op": "reset"}, url)
        self.assertEqual(body["mpv"]["player_profile"], "animehub")
        self.post({"op": "apply", "id": pid}, url)
        code, body = self.post({"op": "delete", "id": pid}, url)
        self.assertEqual((body["mpv"]["player_profiles"], body["mpv"]["player_default_profile"]), ([], "animehub"))
        for bad in ({"op": "save", "name": "Plain mpv"}, {"op": "save", "name": ""}, {"op": "apply", "id": "boxed"},
                    {"op": "apply", "id": "window"}, {"op": "apply", "id": "hub"},
                    {"op": "delete", "id": "animehub"}, {"op": "save", "name": "x", "default": "yes"}, {"op": "nope"}):
            self.assertEqual(self.post(bad, url)[0], 400, bad)

    def test_player_presets_after_popular_players(self):
        """YouTube, Netflix, Prime Video and VLC presets (TODO 296): valid keys, distinct, and they apply."""
        self.addCleanup(settings.set_setting, "mpv_keys", "{}")
        self.addCleanup(settings.set_setting, "mpv_keys2", "{}")
        self.addCleanup(settings.PLAYER_PROFILES.apply, "animehub")
        cleaned = [settings._clean_player_values(p["values"]) for p in settings.PLAYER_PRESETS.values()]
        for p, vals in zip(settings.PLAYER_PRESETS.values(), cleaned):
            self.assertEqual(vals, p["values"], p["id"])  # nothing a preset sets is thrown away
            self.assertEqual(cleaned.count(vals), 1, p["id"])
        url = "/api/player/profile"
        code, body = self.post({"op": "apply", "id": "youtube"}, url)
        m = body["mpv"]
        self.assertEqual((code, m["player_profile"], m["fullscreen"], m["look"]), (200, "youtube", "on", "deck"))
        k, k2 = m["keys"], m["keys2"]
        self.assertEqual((k["pause"], k2["pause"], k["back_5"], k["back"], k["forward"], k["back_10"], k["start"], k2["start"]),
                         ("SPACE", "k", "LEFT", "j", "l", "", "HOME", "0"))  # j/l are Skip (10 s), ← → fixed 5 s
        self.assertEqual((k["vol_up"], k["forward_60"], k["subs_toggle"], k["subs"], k["speed_up"]), ("UP", "", "c", "", ">"))
        self.assertEqual([k[f"pct_{n}0"] for n in range(1, 10)], [str(n) for n in range(1, 10)])
        self.assertEqual((k["next_ep"], k["prev_ep"]), ("N", "P"))
        code, body = self.post({"op": "apply", "id": "netflix"}, url)
        k = body["mpv"]["keys"]
        self.assertEqual((body["mpv"]["player_profile"], k["back"], k["forward"], body["mpv"]["skip_seconds"]), ("netflix", "LEFT", "RIGHT", "10"))
        self.assertEqual((k["skip"], k["screenshot"]), ("s", ""))  # Netflix's S skips the intro
        code, body = self.post({"op": "apply", "id": "prime"}, url)
        self.assertEqual((body["mpv"]["player_profile"], body["mpv"]["keys"]["audio"], body["mpv"]["keys"]["subs"]), ("prime", "a", "c"))
        code, body = self.post({"op": "apply", "id": "vlc"}, url)
        m = body["mpv"]
        self.assertEqual((m["player_profile"], m["click"], m["click_windowed"], m["keys"]["quit"], m["keys"]["back_60"], m["keys"]["back"], m["keys2"]["back_5"], m["keys2"]["pause"]),
                         ("vlc", "off", "off", "Ctrl+q", "Ctrl+LEFT", "Alt+LEFT", "LEFT", ""))
        prefs = settings.key_prefs()
        self.assertEqual(prefs["bind2"]["back_5"], "LEFT")
        self.assertIn("0", prefs["free"])  # VLC moved volume to Ctrl+↑↓, so 0 stops
        self.assertNotIn("LEFT", prefs["free"])  # still Back 5 s, as the second key

    def test_second_keys(self):
        """Each action has a second key (TODO 296): mpv's own (p, *, /) to start, movable, clashes refused."""
        self.addCleanup(self.post, {"mpv_keys": {}, "mpv_keys2": {}})
        body = self.get("/api/settings")["mpv"]
        self.assertEqual((body["keys2"]["pause"], body["keys2"]["vol_up"], body["key2_defaults"]["back_10"]), ("p", "*", ""))
        code, body = self.post({"mpv_keys2": {"pause": "k", "forward_10": "l"}})
        self.assertEqual((code, body["mpv"]["keys2"]["pause"], body["mpv"]["keys2"]["forward_10"]), (200, "k", "l"))
        self.assertEqual(settings.key_prefs()["bind2"], {"pause": "k", "forward_10": "l"})
        self.assertIn("p", settings.key_prefs()["free"])
        for bad in ({"pause": "m"}, {"pause": "SPACE"}, {"nope": "x"}, {"pause": 5}):
            self.assertEqual(self.post({"mpv_keys2": bad})[0], 400, bad)
        # Sending only first keys keeps the saved second ones.
        code, body = self.post({"mpv_keys": {"mute": "Ctrl+m"}})
        self.assertEqual((code, body["mpv"]["keys2"]["pause"]), (200, "k"))

    def test_player_profile_values_are_cleaned(self):
        """A stored profile with broken values applies safe ones, never two actions on one key."""
        self.addCleanup(settings.set_setting, "mpv_player_profiles", "[]")
        self.addCleanup(settings.set_setting, "mpv_keys", "{}")
        self.addCleanup(settings.PLAYER_PROFILES.apply, "animehub")
        settings.set_setting("mpv_player_profiles", json.dumps([
            {"id": "p_bad", "name": "Broken", "values": {"fullscreen": "maybe", "look": "nope", "click": "menu",
                                                          "keys": {"pause": "f", "quit": "x"}}},
            {"id": "evil", "name": "No prefix", "values": {}}]))
        saved = settings.PLAYER_PROFILES.saved()
        self.assertEqual([p["id"] for p in saved], ["p_bad"])
        vals = saved[0]["values"]
        self.assertEqual((vals["fullscreen"], vals["look"], vals["click"], vals["keys"]), ("on", "soft", "menu", {}))
        settings.PLAYER_PROFILES.apply("p_bad")
        self.assertEqual(settings.key_overrides(), {})
        self.assertEqual(settings.PLAYER_PROFILES.active(), "p_bad")

    def test_player_look_reads_skip_and_mouse(self):
        self.addCleanup(self.post, {"mpv_skip_seconds": "10", "mpv_click": "pause", "mpv_click_windowed": "pause", "mpv_double": "fullscreen", "mpv_wheel": "volume", "mpv_right": "menu", "mpv_right_double": "off", "mpv_priority": "settings", "mpv_thumb": "all"})
        # Defaults are the Anime Hub player profile (TODO 296).
        self.assertEqual(settings.player_prefs(), {"skip": 10, "click": "pause", "click_windowed": "pause", "double": "fullscreen", "wheel": "volume", "right": "menu", "right_double": "off", "priority": "settings", "loaded": "on", "thumb": "all", "keys": settings.player_prefs()["keys"]})
        self.post({"mpv_skip_seconds": "30", "mpv_click": "pause", "mpv_click_windowed": "off", "mpv_wheel": "seek", "mpv_right": "fullscreen", "mpv_right_double": "pause", "mpv_priority": "settings", "mpv_thumb": "local"})
        self.assertEqual(settings.player_prefs(), {"skip": 30, "click": "pause", "click_windowed": "off", "double": "fullscreen", "wheel": "seek", "right": "fullscreen", "right_double": "pause", "priority": "settings", "loaded": "on", "thumb": "local", "keys": settings.player_prefs()["keys"]})
        self.assertEqual(self.post({"mpv_right": "nope"})[0], 400)
        self.assertEqual(self.post({"mpv_click_windowed": "nope"})[0], 400)
        self.assertEqual(self.post({"mpv_click": "menu", "mpv_click_windowed": "pause", "mpv_double": "pause"})[0], 200)  # one list for all five
        self.addCleanup(self.post, {"mpv_double": "fullscreen"})

    def test_player_keys_move_and_free_the_old_key(self):
        """Settings → mpv → Keys: only moved keys are kept and bound; a
        default key nothing uses any more is bound to nothing."""
        self.addCleanup(self.post, {"mpv_keys": {}})
        self.addCleanup(self.post, {"mpv_keys2": {}})
        self.assertEqual(settings.player_prefs()["keys"], {"bind": {}, "free": [], "all": settings.PLAYER_KEYS,
                                                           "bind2": {}, "all2": settings.PLAYER_KEYS2})
        self.assertEqual(self.post({"mpv_keys": {"pause": "p", "menu": "Ctrl+m", "fullscreen": "f"}})[0], 200)
        keys = settings.player_prefs()["keys"]
        self.assertEqual(keys["bind"], {"pause": "p", "menu": "Ctrl+m"})  # f is fullscreen's own: not stored
        self.assertEqual(settings.player_keys2()["pause"], "")  # p was pause's second key: the first one took it
        self.assertEqual(keys["free"], ["SPACE"])
        self.assertEqual(keys["all"]["pause"], "p")
        status, body = self.post({"mpv_keys": {"fullscreen": "", "pause": "f"}})
        self.assertEqual(status, 200)
        self.assertEqual(body["mpv"]["keys"]["fullscreen"], "")
        self.assertEqual(settings.player_prefs()["keys"]["free"], ["SPACE", "p"])  # f is pause's now; p went with the move
        for bad in ({"pause": "m"}, {"nope": "x"}, {"pause": "two words"}, {"pause": "#"}, ["p"], {"pause": 5}):
            self.assertEqual(self.post({"mpv_keys": bad})[0], 400, bad)
        self.assertEqual(settings.player_keys()["pause"], "f")  # a refused set changes nothing
        for good in ("MBTN_BACK", "Ctrl+MBTN_MID", "Shift+LEFT", "Ctrl++", "F5", "Alt+ä", "SHARP", ""):
            self.assertTrue(settings.valid_key(good), good)

    def test_controls_follow_the_setting(self):
        """Decision 52: the script and its fonts load only with the design
        on, and a flag that can't be written without spaces stays out."""
        from animehub import player
        args = player.design_args()
        self.assertEqual([a.split("=")[0] for a in args],
                         ["--script", "--script", "--script", "--osd-fonts-dir",
                          "--script-opts-append", "--script-opts-append"])
        self.assertEqual(player.design_args(lambda path: None), [])
        self.assertIn("player-soft.lua", args[0])
        self.assertIn("player-thumb.lua", args[2])
        self.assertIn("--script-opts-append=animehub_thumb-mode=all", args)
        self.assertIn("--script-opts-append=thumbfast-spawn_first=no", args)
        self.assertEqual(self.post({"mpv_thumb": "local"})[0], 200)
        self.assertIn("--script-opts-append=animehub_thumb-mode=local", player.design_args())
        self.assertEqual(self.post({"mpv_thumb": "off"})[0], 200)
        off_args = player.design_args()
        self.assertEqual([a.split("=")[0] for a in off_args], ["--script", "--script", "--osd-fonts-dir"])
        self.assertEqual(self.post({"mpv_thumb": "nope"})[0], 400)
        self.post({"mpv_thumb": "all"})
        # Preload in RAM: My config sends no cache flags; presets pass exact forward + back byte caps.
        self.assertEqual(self.get("/api/settings")["mpv"]["cache"], "own")
        self.assertFalse(any(f.startswith("--demuxer-max-bytes=") for f in settings.mpv_flags()))
        self.assertEqual(self.post({"mpv_cache": "high"})[0], 200)
        flags = settings.mpv_flags()
        self.assertIn("--cache=yes", flags)
        self.assertIn("--demuxer-readahead-secs=3600", flags)
        self.assertIn("--demuxer-max-bytes=512MiB", flags)
        self.assertIn("--demuxer-max-back-bytes=512MiB", flags)
        self.assertEqual(self.post({"mpv_cache": "unlimited"})[0], 200)
        uflags = settings.mpv_flags()
        self.assertIn("--demuxer-readahead-secs=86400", uflags)
        self.assertIn("--demuxer-max-bytes=100GiB", uflags)
        self.assertIn("--demuxer-max-back-bytes=100GiB", uflags)
        self.assertEqual(self.post({"mpv_cache": "nope"})[0], 400)
        self.post({"mpv_cache": "own"})
        self.assertEqual(self.post({"mpv_look": "deck"})[0], 200)
        self.assertIn("player-deck.lua", player.design_args()[0])
        self.post({"mpv_look": "soft"})
        self.assertEqual(self.post({"mpv_look": "nope"})[0], 400)
        self.post({"mpv_design": "own"})
        self.addCleanup(self.post, {"mpv_design": "on"})
        self.assertEqual(player.design_args(), [])

    def test_the_waiting_ring_follows_the_setting(self):
        """Decision 162: beside the hub's controls and mpv's plain ones, files
        and streams; a skin of the user's own keeps its own way."""
        from animehub import player, streaming
        self.addCleanup(self.post, {"mpv_design": "on"})
        for design, there in (("on", True), ("off", True), ("own", False)):
            self.assertEqual(self.post({"mpv_design": design})[0], 200)
            self.assertEqual([Path(a).name for a in player.wait_args() if a.startswith("--script=")], ["player-wait.lua"] * there, design)
            self.assertEqual(any("player-wait.lua" in f for f in streaming.player_flags("stream:1:1", "/tmp/s")), there, design)
        self.assertEqual(player.wait_args(lambda path: None), [])
        self.post({"mpv_design": "on"})
        self.addCleanup(self.post, {"mpv_look": "soft"})
        for look in player.PLAYER_LOOKS:  # each look draws its own
            self.post({"mpv_look": look})
            self.assertIn(f"--script-opts-append=animehub_wait-look={look}", player.wait_args())
            self.assertIn(f"function looks.{look}(", player.PLAYER_WAIT_LUA.read_text("utf-8"))

    def test_first_play_tip_is_remembered(self):
        self.assertEqual(self.post({"play_tip_done": True})[1]["play_tip_done"], True)
        self.assertEqual(self.post({"play_tip_done": False})[1]["play_tip_done"], False)

    def test_the_aniskip_offer_is_answered_once(self):
        """TODO 348: the Android app offers AniSkip at the first play."""
        self.post({"aniskip_asked": False})
        self.addCleanup(self.post, {"aniskip": False})
        r = self.post({"aniskip": False, "aniskip_asked": True})[1]
        self.assertEqual((r["aniskip"], r["aniskip_asked"]), (False, True))
        self.post({"aniskip_asked": False})
        self.assertIs(self.post({"aniskip": True})[1]["aniskip_asked"], True)  # switched by hand is an answer too
        self.assertEqual(self.post({"aniskip_asked": "yes"})[0], 400)

    def test_online_episodes_get_the_mpv_flags(self):
        from animehub import streaming
        self.assertIs(streaming.settings, settings)
        self.assertIn("*settings.mpv_flags()]", Path(streaming.__file__).read_text(encoding="utf-8"))

    def test_skip_settings(self):
        """Decision 39: skip modes are a closed vocabulary; AniSkip is a
        boolean and starts off."""
        self.assertFalse(self.get("/api/settings")["aniskip"])
        code, body = self.post({"skip_op": "auto", "skip_ed": "off", "aniskip": True})
        self.assertEqual(code, 200)
        self.assertEqual(body["skip"], {"op": "auto", "ed": "off"})
        self.assertTrue(body["aniskip"])
        for bad in ({"skip_op": "always"}, {"skip_ed": None}, {"aniskip": "yes"}):
            self.assertEqual(self.post(bad)[0], 400, bad)
        self.assertTrue(self.get("/api/settings")["aniskip_vpn_warn"])
        code, body = self.post({"aniskip_vpn_warn": False})
        self.assertFalse(body["aniskip_vpn_warn"])
        self.post({"skip_op": "prompt", "skip_ed": "prompt", "aniskip": False, "aniskip_vpn_warn": True})

    def test_prepare_route_and_setting(self):
        """Home's banner asks over POST; the switch is a plain boolean."""
        with patch("animehub.streaming.prepare_page") as prep:
            self.assertEqual(self.post({"id": "stream:1:2"}, "/api/prepare"), (200, {"ok": True}))
        prep.assert_called_once_with("stream:1:2", point=False)
        with patch("animehub.streaming.prepare_page") as prep:
            self.post({"id": "stream:1:2", "point": True}, "/api/prepare")
        prep.assert_called_once_with("stream:1:2", point=True)
        self.assertEqual(self.post({"id": 5}, "/api/prepare")[0], 400)
        self.assertEqual(self.post({"prepare_online": "yes"})[0], 400)
        code, body = self.post({"prepare_online": True})
        self.assertTrue(body["prepare_online"])

    def test_upscale_setting(self):
        """Banner upscaling: off by default, in the payload, a boolean only."""
        body = self.get("/api/settings")
        self.assertFalse(body["upscale_banners"])
        self.assertEqual(body["upscale"]["state"], "off")
        self.assertEqual(self.post({"upscale_banners": "yes"})[0], 400)
        with patch.object(settings, "set_upscale") as switch:
            self.assertEqual(self.post({"upscale_banners": True})[0], 200)
        switch.assert_called_once_with(True)
        self.assertEqual(body["upscale"]["style"], "natural")
        self.assertEqual(self.post({"upscale_style": "anime"})[0], 400)
        from animehub import upscale
        with patch.object(upscale, "style_changed") as redo:
            code, body = self.post({"upscale_style": "digital"})
        self.assertEqual((code, body["upscale"]["style"]), (200, "digital"))
        redo.assert_called_once()
        self.post({"upscale_style": "natural"})

    def test_hide_spoilers_setting(self):
        """Off by default, a boolean only, and in the library payload: the
        first paint comes before Settings loads (Decision 57)."""
        self.assertFalse(self.get("/api/settings")["hide_spoilers"])
        self.assertFalse(library.full_library()["hide_spoilers"])
        self.assertEqual(self.post({"hide_spoilers": "yes"})[0], 400)
        code, body = self.post({"hide_spoilers": True})
        self.assertEqual(code, 200)
        self.assertTrue(body["hide_spoilers"])
        self.assertTrue(library.full_library()["hide_spoilers"])

    def test_update_switches_turn_off_again(self):
        """The page's switch sends the opposite of the key it reads, so a key
        missing from the payload could only ever turn on (TODO 157)."""
        for key in ("update_check", "update_vpn_only"):
            code, body = self.post({key: True})
            self.assertIs(body[key], True)
            code, body = self.post({key: False})
            self.assertIs(body[key], False)

    def test_measure_lengths_setting(self):
        """Episode lengths: on by default, in the payload, a boolean only;
        switching it on starts the worker."""
        from animehub import lengths
        body = self.get("/api/settings")
        self.assertTrue(body["measure_lengths"])
        self.assertTrue(body["lengths"]["on"])
        self.assertEqual(self.post({"measure_lengths": "yes"})[0], 400)
        code, body = self.post({"measure_lengths": False})
        self.assertEqual((code, body["measure_lengths"], body["lengths"]["state"]), (200, False, "off"))
        with patch.object(lengths, "turned_on") as on:
            self.assertTrue(self.post({"measure_lengths": True})[1]["measure_lengths"])
        on.assert_called_once()

    def test_play_carries_the_aniskip_yes(self):
        """Decision 39: `aniskip` on /api/play is the user's answer for that
        episode; anything but a boolean is a 400."""
        from animehub import player

        def post_play(body):
            req = urllib.request.Request(f"http://127.0.0.1:{self.bound}/api/play", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "Host": "127.0.0.1:8787"})
            try:
                with urllib.request.urlopen(req, timeout=5) as res:
                    return res.status
            except urllib.error.HTTPError as e:
                return e.code

        self.addCleanup(player._aniskip_answers.clear)
        with patch.object(player, "start_play", return_value={"ok": True}):
            self.assertEqual(post_play({"id": "ep1"}), 200)
            self.assertNotIn("ep1", player._aniskip_answers)
            self.assertEqual(post_play({"id": "ep1", "aniskip": "yes"}), 400)
            self.assertNotIn("ep1", player._aniskip_answers)
            self.assertEqual(post_play({"id": "ep1", "aniskip": True}), 200)
            self.assertTrue(player._aniskip_answers["ep1"][0])
            self.assertEqual(post_play({"id": "ep1", "aniskip": False}), 200)
            self.assertFalse(player._aniskip_answers["ep1"][0])

    def test_unknown_keys_are_ignored(self):
        code, body = self.post({"tour_done": True, "evil": True})
        self.assertEqual(code, 200)
        self.assertTrue(body["tour_done"])


if __name__ == "__main__":
    unittest.main()


class SubFontConf(unittest.TestCase):
    def test_players_starting_at_once_share_no_temp_file(self):
        conf = config.DATA / "mpv-sub.conf"
        conf.unlink(missing_ok=True)
        errors, values = [], ["lexend", "atkinson"]
        local = threading.local()

        def run(i):
            try:
                local.font = values[i % 2]
                for _ in range(20):
                    settings._sub_font_flags()
            except Exception as e:  # pragma: no cover - the failure shows here
                errors.append(e)
        with patch.object(settings, "sub_font", side_effect=lambda: getattr(local, "font", "own")):
            threads = [threading.Thread(target=run, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(errors, [])
        self.assertIn("sub-font=", conf.read_text(encoding="utf-8"))
        self.assertEqual([p.name for p in conf.parent.iterdir() if p.name.endswith(".part")], [])


class MpvVersion(unittest.TestCase):
    """The tour's last page says "mpv 0.41.0 found" (additive `mpv_version`)."""
    def test_reads_the_first_line(self):
        from unittest import mock
        from animehub import settings as st
        st._mpv_versions.clear()
        out = mock.Mock(stdout="mpv v0.41.0 Copyright © 2000-2025 mpv/MPlayer/mplayer2 projects\n built on …")
        with mock.patch.object(st.system.shutil, "which", return_value="/usr/bin/mpv"), mock.patch.object(st.subprocess, "run", return_value=out):
            self.assertEqual(st.mpv_version(), "0.41.0")
        st._mpv_versions.clear()
        with mock.patch.object(st.system.shutil, "which", return_value=None):
            self.assertIsNone(st.mpv_version())


class DefaultValues(unittest.TestCase):
    """Decision 148: Settings brightens what you changed, so the hub's list of defaults must be what a fresh install really has."""
    setUp, tearDown = AutomationTests.setUp, AutomationTests.tearDown

    def test_they_are_what_a_fresh_install_answers(self):
        with patch.object(settings.system, "mpv_conf_sets", return_value=False):
            d, p = settings.default_values(), settings._settings_payload()
        self.assertEqual(p["defaults"], d)
        for k, on in settings.AUTOMATION_DEFAULTS.items():
            self.assertEqual(d[k], "on" if on else "off", k)
        mpv = {"mpv_" + k: v for k, v in p["mpv"].items() if isinstance(v, str) and "mpv_" + k in {**settings.MPV_OPTIONS, **settings.MPV_CHOICES, "mpv_look": 1, "mpv_sub_font": 1}}
        self.assertGreater(len(mpv), 30)
        self.assertEqual({k: d[k] for k in mpv}, mpv)
        self.assertEqual([d["skip_op"], d["skip_ed"]], [p["skip"]["op"], p["skip"]["ed"]])
        self.assertEqual([d["stream_quality"], d["stream_mode"], d["stream_mode_switch"]], [p["stream"][k] for k in ("quality", "mode", "mode_switch")])
        self.assertEqual([d["notify_airing_lists"], d["notify_airing_delay"]], [settings.notify_airing_lists(), settings.notify_airing_delay()])
        self.assertEqual([d["recap_after"], d["update_channel"], d["upscale_style"]], [p["recap_after"], p["update"]["channel"], p["upscale"]["style"]])

    def test_a_mpv_conf_that_sets_hwdec_is_the_default_there(self):
        with patch.object(settings.system, "mpv_conf_sets", return_value=True):
            self.assertEqual(settings.default_values()["mpv_hwdec"], "own")
