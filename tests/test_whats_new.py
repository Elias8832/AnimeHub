"""Bundled "What's new" highlights for Stable releases and Unstable builds."""
import json
import re
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from tests import support  # noqa: F401
from animehub import backup, database, server, settings, system, whats_new

APP = (support.ROOT / "web" / "app.js").read_text(encoding="utf-8")


def _js_keys(const_name):
    m = re.search(rf"const {const_name} = \{{([\s\S]*?)\n\}};", APP)
    assert m, f"{const_name} not found in web/app.js"
    return set(re.findall(r"^\s+([a-z0-9_]+):", m.group(1), re.M))


class DataIntegrity(unittest.TestCase):
    def test_entries_are_well_formed_and_icons_exist(self):
        icons = _js_keys("ICONS")
        icons16 = _js_keys("ICON16")
        tabs_m = re.search(r"const SET_TABS = (\[.*?\]);", APP)
        self.assertIsNotNone(tabs_m)
        valid_tabs = set(re.findall(r'\["([a-z]+)"', tabs_m.group(1)))
        valid_views = {"home", "library", "browse", "history", "week", "settings", "year"}

        seen_ids = set()
        for rel in whats_new.RELEASES:
            self.assertIn("key", rel)
            self.assertIn("items", rel)
            for it in rel["items"]:
                self.assertIsInstance(it["id"], int)
                self.assertGreater(it["id"], 0)
                self.assertNotIn(it["id"], seen_ids, f"duplicate id {it['id']}")
                seen_ids.add(it["id"])
                self.assertIn(it["kind"], whats_new.KINDS)
                self.assertTrue(it["title"].strip())
                self.assertTrue(it["text"].strip())
                self.assertIn(it["icon"], icons, f"missing ICONS.{it['icon']}")
                self.assertIn(it["icon"], icons16, f"missing ICON16.{it['icon']}")
                if "where" in it:
                    self.assertIn(it["where"], ("pc", "windows", "linux", "android"))
                if "go" in it:
                    go = it["go"]
                    self.assertTrue(go.get("label"))
                    self.assertTrue("tab" in go or "view" in go)
                    if "tab" in go:
                        self.assertIn(go["tab"], valid_tabs)
                    if "view" in go:
                        self.assertIn(go["view"], valid_views)

    def test_backup_treats_seen_as_device_local(self):
        for key in ("whats_new_seen", "whats_new_ver", "whats_new_last"):
            self.assertIn(key, backup.LOCAL)
        self.assertIn("whats_new_seen", server.REMOTE_BLOCKED_SETTINGS)


