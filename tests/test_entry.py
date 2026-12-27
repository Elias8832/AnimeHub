"""AniList entry editing (TODO 9, Decision 10): the detail-page fields write
through the chokepoint when AniList is connected and into the local curation
overlay otherwise (Decision 6/18.5). The completion popup fires from
playback only — manual marks never trigger it (Decision 25) — and each event
is dismissable exactly once, keyed (media_id, completion count)."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tests import support
from animehub import anilist, database, library, mapping, progress, server, sync
from animehub.config import config


def show_fixture(sid="hxh", aid=11061, n_eps=148, total=148, title="Hunter x Hunter (2011)"):
    """A one-season folder as merge_db delivers it: attach_releases maps it
    wholly onto its match (no stored franchise needed)."""
    eps = [{"id": f"{sid}-ep{i}", "number": i} for i in range(1, n_eps + 1)]
    s = {"id": sid, "title": title, "collection": None, "kind": "show",
         "meta": {"anilist_id": aid} if aid else None,
         "seasons": [{"key": 1, "season": 1, "label": "Season 1", "episodes": eps}]}
    mapping.attach_releases([s])
    return s


def cache_fixture(total=148):
    return {"user": {"name": "X"}, "score_format": "POINT_10",
            "entries": [{"id": 11061, "episodes": total}], "_ts": 9999999999}


class CompletionEventTests(unittest.TestCase):
    """Decision 25's trigger rules, evaluated per playback completion."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.patches = [
            patch.object(config, "DB", Path(self.directory.name) / "hub.db"),
            patch.object(config, "LIBRARY", Path(self.directory.name) / "lib"),
            patch.object(anilist, "anilist_cache_read", cache_fixture),
        ]
        for p in self.patches:
            p.start()
        database.init_db()
        with progress._completion_lock:
            progress._completion_pending.clear()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.directory.cleanup()

    def fired(self):
        with progress._completion_lock:
            return list(progress._completion_pending)

    def test_finishing_the_last_episode_fires_once(self):
        with patch.object(library, "episode_by_id",
                          return_value=(show_fixture(),
                                        {"id": "hxh-ep148", "number": 148})):
            progress.completion_for_episode("hxh-ep148")
        fired = self.fired()
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["media_id"], 11061)
        self.assertEqual(fired[0]["count"], 1)
        self.assertEqual(fired[0]["title"], "Hunter x Hunter (2011)")

    def test_rewatch_finish_is_a_new_event(self):
        """Decision 25: rewatches trigger the popup again — each completion
        bumps the count, which is the event identity."""
        with patch.object(library, "episode_by_id",
                          return_value=(show_fixture(),
                                        {"id": "hxh-ep148", "number": 148})):
            progress.completion_for_episode("hxh-ep148")
            progress.completion_for_episode("hxh-ep148")
        fired = self.fired()
        self.assertEqual([e["count"] for e in fired], [1, 2])

    def test_non_final_episode_never_fires(self):
        with patch.object(library, "episode_by_id",
                          return_value=(show_fixture(),
                                        {"id": "hxh-ep5", "number": 5})):
            progress.completion_for_episode("hxh-ep5")
        self.assertEqual(self.fired(), [])

    def test_container_spanning_more_than_the_release_stays_silent(self):
        """A multi-season folder whose matched release covers only part of
        it: finishing 'the last file' is not finishing the release."""
        big = show_fixture(n_eps=200)
        big["meta"] = {"anilist_id": 11061}
        with patch.object(library, "episode_by_id",
                          return_value=(big, {"id": "hxh-ep148", "number": 148})):
            progress.completion_for_episode("hxh-ep148")
        self.assertEqual(self.fired(), [])

    def test_unknown_total_cannot_fire(self):
        """Airing/unknown AniList totals: no event until the total is known
        (Decision 25 — completion must not be guessed)."""
        with patch.object(anilist, "anilist_cache_read",
                          lambda: {"user": {"name": "X"}, "score_format": "POINT_10",
                                   "entries": [{"id": 11061, "episodes": None}],
                                   "_ts": 9999999999}):
            with patch.object(library, "episode_by_id",
                              return_value=(show_fixture(),
                                            {"id": "hxh-ep148", "number": 148})):
                progress.completion_for_episode("hxh-ep148")
        self.assertEqual(self.fired(), [])

    def test_unmatched_show_never_fires(self):
        with patch.object(library, "episode_by_id",
                          return_value=(show_fixture(aid=None),
                                        {"id": "x-ep12", "number": 12})):
            progress.completion_for_episode("x-ep12")
        self.assertEqual(self.fired(), [])

    def test_dismissal_is_persisted_and_new_events_still_fire(self):
        with patch.object(library, "episode_by_id",
                          return_value=(show_fixture(),
                                        {"id": "hxh-ep148", "number": 148})):
            progress.completion_for_episode("hxh-ep148")
        progress._dismiss_completion(11061, 1)
        self.assertEqual(self.fired(), [])
        with database.db() as c:
            seen = c.execute("SELECT seen FROM completion_events WHERE"
                             " media_id=11061 AND count=1").fetchone()[0]
        self.assertEqual(seen, 1)
        with patch.object(library, "episode_by_id",
                          return_value=(show_fixture(),
                                        {"id": "hxh-ep148", "number": 148})):
            progress.completion_for_episode("hxh-ep148")  # rewatch → new event
        self.assertEqual(self.fired()[0]["count"], 2)


class EntrySaveUnitTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.patches = [
            patch.object(config, "DB", Path(self.directory.name) / "hub.db"),
        ]
        for p in self.patches:
            p.start()
        database.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.directory.cleanup()

    def canned_state(self):
        return {"media_id": 11061, "is_favourite": False, "score_format": "POINT_10",
                "entry": {"status": "CURRENT", "score": 8, "progress": 3,
                          "repeat": 0, "started_at": None, "completed_at": None}}

    def test_patch_builds_one_changed_fields_mutation(self):
        """Decision 18.4: send changed fields, not a stale full entry."""
        captured = {}
        def fake_mutation(query, variables):
            captured["q"], captured["v"] = query, variables
            return {"SaveMediaListEntry": {"id": 1}}
        state = self.canned_state()
        with patch.object(anilist, "anilist_mutation", side_effect=fake_mutation), \
             patch.object(anilist, "anilist_entry_state", return_value=state):
            out = anilist.anilist_entry_save(11061, {"status": "COMPLETED",
                                                 "score": 9.5, "progress": 148,
                                                 "repeat": 2,
                                                 "started_at": "2025-01-02",
                                                 "completed_at": "2025-03-04"})
        self.assertNotIn("error", out)
        q = captured["q"]
        self.assertIn("status: COMPLETED", q)
        self.assertIn("score: 9.5", q)
        self.assertIn("progress: 148", q)
        self.assertIn("repeat: 2", q)
        self.assertIn("startedAt: {year: 2025, month: 1, day: 2}", q)
        self.assertIn("completedAt: {year: 2025, month: 3, day: 4}", q)
        self.assertIn("mediaId:$id", q)

    def test_invalid_status_rejected_before_any_write(self):
        with patch.object(anilist, "anilist_mutation",
                          side_effect=AssertionError("must not write")):
            out = anilist.anilist_entry_save(11061, {"status": "BEST_FRIEND"})
        self.assertIn("error", out)

    def test_invalid_date_rejected_before_any_write(self):
        with patch.object(anilist, "anilist_mutation",
                          side_effect=AssertionError("must not write")):
            out = anilist.anilist_entry_save(11061, {"started_at": "not-a-date"})
        self.assertIn("error", out)

    def test_favourite_toggle_verifies_the_remote_state(self):
        """Decision 18.4: ToggleFavourite is not idempotent — read, toggle
        only when different, verify by re-reading."""
        calls = []
        def fake_mutation(query, variables):
            calls.append(query)
            return {"ToggleFavourite": {"code": 200}}
        before = self.canned_state()
        after = dict(before); after["is_favourite"] = True
        with patch.object(anilist, "anilist_mutation", side_effect=fake_mutation), \
             patch.object(anilist, "anilist_entry_state",
                          side_effect=[before, after]):
            out = anilist.anilist_favourite_set(11061, True)
        self.assertNotIn("error", out)
        self.assertTrue(out["is_favourite"])
        self.assertEqual(len(calls), 1)
        self.assertIn("ToggleFavourite", calls[0])

    def test_favourite_toggle_trusts_its_own_answer_over_a_stale_read(self):
        """Found live 2026-10-22: right after ToggleFavourite AniList still
        reads the old flag. The toggle's own favourites list decides, and
        the corrected state is what gets cached for the next click."""
        before = self.canned_state()  # not a favourite
        def fake_mutation(query, variables):
            return {"ToggleFavourite": {"anime": {"pageInfo": {"hasNextPage": False},
                                                  "nodes": [{"id": 5}, {"id": 11061}]}}}
        with patch.object(anilist, "anilist_mutation", side_effect=fake_mutation), \
             patch.object(anilist, "anilist_entry_state", side_effect=[before, dict(before)]):
            out = anilist.anilist_favourite_set(11061, True)
        self.assertNotIn("error", out)
        self.assertTrue(out["is_favourite"])
        self.assertTrue(database.cache_get("entry-state:v1:11061", ttl=30)["is_favourite"])

    def test_unfavouriting_the_last_favourite_confirms(self):
        before = dict(self.canned_state(), is_favourite=True)
        with patch.object(anilist, "anilist_mutation", return_value={"ToggleFavourite": {
                    "anime": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}), \
             patch.object(anilist, "anilist_entry_state", side_effect=[before, dict(before)]):
            out = anilist.anilist_favourite_set(11061, False)
        self.assertNotIn("error", out)
        self.assertFalse(out["is_favourite"])

    def test_entry_state_reads_the_viewer_favourites_not_the_media_flag(self):
        """is_favourite comes from the Viewer's list, walking later pages
        only while the id is not found."""
        page1 = {"Media": {"id": 11061, "isFavourite": True, "mediaListEntry": None},
                 "Viewer": {"mediaListOptions": {"scoreFormat": "POINT_10"},
                            "favourites": {"anime": {"pageInfo": {"hasNextPage": True},
                                                     "nodes": [{"id": 1}]}}}}
        page2 = {"Viewer": {"favourites": {"anime": {"pageInfo": {"hasNextPage": False},
                                                     "nodes": [{"id": 2}]}}}}
        with patch.object(anilist, "_score_format", return_value="POINT_10"), \
             patch.object(anilist, "anilist_mutation", side_effect=[page1, page2]):
            out = anilist.anilist_entry_state(11061)
        self.assertFalse(out["is_favourite"])

    def test_favourite_already_in_desired_state_never_toggles(self):
        before = self.canned_state()  # is_favourite False, want False
        with patch.object(anilist, "anilist_mutation",
                          side_effect=AssertionError("must not toggle")), \
             patch.object(anilist, "anilist_entry_state", return_value=before):
            out = anilist.anilist_favourite_set(11061, False)
        self.assertFalse(out["is_favourite"])


class EntryRemove(unittest.TestCase):
    """Decision 136: the list row is looked up first; one that isn't there is
    done, one AniList keeps is an error, and the cached list drops it."""

    def remove(self, *answers):
        with patch.object(anilist, "service", return_value="anilist"), \
             patch.object(anilist, "forget_entry_state"), \
             patch.object(anilist, "list_cache_drop") as drop, \
             patch.object(anilist, "anilist_mutation", side_effect=answers) as ask:
            out = anilist.anilist_entry_remove(11061)
        return out, [c.args[1] for c in ask.call_args_list], drop.called

    def test_remove(self):
        row = {"Media": {"mediaListEntry": {"id": 77}}}
        self.assertEqual(self.remove(row, {"DeleteMediaListEntry": {"deleted": True}}),
                         ({"ok": True}, [{"id": 11061}, {"id": 77}], True))
        self.assertEqual(self.remove({"Media": {"mediaListEntry": None}}), ({"ok": True}, [{"id": 11061}], True))
        for answers in ((row, {"DeleteMediaListEntry": {"deleted": False}}), (None,)):
            out, _, dropped = self.remove(*answers)
            self.assertIn("error", out)
            self.assertFalse(dropped)

    def test_the_cached_list_lets_go_of_it(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "list.json"
            with patch.object(anilist, "anilist_cache_stale", return_value={"entries": [{"id": 1}, {"id": 2}]}), \
                 patch.object(anilist, "cache_path", return_value=f):
                anilist.list_cache_drop(1)
            self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["entries"], [{"id": 2}])


class EntryRouteTests(unittest.TestCase):
    """/api/entry over HTTP: local curation fallback without a token, 401
    shape with auth errors, validation errors."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.patches = [
            patch.object(config, "DB", Path(cls.directory.name) / "hub.db"),
            patch.object(config, "LIBRARY", None),
            patch.object(config, "ANILIST_TOKEN_FILE",
                         Path(cls.directory.name) / "token.json"),
            patch.object(config, "ANILIST_CACHE",
                         Path(cls.directory.name) / "anilist_cache.json"),
            # GET /api/entry resolves the show for the popup context; the
            # route tests must not scan a real library.
            patch.object(library, "media_by_id", lambda ident: {
                "id": ident, "title": "T", "collection": None, "kind": "show",
                "meta": {"anilist_id": 11061}, "seasons": []}),
        ]
        for p in cls.patches:
            p.start()
        database.init_db()
        import threading
        from http.server import ThreadingHTTPServer
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.bound = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        for p in reversed(cls.patches):
            p.stop()
        cls.directory.cleanup()

    def post(self, body, route="/api/entry"):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.bound}{route}",
            data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "Host": "127.0.0.1:8787"})
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, json.loads(res.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def get(self, path):
        req = urllib.request.Request(f"http://127.0.0.1:{self.bound}{path}",
                                     headers={"Host": "127.0.0.1:8787"})
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, json.loads(res.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def test_remove_from_the_list(self):
        """Decision 136: Remove from AniList, from the Library's menu."""
        def remove(body):
            return self.post(body, "/api/entry-remove")
        self.assertEqual(remove({"media_id": 11061})[0], 400)  # no account
        with patch.object(anilist, "account_present", return_value=True), \
             patch.object(anilist, "account_id", return_value="5"):
            self.assertEqual(remove({"media_id": "x"})[0], 400)
            self.assertEqual(remove({"media_id": 0})[0], 400)
            with database.db() as c:
                c.execute("DELETE FROM outbox")
            sync.outbox_enqueue(11061, patch={"progress": 3})
            with patch.object(anilist, "anilist_entry_remove",
                              side_effect=anilist.AniListTransientError("down")):
                code, body = remove({"media_id": 11061})
            self.assertEqual(code, 502)
            self.assertIn("error", body)
            self.assertEqual(sync.outbox_count(), 1)  # nothing removed: the waiting save stays
            with patch.object(anilist, "anilist_entry_remove", return_value={"ok": True}) as gone:
                self.assertEqual(remove({"media_id": 11061}), (200, {"ok": True, "dropped": 1}))
            gone.assert_called_once_with(11061)
            self.assertEqual(sync.outbox_count(), 0)  # it would put the show back

    def test_local_fallback_stores_curation_without_a_token(self):
        code, body = self.post({"media_id": 11061,
                                "patch": {"status": "COMPLETED", "score": 9}})
        self.assertEqual(code, 200)
        self.assertTrue(body["local"])
        self.assertEqual(body["entry"]["status"], "COMPLETED")
        self.assertEqual(body["entry"]["score"], 9)
        cur = library.curation_get("aid:11061")
        self.assertEqual(cur["status"], "COMPLETED")
        self.assertEqual(cur["score"], 9)

    def test_favourite_only_patch_works(self):
        code, body = self.post({"media_id": 11061, "patch": {},
                                "favourite": True})
        self.assertEqual(code, 200)
        self.assertEqual(body["entry"]["favourite"], True)

    def test_invalid_status_is_a_structured_400(self):
        code, body = self.post({"media_id": 11061,
                                "patch": {"status": "BEST_FRIEND"}})
        self.assertEqual(code, 400)

    def test_get_without_auth_is_the_local_curation_fallback(self):
        """TODO 17 (Decision 10's local fallback, read half): with no token
        at all the editing surface renders from the curation overlay — a
        clean 200 local payload, not a Connect nag. A token that EXISTS but
        is expired still raises the re-auth prompt through the live read."""
        code, body = self.get("/api/entry?id=11061")
        self.assertEqual(code, 200)
        self.assertTrue(body["local"])
        self.assertIn("entry", body)

    def test_get_with_garbage_id_is_a_structured_400(self):
        code, body = self.get("/api/entry?id=potato")
        self.assertEqual(code, 400)

    def test_busy_read_says_when_to_ask_again(self):
        """A read AniList refuses for now tells the page why and when its
        own retry is due (additive: `error` stays the friendly sentence)."""
        busy = anilist.AniListTransientError("x", status=429, retry_in=9.4)
        with patch.object(anilist, "load_token", return_value={"access_token": "t"}), \
                patch.object(anilist, "anilist_entry_state_quick", side_effect=busy):
            code, body = self.get("/api/entry?id=11061")
        self.assertEqual(code, 502)
        self.assertEqual(body, {"error": anilist.friendly_error(busy), "why": "busy", "retry_in": 10,
                                "service": "AniList"})


class ListCacheFollowsSavesTests(unittest.TestCase):
    """A status saved in the app shows on Home at once: the cached lists the
    spine reads take the confirmed state instead of waiting for the 5-15 min
    list refresh (found live 2026-11-09: Watching, but no airing card)."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cache = Path(self.directory.name) / "anilist_cache.json"
        self.patches = [patch.object(config, "DB", Path(self.directory.name) / "hub.db"),
                        patch.object(config, "ANILIST_CACHE", self.cache)]
        for p in self.patches:
            p.start()
        database.init_db()
        self.cache.write_text(json.dumps({
            "user": {"name": "X"}, "score_format": "POINT_10_DECIMAL", "favourites": [],
            "entries": [{"id": 195516, "status": "PLANNING", "progress": 0, "score": 0,
                         "score100": 0, "repeat": 0, "started_at": None,
                         "completed_at": None, "airing": "RELEASING"}],
            "_ts": 1234}), encoding="utf-8")

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.directory.cleanup()

    def state(self, **entry):
        return {"media_id": 195516, "is_favourite": True, "score_format": "POINT_10_DECIMAL",
                "entry": {"status": "CURRENT", "score": 8.5, "progress": 2, "repeat": 0,
                          "started_at": "2026-11-09", "completed_at": None, **entry}}

    def test_saved_status_lands_in_the_cached_lists(self):
        with patch.object(anilist, "anilist_mutation", return_value={"SaveMediaListEntry": {"id": 1}}), \
             patch.object(anilist, "anilist_entry_state", return_value=self.state()):
            anilist.anilist_entry_save(195516, {"status": "CURRENT"})
        cached = json.loads(self.cache.read_text(encoding="utf-8"))
        row = cached["entries"][0]
        self.assertEqual((row["status"], row["progress"], row["started_at"]), ("CURRENT", 2, "2026-11-09"))
        self.assertEqual((row["score100"], row["score"]), (85, 9))  # the list's score is POINT_10 (half-up)
        self.assertEqual(cached["favourites"], [195516])
        self.assertEqual(cached["_ts"], 1234)  # still the list's own age

    def test_failed_save_leaves_the_cache_alone(self):
        before = self.cache.read_text(encoding="utf-8")
        with patch.object(anilist, "anilist_mutation", return_value=None):
            anilist.anilist_entry_save(195516, {"status": "CURRENT"})
        self.assertEqual(self.cache.read_text(encoding="utf-8"), before)

    def test_entry_missing_from_the_lists_refetches_them(self):
        st = self.state()
        st["media_id"] = 1
        with patch.object(anilist, "_list_refetch") as refetch, \
             patch.object(anilist.threading, "Thread", side_effect=lambda target, daemon: type("T", (), {"start": lambda s: target()})()):
            anilist.list_cache_apply(1, st)
        refetch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
