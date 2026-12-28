"""The page's Content-Security-Policy (Decision 145): only the hub's own
scripts run, so a title or description that slips past esc() stays text."""

import base64
import hashlib
import http.client
import re
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from tests import support
from animehub import mal, remote, server
from animehub.config import config

WEB = support.ROOT / "web"


def directives(policy):
    return {d.split()[0]: d.split()[1:] for d in policy.split(";")}


class Csp(unittest.TestCase):
    def serve(self, handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        patched = mock.patch.object(config, "PORT", port)
        patched.start()
        self.addCleanup(patched.stop)
        return port

    def get(self, port, path, **headers):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", path, headers={"Host": f"127.0.0.1:{port}", **headers})
        r = c.getresponse()
        out = r.status, dict(r.getheaders()), r.read()
        c.close()
        return out

    def check(self, headers, body):
        """Each script written into the page is named by its hash, and nothing opens the door again."""
        d = directives(headers["Content-Security-Policy"])
        scripts = re.findall(rb"<script>(.*?)</script>", body, re.S)
        self.assertEqual(d["script-src"], ["'self'"] + [
            "'sha256-%s'" % base64.b64encode(hashlib.sha256(s).digest()).decode() for s in scripts])
        self.assertEqual((d["object-src"], d["base-uri"], d["frame-src"]), (["'none'"],) * 3)
        self.assertIn("blob:", d["worker-src"])  # hls.js, the phone player
        return scripts

    def test_the_page(self):
        port = self.serve(server.Handler)
        _, h, body = self.get(port, "/")
        self.assertEqual(len(self.check(h, body)), 3)
        # An unchanged page is a 304, whose headers replace the ones the browser kept.
        st, h2, _ = self.get(port, "/", **{"If-None-Match": h["ETag"]})
        self.assertEqual((st, h2["Content-Security-Policy"]), (304, h["Content-Security-Policy"]))
        self.assertNotIn("Content-Security-Policy", self.get(port, "/app.js")[1])

    def test_the_small_pages(self):
        port = self.serve(server.Handler)
        _, h, body = self.get(port, "/auth/callback")
        self.assertEqual(len(self.check(h, body)), 1)
        with mock.patch.object(mal, "auth_finish", return_value={"ok": True, "user": "<script>x()</script>"}):
            _, h, body = self.get(port, "/auth/mal/callback?code=a&state=b")
        self.assertEqual(len(self.check(h, body)), 1)  # a name can't become a script

    def test_the_pairing_pages(self):
        port = self.serve(server.RemoteHandler)
        _, h, body = self.get(port, "/pair")
        self.assertEqual(len(self.check(h, body)), 1)
        self.addCleanup(remote._code.update, code=None, until=0, tries=0)
        _, h, body = self.get(port, "/pair?c=" + remote.new_code(), **{
            "User-Agent": "Mozilla/5.0 (Linux; Android 15) Chrome/140.0 Mobile"})
        self.assertIn(b"Open in the app", body)
        self.assertEqual(len(self.check(h, body)), 1)

    def test_the_page_uses_nothing_the_policy_stops(self):
        app = (WEB / "app.js").read_text(encoding="utf-8")
        page = (WEB / "index.html").read_text(encoding="utf-8")
        for text in (app, page):
            # A handler inside a tag never runs: use data-a or addEventListener.
            self.assertIsNone(re.search(r"<[a-z][^<>\n]*\son[a-z]+=", text))
        self.assertIsNone(re.search(r"\beval\(|new Function\(", app))


if __name__ == "__main__":
    unittest.main()