class PayloadAndSeen(unittest.TestCase):
    def setUp(self):
        database.init_db()
        for key in ("whats_new_seen", "whats_new_ver", "whats_new_last"):
            settings.set_setting(key, "")
        settings.set_setting("tour_done", "1")

    def test_upgrade_without_seen_marks_only_current_release_unseen(self):
        p = whats_new.payload({"build": {"number": 700, "commit": "deadbeef1234567890"}})
        self.assertTrue(p["unstable"])
        self.assertEqual(p["releases"][0]["key"], "next")
        self.assertEqual(p["releases"][0]["label"], "Unstable · build 700")
        self.assertEqual(p["releases"][0]["url"], f"{whats_new.REPO_URL}/compare/v0.6...deadbeef1234567890")
        self.assertGreater(p["unseen"], 0)
        # Earlier stable releases must NOT be flagged unseen on upgrade
        for rel in p["releases"][1:]:
            self.assertEqual(rel["unseen"], 0)
            self.assertTrue(all(not it["unseen"] for it in rel["items"]))

    def test_incremental_unstable_unseen_and_mark_seen(self):
        top = whats_new.latest_id()
        # Simulate user already saw everything up to top - 1
        whats_new.mark_seen(top - 1)
        p = whats_new.payload({"build": None, "head": "abcdef1", "git_build": None})
        self.assertEqual(p["seen"], top - 1)
        self.assertEqual(p["releases"][0]["label"], "Unstable · abcdef1")
        unseen_ids = [it["id"] for it in p["releases"][0]["items"] if it["unseen"]]
        self.assertEqual(unseen_ids, [top])

        # Mark all seen -> unseen drops to 0, while `since` remembers the update range
        whats_new.mark_seen(update_info={"build": None, "head": "abcdef1", "git_build": None})
        p2 = whats_new.payload({"build": None, "head": "abcdef1", "git_build": None})
        self.assertEqual(p2["unseen"], 0)
        self.assertEqual(p2["unseen_all"], 0)
        self.assertEqual(p2["seen"], top)
        self.assertIsNotNone(p2["since"])
        self.assertEqual(p2["since"]["from_id"], top - 1)
        self.assertEqual(p2["since"]["to_id"], top)
        self.assertEqual(p2["since"]["count"], 1)

    def test_multi_release_skip_tracks_since_last_version_across_releases(self):
        # User was on v0.4 (max_id 10), then jumps straight to Unstable build 700
        settings.set_setting("whats_new_seen", "10")
        settings.set_setting("whats_new_ver", json.dumps({"label": "v0.4", "ref": "v0.4"}))
        upd = {"build": {"number": 700, "commit": "deadbeef1234"}, "head": None, "git_build": None}
        p = whats_new.payload(upd)
        self.assertIsNotNone(p["since"])
        self.assertEqual(p["since"]["from_label"], "v0.4")
        self.assertEqual(p["since"]["from_id"], 10)
        self.assertEqual(p["since"]["to_id"], whats_new.latest_id())
        self.assertEqual(p["since"]["url"], f"{whats_new.REPO_URL}/compare/v0.4...deadbeef1234")
        # After dismissing, Since v0.4 stays available until the next update
        whats_new.mark_seen(update_info=upd)
        p2 = whats_new.payload(upd)
        self.assertEqual(p2["unseen"], 0)
        self.assertEqual(p2["since"]["from_label"], "v0.4")
        self.assertEqual(p2["since"]["from_id"], 10)
        self.assertEqual(p2["since"]["url"], f"{whats_new.REPO_URL}/compare/v0.4...deadbeef1234")

    def test_platform_relevance_filters_auto_unseen_and_jump_links(self):
        fake_rels = [
            {
                "key": "next", "version": None, "base": "0.6", "date": "", "summary": "Next",
                "items": [
                    whats_new._item(100, "new", "Android only", "Phone stuff.", "phone", where="android", go={"label": "Online", "tab": "online"}),
                    whats_new._item(101, "new", "Windows only", "Win stuff.", "tv", where="windows", go={"label": "Player", "tab": "player"}),
                ],
            },
            {
                "key": "0.6", "version": "0.6", "date": "2026-12-09", "summary": "Old",
                "items": [whats_new._item(50, "new", "Old item", "Old.", "star")],
            },
        ]
        with patch.object(whats_new, "RELEASES", fake_rels):
            with patch.object(system, "ANDROID", False), patch.object(system, "WINDOWS", False):
                p_lin = whats_new.payload({"build": None, "head": None, "git_build": None})
                self.assertEqual(p_lin["platform"], "linux")
                self.assertEqual(p_lin["unseen"], 0)  # neither Android-only nor Windows-only triggers on Linux
                self.assertEqual(p_lin["unseen_all"], 2)
                self.assertTrue(all("go" not in it for it in p_lin["releases"][0]["items"]))
            with patch.object(system, "ANDROID", True), patch.object(system, "WINDOWS", False):
                p_and = whats_new.payload({"build": None, "head": None, "git_build": None})
                self.assertEqual(p_and["platform"], "android")
                self.assertEqual(p_and["unseen"], 1)
                self.assertIn("go", p_and["releases"][0]["items"][0])
                self.assertNotIn("go", p_and["releases"][0]["items"][1])

    def test_stable_release_hides_empty_next_bucket(self):
        stable_only = [
            {"key": "next", "version": None, "base": "0.7", "date": "", "summary": "", "items": []},
            {"key": "0.7", "version": "0.7", "date": "2027-01-10", "summary": "Big release",
             "items": [whats_new._item(50, "new", "Headline", "Details.", "star")]},
            {"key": "0.6", "version": "0.6", "date": "2026-12-09", "summary": "Prev",
             "items": [whats_new._item(20, "new", "Older", "Details.", "star")]},
        ]
        with patch.object(whats_new, "RELEASES", stable_only):
            p = whats_new.payload({"build": None, "head": None, "git_build": None})
            self.assertFalse(p["unstable"])
            self.assertEqual(p["releases"][0]["key"], "0.7")
            self.assertEqual(p["releases"][0]["label"], "v0.7")
            self.assertEqual(p["releases"][0]["url"], f"{whats_new.REPO_URL}/releases/tag/v0.7")
            self.assertEqual(p["unseen"], 1)


class SettingsApi(unittest.TestCase):
    def setUp(self):
        database.init_db()
        settings.set_setting("whats_new_seen", "")
        settings.set_setting("tour_done", "0")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def _req(self, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {"Host": f"127.0.0.1:{server.config.PORT}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, json.loads(raw) if raw else {}

    def test_fresh_tour_completion_silences_whats_new_popup(self):
        # Clear any stored value (simulate brand-new DB without key)
        with database.db() as c:
            c.execute("DELETE FROM settings WHERE key IN ('whats_new_seen', 'whats_new_ver', 'whats_new_last')")
        code, body = self._req("/api/settings", {"tour_done": True})
        self.assertEqual(code, 200)
        self.assertEqual(body["whats_new"]["unseen"], 0)
        self.assertEqual(body["whats_new"]["seen"], body["whats_new"]["latest"])
        self.assertIsNone(body["whats_new"]["since"])

    def test_post_whats_new_seen_and_validation(self):
        code, body = self._req("/api/settings", {"whats_new_seen": True})
        self.assertEqual(code, 200)
        self.assertEqual(body["whats_new"]["unseen"], 0)

        for bad in ("abc", False, -1, 1.5, []):
            code, _ = self._req("/api/settings", {"whats_new_seen": bad})
            self.assertEqual(code, 400, f"expected 400 for {bad!r}")


class FrontendRender(unittest.TestCase):
    def test_dialog_since_last_version_rollup_and_auto_trigger(self):
        script = r"""
const fs = require("fs");
const app = fs.readFileSync(%s, "utf8").replace(/\r\n/g, "\n");
function fnSrc(name) {
  const m = app.match(new RegExp(`(?:async\\s+)?function\\s+${name}\\b[\\s\\S]*?\\n\\}`));
  if (!m) throw new Error("missing " + name);
  return m[0];
}
const code = [
  app.match(/const dlHead = .*/)[0],
  app.match(/const dlFoot = .*/)[0],
  app.match(/const WN_WHERE = .*/)[0],
  app.match(/const WN_KINDS = .*/)[0],
  fnSrc("wnDate"),
  fnSrc("wnSincePick"),
  fnSrc("WhatsNewDlg"),
  fnSrc("whatsNewRow"),
  fnSrc("maybeWhatsNew"),
].join("\n");
const wn = {
  latest: 40, seen: 10, unseen: 3, unseen_all: 3, unstable: true, platform: "linux",
  repo_url: "https://example.com/repo", cur_ref: "deadbee",
  since: { from_id: 10, to_id: 40, from_label: "v0.4", from_ref: "v0.4", to_ref: "deadbee", url: "https://example.com/repo/compare/v0.4...deadbee", count: 3, relevant: 3 },
  releases: [
    { key: "next", version: null, label: "Unstable · build 700", short: "Unstable", date: "", summary: "Since v0.6", unstable: true, unseen: 2, max_id: 40, ref: "deadbee", url: "https://example.com/cmp",
      items: [
        { id: 40, kind: "new", title: "Fresh A", text: "New A.", icon: "star", unseen: true, relevant: true, go: { label: "Backup", tab: "data" } },
        { id: 39, kind: "improved", title: "Fresh B", text: "New B.", icon: "speed", unseen: true, relevant: true },
      ] },
    { key: "0.6", version: "0.6", label: "v0.6", short: "v0.6", date: "2026-12-09", summary: "v0.6 summary", unstable: false, unseen: 1, max_id: 24, ref: "v0.6", url: "https://example.com/0.6",
      items: [{ id: 17, kind: "new", title: "Browse", text: "Browse AniList.", icon: "compass", unseen: true, relevant: true }] },
    { key: "0.4", version: "0.4", label: "v0.4", short: "v0.4", date: "2026-10-31", summary: "v0.4 summary", unstable: false, unseen: 0, max_id: 10, ref: "v0.4", url: "https://example.com/0.4",
      items: [{ id: 10, kind: "new", title: "Old item", text: "Old.", icon: "tv", unseen: false, relevant: true }] },
  ],
};
let opened = null;
const S = { settings: { tour_done: true, whats_new: wn }, modal: { t: "wnew", rel: "since", from: "last" } };
const esc = (x) => String(x ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const ico = (k) => `<i:${k}>`;
const kb = (k) => `<k:${k}>`;
const cssUrl = (x) => x;
const srow = (t, d, c, k) => `<srow k="${k || ""}">${t}|${d}|${c}</srow>`;
const pkdo = (x) => x;
const wifiPhone = (s) => !!(s && s.phone && !s.android);
const location = { hash: "" };
const openWhatsNew = (o) => { opened = o; };
const fn = new Function("S","esc","ico","kb","cssUrl","srow","pkdo","wifiPhone","location","openWhatsNew",
  code + "; const dlg = WhatsNewDlg(), row = whatsNewRow(S.settings); S.modal.rel = '0.6'; const v06 = WhatsNewDlg(); S.modal.rel = 'since'; S.modal.from = '0.6'; const from06 = WhatsNewDlg(); S.modal = null; maybeWhatsNew(); return { dlg, v06, from06, row, checkAuto: opened };");
const res = fn(S, esc, ico, kb, cssUrl, srow, pkdo, wifiPhone, location, openWhatsNew);
console.log(JSON.stringify(res));
""" % json.dumps(str(support.ROOT / "web" / "app.js"))
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
        out = json.loads(proc.stdout)
        self.assertIn("Since v0.4", out["dlg"])
        self.assertIn("3 changes across 2 releases", out["dlg"])
        self.assertIn("Fresh A", out["dlg"])
        self.assertIn("Browse", out["dlg"])
        self.assertNotIn("Old item", out["dlg"])
        self.assertIn('data-a="wngo"', out["dlg"])
        self.assertIn("Compare on GitHub", out["dlg"])
        # Viewing an older tab offers one quiet "Everything since v0.6 ›" link (no duplicate chip bar)
        self.assertIn('data-a="wnfrom"', out["v06"])
        self.assertIn("Everything since v0.6", out["v06"])
        # Switching baseline to v0.6 shows only items after v0.6 (excludes Browse)
        self.assertIn("Since v0.6", out["from06"])
        self.assertIn("Fresh A", out["from06"])
        self.assertNotIn("Browse", out["from06"])
        self.assertIn("3 new", out["row"])
        self.assertIn("Everything added since v0.4", out["row"])
        self.assertEqual(out["checkAuto"], {"auto": True})


if __name__ == "__main__":
    unittest.main()
