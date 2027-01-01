"""The HTTP server, its API routes and app startup."""

import base64
import contextlib
import functools
import gzip
import hashlib
import hmac
import html
import json
import math
import mimetypes
import traceback
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.client import HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlparse

from . import LOADED_AT, alpics, android, anicli, anilist, artsize, autodl, background, backup, catalog, damage, database, discord, downloader, firewall, fonts, franchise, journal, lengths, library, mal, mapping, metadata, notify, pages, peersync, phoneplay, player, playlists, progress, recap, recommend, schedule, remote, settings, streaming, subtitles, sync, system, tools, upscale, update, util, whats_new
from .config import config, APP_BROWSERS, CONFIG_PATH, CONFIG_WARNINGS, WEB


def open_show_folder(show_id):
    """Open a disk show's folder in the user's file manager."""
    show = next((s for s in library.scan_library() if s["id"] == show_id), None)
    if not show or not show.get("path"):
        raise ValueError("no such show on disk")
    path = library.abs_path(show["path"])
    if path is None:
        raise ValueError("folder not found")
    # normpath, not resolve: a show linked in from another disk (a symlink, a
    # Windows junction) leads outside the library, and opens under its link.
    path = Path(os.path.normpath(path))
    if path.is_file():
        path = path.parent
    if not path.is_dir() or not any(path.is_relative_to(os.path.normpath(r)) for _, r in library.roots()):
        raise ValueError("folder not found")
    system.open_external(path)


_WIN_RESERVED_RE = re.compile(
    r"^(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)(?:\..*)?[. ]*$",
    re.I,
)


def file_name(route):
    """The file a picture or font address names: its last part only (no
    path walking), or None. Never one with ":": on Windows "D:x" joined to
    a folder is a file on drive D: (Decision 41). Never "." or "..",
    trailing dots/spaces, backslashes, or Windows reserved device names
    (CON, CON.woff2, NUL, COM1, ...) which can block a handler thread (S5-3)."""
    if not route or "\\" in route:
        return None
    name = os.path.basename(route)
    if not name or name in (".", "..") or ":" in name or name[-1] in (".", " "):
        return None
    if _WIN_RESERVED_RE.match(name):
        return None
    return name


def open_in_browser(url):
    if not re.fullmatch(r"https://anilist\.co/anime/\d+/?", url or ""):
        raise ValueError("untrusted url")
    system.open_external(url)


AUTH_CALLBACK_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Anime Hub — AniList</title><style>
body{font:15px/1.5 system-ui,sans-serif;background:#0a0a0c;color:#f5f5f7;
display:grid;place-items:center;height:100vh;margin:0}
div{max-width:420px;text-align:center}b{color:#97b8ff}
</style></head><body><div id="m">Finishing AniList connection…</div>
<script>
"use strict";
const m = document.getElementById("m");
const h = new URLSearchParams(location.hash.slice(1));
// The token lives in the URL fragment only until now — strip it from the
// address bar (and thereby history/backups) before anything else.
history.replaceState(null, "", "/auth/callback");
const t = h.get("access_token");
if (!t) {
  m.textContent = "No token found in the redirect URL — start the connection from the app again.";
} else {
  fetch("/api/auth/callback", { method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ access_token: t, expires_in: Number(h.get("expires_in")) || null }) })
  .then((r) => r.json())
  .then((j) => {
    if (j.ok && window.AnimeHubApp) return location.replace("/");  // the Android app: back to the hub (Decision 88)
    if (j.ok) { m.innerHTML = "AniList connected as <b></b> — you can close this tab."; m.querySelector("b").textContent = j.user; setTimeout(() => window.close(), 3000); }
    else m.textContent = "Connect failed: " + (j.error || "unknown reason");
  })
  .catch(() => { m.textContent = "Connect failed — could not reach the hub. Is it still running?"; });
}
</script></body></html>"""


def mal_callback_page(r):
    """The page MAL's redirect lands on (Decision 75). A connection this hub
    didn't start keeps the address in the bar: pasted into the hub that
    did start it (another port), it finishes there."""
    if r.get("ok"):
        msg = "MyAnimeList connected as <b>%s</b> — you can close this tab." % html.escape(r.get("user") or "")
        script = ('history.replaceState(null, "", "/auth/mal/callback"); '
                  'if (window.AnimeHubApp) location.replace("/"); else setTimeout(() => window.close(), 3000);')
    elif r.get("foreign"):
        msg = ("This Anime Hub didn't start that connection. If another Anime Hub window asked, copy this "
               "page's address and paste it there: Settings → Account → MyAnimeList.")
        script = ""
    else:
        msg = html.escape(r.get("error") or "Connect failed.")
        script = 'history.replaceState(null, "", "/auth/mal/callback");'
    return AUTH_CALLBACK_PAGE.split("<body>")[0].replace("Anime Hub — AniList", "Anime Hub — MyAnimeList") + \
        '<body><div id="m">%s</div><script>"use strict";%s</script></body></html>' % (msg, script)


PAIR_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark"><meta name="theme-color" content="#101114">
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/icon-180.png">
<title>Anime Hub — pair this phone</title><style>
@font-face{font-family:H;src:url(/fonts/hanken-grotesk-latin.woff2) format("woff2");font-weight:100 900}
body{font:16px/1.5 H,system-ui,sans-serif;background:#101114;color:#eceae6;display:grid;place-items:center;min-height:100vh;margin:0;padding:0 24px;box-sizing:border-box}
main{max-width:360px;width:100%}h1{font-size:26px;margin:0 0 6px}p{color:#a5a29c;margin:0 0 22px}
input{width:100%;box-sizing:border-box;font:600 30px/1 ui-monospace,monospace;letter-spacing:.35em;text-align:center;padding:14px;border-radius:14px;border:1px solid #3a3a40;background:#18191d;color:#fff}
button{margin-top:14px;width:100%;padding:14px;border:0;border-radius:14px;background:#f2a46f;color:#111;font:700 17px H,system-ui,sans-serif}
#m{min-height:24px;margin-top:14px;color:#f2a46f}
a.b{display:block;text-align:center;text-decoration:none;padding:14px;border-radius:14px;background:#f2a46f;color:#111;font:700 17px H,system-ui,sans-serif}
a.b,button.alt{display:flex;align-items:center;justify-content:center;gap:10px}a.b svg,button.alt svg{width:22px;height:22px;flex:none}a.b svg.droid{width:30px;height:19px;margin-top:-3px}
button.alt{background:#24252a;color:#eceae6}.note{font-size:17px;margin:2px 0 0;color:#c9c6c0}.note a{color:#eceae6}
</style></head><body>@BODY@</body></html>"""

PAIR_FORM = """<main><h1>Pair this phone</h1>
<p>On the PC, open Anime Hub → Settings → Phone remote and type the 6-digit code shown there.</p>
<form id="f"><input id="c" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000" aria-label="Pairing code" autofocus>
<button>Pair</button></form><div id="m">@MSG@</div></main>
<script>
"use strict";
document.getElementById("f").onsubmit = (ev) => {
  ev.preventDefault();
  const m = document.getElementById("m");
  fetch("/api/remote/pair", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code: document.getElementById("c").value }) })
    .then((r) => r.json())
    .then((j) => { if (j.ok) location.replace("/"); else m.textContent = j.error || "That didn't work."; })
    .catch(() => { m.textContent = "Can't reach the PC. Is Anime Hub still running?"; });
};
</script>"""

# The QR link on an Android phone: the app or this browser. The code stays
# unused until one of them pairs with it.
PAIR_CHOICE = """<main><h1>Pair this phone</h1>
<p>Use Anime Hub in its Android app, or here in the browser as a remote.</p>
<a class="b" href="@APP@"><svg class="droid" viewBox="1 4.5 22 14" aria-hidden="true"><path d="M2 18a10 10 0 0 1 20 0z" fill="currentColor"/><path d="M6.5 9.6 4.5 6M17.5 9.6l2-3.6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/><circle cx="8" cy="14" r="1.3" fill="#f2a46f"/><circle cx="16" cy="14" r="1.3" fill="#f2a46f"/></svg>Open in the app</a>
<button id="w" class="alt"><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/></svg>Use in this browser</button><div id="m"></div>
<p class="note">There's also an <a href="@GET@">Android version</a> that plays episodes on the phone itself.</p></main>
<script>
"use strict";
document.getElementById("w").onclick = () => {
  const m = document.getElementById("m");
  fetch("/api/remote/pair", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code: "@CODE@" }) })
    .then((r) => r.json())
    .then((j) => { if (j.ok) location.replace("/"); else m.textContent = j.error || "That didn't work."; })
    .catch(() => { m.textContent = "Can't reach the PC. Is Anime Hub still running?"; });
};
</script>"""

# The page's own scripts carry "?v=auto" in web/index.html; the hub swaps it
# for a short code made from each file's content (Decision 72), so a changed
# file is always fetched fresh and nobody bumps a number by hand (two threads
# bumping the same line kept clashing on merge).
ASSET_STAMP = re.compile(r"/(app\.js|style\.css)\?v=auto")


# Content-Security-Policy (Decision 145): the second lock behind esc() in
# app.js. A page runs the hub's own script files and the scripts written into
# that very page, each named by its hash; anything a title or a description
# smuggled in stays text. Styles are free: the page sets them everywhere.
# Pictures come from AniList, Crunchyroll and other sites. blob: is hls.js,
# the phone player. The hashes are made from the finished page, so the small
# pages above must escape what they fill in.
INLINE_SCRIPT = re.compile(rb"<script>(.*?)</script>", re.S)
CSP = ("default-src 'self'; script-src 'self'%s; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https: http:; "
       "media-src 'self' blob:; worker-src 'self' blob:; object-src 'none'; base-uri 'none'; form-action 'self'; "
       "frame-src 'none'; frame-ancestors 'self'")


@functools.lru_cache(maxsize=16)
def csp(page):
    """The policy for one HTML page (bytes)."""
    return CSP % "".join(" 'sha256-%s'" % base64.b64encode(hashlib.sha256(s).digest()).decode()
                         for s in INLINE_SCRIPT.findall(page))


def asset_code(body):
    return hashlib.sha1(body).hexdigest()[:10]


def index_html():
    page = system.read_bytes(WEB / "index.html").decode("utf-8")

    def stamp(m):
        try:
            code = asset_code(system.read_bytes(WEB / m.group(1)))
        except OSError:
            return m.group(0)
        return f"/{m.group(1)}?v={code}"
    return ASSET_STAMP.sub(stamp, page).encode("utf-8")


# The page's own files, squeezed once per version: {content code: gzipped
# body}. app.js and style.css are ~1 MB together and a phone fetched them
# whole on every open.
_packed = {}
_packed_lock = threading.Lock()


def packed(code, body):
    with _packed_lock:
        hit = _packed.get(code)
    if hit is None:
        hit = gzip.compress(body, compresslevel=9)
        with _packed_lock:
            while len(_packed) >= 8:  # old versions of a file being edited
                _packed.pop(next(iter(_packed)))
            _packed[code] = hit
    return hit


MANIFEST = {"id": "/", "name": "Anime Hub", "short_name": "Anime Hub", "start_url": "/", "scope": "/", "display": "standalone",
            "background_color": "#101114", "theme_color": "#101114",
            "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"},
                      {"src": "/icon-180.png", "sizes": "180x180", "type": "image/png"},
                      # Android's "Install app" wants PNGs of these two sizes.
                      {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]}


def _no_constant(name):
    """NaN and Infinity aren't JSON: a stored Infinity came back out as
    `Infinity`, which the page's JSON.parse refuses (the whole library)."""
    raise ValueError(f"{name} is not a number JSON allows")


# Changes the Android app hands to its PC soon after (Decision 91).
SYNC_SOON = ("/api/watched", "/api/bulk-watched", "/api/entry-watched", "/api/playlists", "/api/entry", "/api/entry-remove", "/api/reset",
             "/api/continue-hide", "/api/rewatch")

# Settings a paired Wi-Fi phone may not change: PC lifecycle, background jobs,
# updates, VPN security guards, and PC mpv player/design/cache/key settings.
REMOTE_BLOCKED_SETTINGS = frozenset({
    "keep_running", "start_at_login", "peer_bg_sync",
    "notify_enabled", "notify_airing", "notify_airing_lists", "notify_airing_delay",
    "notify_downloads", "notify_updates",
    "upscale_banners", "upscale_style",
    "update_check", "update_vpn_only", "update_channel", "update_asked", "whats_new_seen",
    "vpn_warn", "aniskip_vpn_warn",
    "measure_lengths", "discord_status",
    "mpv_keys", "mpv_keys2", "mpv_look", "mpv_marks", "mpv_sub_sdh",
    *settings.MPV_OPTIONS,
    "mpv_start_volume", "mpv_skip_seconds",
    "mpv_click", "mpv_click_windowed", "mpv_double", "mpv_wheel",
    "mpv_right", "mpv_right_double", "mpv_priority",
    "mpv_loaded", "mpv_thumb", "mpv_cache", "mpv_sharp",
    "mpv_alang", "mpv_slang",
    "mpv_sub_font", "mpv_sub_size", "mpv_sub_bold", "mpv_sub_color",
    "mpv_sub_outline", "mpv_sub_outline_color", "mpv_sub_blur",
    "mpv_sub_spacing", "mpv_sub_back", "mpv_sub_pos", "mpv_sub_styled",
})


def _remote_settings_payload(data):
    """Redact PC-local filesystem paths from /api/settings for paired Wi-Fi phones."""
    out = dict(data)
    out["library_root"] = None
    out["library_extra"] = [{"id": e["id"], "path": None, "state": e["state"]}
                            for e in (data.get("library_extra") or ())]
    out["data_dir"] = None
    out["config_path"] = None
    out["backup"] = {"ok": False}
    if isinstance(data.get("tools"), dict):
        out["tools"] = {k: (k if v else None) for k, v in data["tools"].items()}
    if isinstance(data.get("upscale"), dict):
        up = dict(data["upscale"])
        up["found"] = bool(up.get("found"))
        out["upscale"] = up
    if isinstance(data.get("lengths"), dict):
        ln = dict(data["lengths"])
        ln["tool"] = None
        out["lengths"] = ln
    return out


class Handler(BaseHTTPRequestHandler):
    # The paired phone a request on the Wi-Fi listener comes from
    # (RemoteHandler, Decision 43); None on the main server.
    remote_device = None
    # Answers say HTTP/1.1: Chrome only asks "has this changed?" (ETag, a
    # bodiless 304) of a 1.1 server; to a 1.0 one it fetched every picture
    # and the whole library again. Each answer still closes its connection,
    # as before, so one without a Content-Length (a relayed stream) ends.
    protocol_version = "HTTP/1.1"

    # Whether this request's answer has begun (see _guarded).
    _answered = False
    # A connection that sends nothing (or stops reading) lets its thread go
    # after a minute instead of holding it for good.
    timeout = 60

    def _settings_response(self, **extra):
        payload = settings.settings_payload()
        if self.remote_device is not None:
            payload = _remote_settings_payload(payload)
        return {**extra, **payload, "phone": self.remote_device is not None or system.ANDROID,
                "fonts": fonts.all_fonts()}

    def send_response(self, code, message=None):
        self._answered = True
        super().send_response(code, message)

    def end_headers(self):
        self.send_header("Connection", "close")
        super().end_headers()

    def _guarded(self, handle):
        """One request, never without an answer: an unexpected error is a
        logged 500, not a dropped connection the page reads as "the hub
        isn't running"."""
        try:
            handle()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser left
        except Exception as e:
            util.log("%s %s failed: %r" % (self.command, urlparse(self.path).path, e))
            traceback.print_exc()
            if not self._answered:
                # Any device on the Wi-Fi listener (paired or unpaired) gets no
                # internal exception details; the PC page and the log keep them.
                msg = ("Internal server error" if (isinstance(self, RemoteHandler) or self.remote_device is not None)
                       else "Something went wrong in the hub: %s" % e)
                try:
                    self.send_json({"error": msg}, 500)
                except OSError:
                    pass
            self.close_connection = True

    def log_message(self, fmt, *args):
        pass

    def check_local(self):
        """Browsers allow cross-site simple POSTs to loopback; a foreign Host
        header (DNS rebinding) or a non-JSON POST body is never ours. The
        accepted port follows the configured one — a hardcoded value rejects
        every request from an alternate-port instance (TODO 22, hit live
        during the config work). The JSON content-type gate lives in do_POST.
        Config `remote_hosts` adds names a proxy forwards to us, e.g.
        `tailscale serve` (Decision 36); those match on any port, since the
        proxy, not this server, owns it."""
        host = self.headers.get("Host", "")
        if system.ANDROID and android.app_key() and not self._app_page():
            self.send_error(403)  # another app on the phone (Decision 88)
            return False
        # S5-2: refuse cross-site subresource/fetch probes (e.g. <img> scans of
        # /img/stream-<id>.jpg or /api/franchise) while keeping OAuth redirects
        # (Sec-Fetch-Mode: navigate) and non-browser clients working.
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        fetch_mode = (self.headers.get("Sec-Fetch-Mode") or "").strip().lower()
        if fetch_site in ("cross-site", "same-site") and fetch_mode != "navigate":
            self.send_error(403)
            return False
        if host in (f"127.0.0.1:{config.PORT}", f"localhost:{config.PORT}"):
            return True
        name = host.rsplit(":", 1)[0] if ":" in host else host
        if name and name.lower() in config.REMOTE_HOSTS:
            return True
        self.send_error(403)
        return False

    def _app_page(self):
        """The Android app's own page: it carries the app's secret cookie."""
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except CookieError:
            return False
        got = jar.get(android.APP_COOKIE)
        return bool(got) and hmac.compare_digest(got.value, android.app_key())

    def send_json(self, obj, code=200, etag=False):
        """JSON out. Gzipped when the browser takes it (TODO 61: the library
        payload is ~800 KB raw, ~120 KB gzipped — it matters on the phone).
        `etag`: a body the browser already has is a bodiless 304."""
        body = json.dumps(obj).encode()
        tag = None
        if etag and code == 200:
            tag = '"%s"' % hashlib.sha1(body).hexdigest()[:20]
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return
        zipped = len(body) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if zipped:
            body = gzip.compress(body, compresslevel=4)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if zipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if tag:
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", "no-cache")
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype, cache=False, corp=False):
        """A file as it is. `cache`: the browser keeps it for a day, and it
        carries its date and size, so after that day an unchanged one is a
        bodiless 304 (fonts and episode pictures were fetched whole again
        every day)."""
        tag = None
        if cache:
            try:
                st = Path(path).stat()
            except OSError:
                self.send_error(404)
                return
            tag = '"%x-%x"' % (st.st_mtime_ns, st.st_size)
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", "max-age=86400")
                if corp:
                    self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.end_headers()
                return
        try:
            body = system.read_bytes(path)
        except OSError:
            self.send_error(404)
            return
        self.send_file_body(body, ctype, cache, tag, corp=corp)

    def send_web(self, name, ctype):
        try:
            body = system.read_bytes(WEB / name)
        except OSError:
            self.send_error(404)
            return
        self.send_page_file(body, ctype)

    def send_art(self, path):
        """A poster or banner, sized for the screen that asks (artsize,
        Decision 86). A banner can be swapped for its upscaled version under
        the same name; the page's ?v= is the file's date, so a link whose ?v=
        matches is that picture for good and stays in the browser's cache.
        Any other link asks again each time (a bodiless 304 while unchanged)."""
        try:
            st = Path(path).stat()
        except OSError:
            self.send_error(404)
            return
        tier = artsize.tier_of(self.headers.get("Cookie"))
        tag = '"%x-%x-%x"' % (st.st_mtime_ns, st.st_size, tier or 0)
        v = (parse_qs(urlparse(self.path).query).get("v") or [""])[0]
        cache = "max-age=31536000, immutable" if v == str(int(st.st_mtime)) else "no-cache"
        if self.headers.get("If-None-Match") == tag:
            self.send_response(304)
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", cache)
            self.send_header("Vary", "Cookie")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            return
        try:
            body = system.read_bytes(artsize.pick(path, tier))
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", tag)
        self.send_header("Cache-Control", cache)
        self.send_header("Vary", "Cookie")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(body)

    def send_alpic(self, rel):
        """One of AniList's PNG pictures as a JPEG, for a phone (alpics,
        Decision 90). AniList names a picture after its content, so the
        copy is that picture for good. No copy (a PC asking, see-through,
        AniList or mpv not there): on to AniList's own link."""
        url = alpics.source(rel)
        if not url:
            self.send_error(404)
            return
        out = alpics.copy(rel) if artsize.tier_of(self.headers.get("Cookie")) else None
        body = None
        if out:
            try:
                body = system.read_bytes(out)
            except OSError:
                pass
        if body is None:
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            # A see-through one stays AniList's: the phone needn't ask again today.
            self.send_header("Cache-Control", "max-age=86400" if alpics.kept(rel) else "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=31536000, immutable")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(body)

    def send_video(self, path):
        """A video file in pieces (HTTP Range), so the phone's player can
        start at once and jump anywhere without loading the whole file."""
        try:
            f = open(path, "rb")
        except OSError:
            self.send_error(404)
            return
        with f:
            size = os.fstat(f.fileno()).st_size
            want = phoneplay.byte_range(self.headers.get("Range"), size)
            if want == "bad":
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = want or (0, size - 1)
            self.send_response(206 if want else 200)
            self.send_header("Content-Type", mimetypes.guess_type(str(path))[0] or "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if want:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    if not remote.conn_ok(self.connection):
                        break
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass  # the player jumped elsewhere and dropped this piece

    def send_relay(self, tok, url):
        """Pass one piece of an online episode on to the phone: a playlist
        rewritten to point back here, anything else as it comes."""
        try:
            kind, got = phoneplay.relay_open(tok, url, self.headers.get("Range"))
        except phoneplay.RelayRefused:
            self.send_error(404)
            return
        except HTTPError as e:
            e.close()
            self.send_error(e.code if 400 <= e.code < 600 else 502)
            return
        except (OSError, HTTPException, ValueError) as e:
            util.log("phone relay: %s" % e)
            self.send_error(502)
            return
        if kind == "playlist":
            self.send_file_body(got.encode(), "application/vnd.apple.mpegurl", nosniff=True)
            return
        if kind == "bytes":
            self.send_file_body(got, "application/octet-stream", nosniff=True)
            return
        with got:
            self.send_response(got.status)
            for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                if got.headers.get(h):
                    self.send_header(h, got.headers[h])
            # The site's Content-Type rides on the hub's own address: never
            # let a browser read a piece as a page of the hub.
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                while True:
                    if not remote.conn_ok(self.connection):
                        break
                    chunk = got.read(256 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (OSError, HTTPException):
                pass  # the phone jumped elsewhere, or the site stopped

    def send_page_file(self, body, ctype):
        """One of the page's own text files (the page, app.js, style.css,
        sw.js). Gzipped when the browser takes it, and a copy the browser
        already has is a bodiless 304. A link whose ?v= is this content's
        code (Decision 72) is that file for good: the browser keeps it and
        doesn't ask again. Any other link asks each time, as before."""
        code = asset_code(body)
        v = (parse_qs(urlparse(self.path).query).get("v") or [""])[0]
        zipped = len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        policy = csp(body) if ctype.startswith("text/html") else None
        tag = '"%s%s"' % (code, "-gz" if zipped else "")
        fresh = self.headers.get("If-None-Match") != tag
        if fresh and zipped:
            body = packed(code, body)
        self.send_response(200 if fresh else 304)
        if fresh:
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if zipped:
                self.send_header("Content-Encoding", "gzip")
        self.send_header("ETag", tag)
        self.send_header("Cache-Control", "max-age=31536000, immutable" if v == code else "no-cache")
        self.send_header("Vary", "Accept-Encoding")
        if policy:  # on a 304 too: it replaces the one kept with the page
            self.send_header("Content-Security-Policy", policy)
        self.end_headers()
        if fresh:
            self.wfile.write(body)

    def send_file_body(self, body, ctype, cache=False, etag=None, nosniff=False, corp=False):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", csp(body))
        if nosniff:
            self.send_header("X-Content-Type-Options", "nosniff")
        if corp:
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if etag:
            self.send_header("ETag", etag)
        if cache:
            self.send_header("Cache-Control", "max-age=86400")
        else:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._guarded(self._get)

    def _get(self):
        if not self.check_local():
            return
        url = urlparse(self.path)
        route, qs = url.path, parse_qs(url.query)
        if route == "/api/library":
            self.send_json(library.full_library(), etag=True)
        elif route == "/api/anilist":
            try:
                self.send_json(anilist.anilist_user_data())
            except Exception as e:
                if anilist.cache_path().exists():
                    try:
                        stale = json.loads(system.read_bytes(anilist.cache_path()))
                        stale["stale"] = True
                        self.send_json(stale)
                        return
                    except Exception:
                        pass
                self.send_json({"error": anilist.friendly_error(e)}, 502)
        elif route == "/api/entry":
            try:
                mid = int(qs.get("id", ["0"])[0])
            except ValueError:
                self.send_json({"error": "'id' must be an integer"}, 400)
                return
            if mid <= 0:
                self._bad("'id' must be an integer")
                return
            # Additive (Decision 83): `service` reads the entry on AniList or
            # MyAnimeList — the editor's own pick — instead of the one in use.
            which = qs.get("service", [None])[0]
            if which is not None and which not in anilist.SERVICES:
                self._bad("'service' must be \"anilist\" or \"mal\"")
                return
            with anilist.using(which):
                self._entry_get(mid)

        elif route == "/api/storage":
            # Additive (Decision 136): sizes per local episode and drive space.
            self.send_json(library.storage())

        elif route == "/api/journal":
            # Additive (Elias, 2026-10-24): the Journal from your AniList activity.
            try:
                since = int(qs.get("since", ["0"])[0])
            except ValueError:
                self._bad("'since' must be an integer (unix seconds)")
                return
            self.send_json(journal.journal(since))
        elif route == "/api/year-in-review":
            # Additive (TODO 311, Decision 117): the Year in review page's data.
            raw_y = qs.get("year", [None])[0]
            year = None
            if raw_y is not None and raw_y != "":
                try:
                    year = int(raw_y)
                except ValueError:
                    self._bad("'year' must be an integer")
                    return
                if not (1990 <= year <= 2100):
                    self._bad("'year' out of range")
                    return
            self.send_json(journal.year_review(year))
        elif route == "/api/schedule":
            self.send_json(schedule.schedule())
        elif route == "/api/catalog":
            # TODO 260 (additive): the Browse tab — AniList's public catalog,
            # read on demand, kept in memory a few minutes only.
            try:
                self.send_json(catalog.catalog(qs))
            except ValueError as e:
                self._bad(str(e))
            except Exception as e:
                self.send_json({"error": anilist.friendly_error(e), **anilist.error_hint(e)}, 502)
        elif route == "/api/recommendations":
            # TODO 65 (additive): Home's "Recommended for you" row.
            self.send_json(recommend.recommendations())
        elif route == "/api/outbox":
            # TODO 14: the sync chip's list of queued changes (additive).
            self.send_json({"items": sync.outbox_items()})
        elif route == "/api/auth/status":
            self.send_json(anilist.auth_status(consume_discarded=True))
        elif route == "/api/settings":
            # TODO 15: the settings surface's read side (Decision 5) —
            # toggles + running config + detected tools, never the token.
            # additive (Decision 43): on a paired phone, Settings hides what
            # a phone can't change and redacts PC-local filesystem paths.
            self.send_json(self._settings_response())
        elif route == "/api/browse":
            # Decision 32: the library folder picker walks one level at a time.
            try:
                self.send_json(settings.browse_dirs(qs.get("path", [""])[0]))
            except ValueError as e:
                self._bad(str(e))
        elif route == "/auth/callback":
            self.send_file_body(AUTH_CALLBACK_PAGE.encode(), "text/html; charset=utf-8")
        elif route == "/auth/mal/callback":
            # Decision 75: MyAnimeList sends the browser back here with a
            # one-time code; the hub trades it for the login itself.
            if qs.get("error"):
                r = {"error": "MyAnimeList said no (%s) — start again from the app." % qs["error"][0][:60]}
            else:
                r = mal.auth_finish(qs.get("code", [None])[0], qs.get("state", [None])[0])
            self.send_file_body(mal_callback_page(r).encode(), "text/html; charset=utf-8")
        elif route.startswith("/notify-action/"):
            # Windows Toast click/action handoff (127.0.0.1 only; blocked on remote).
            # Plain Open redirects immediately; mutating actions (Play/Download)
            # render a same-origin page that POSTs /api/notify/action so GET stays side-effect-free.
            tok = route[len("/notify-action/"):]
            item = notify.lookup_action(tok) if tok and "/" not in tok else None
            if not item:
                self.send_response(302)
                self.send_header("Location", "/#home")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif item["action"] in ("default", "open", ""):
                notify.consume_action(tok, execute=False)
                self.send_response(302)
                self.send_header("Location", "/#" + item["route"])
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                page = (
                    "<!doctype html><meta charset=utf-8><title>Anime Hub</title>"
                    "<body style='background:#101114;color:#e5e7eb;font-family:system-ui'>"
                    "<script>"
                    f"fetch('/api/notify/action',{{method:'POST',headers:{{'Content-Type':'application/json'}},"
                    f"body:JSON.stringify({{token:{json.dumps(tok)}}})}})"
                    f".finally(function(){{location.replace('/#'+{json.dumps(item['route'])});}});"
                    "</script></body>"
                )
                self.send_file_body(page.encode(), "text/html; charset=utf-8")
        elif route == "/api/now":
            outbox_n = sync.outbox_count()
            # ani-cli downloads (additive): the nav's downloads popover.
            downloads = downloader.downloads_payload()
            notice = (dict(streaming._session_notice) if streaming._session_notice["msg"]
                      and time.time() - streaming._session_notice["ts"] < 30 else None)
            vpn = settings.vpn_status()
            # Additive: banners swapped for their upscaled version (or back).
            art = upscale.art_payload()
            # Additive (TODO 61): the metadata pass's progress while it runs,
            # so the library note follows it without refetching the library.
            meta = ({"running": True, "pending": metadata._meta_status["pending"], "total": metadata._meta_status["total"],
                     "current": metadata._meta_status["current"], "phase": metadata._meta_status["phase"],
                     "matching": list(metadata._meta_status["matching"])}  # additive (TODO 222)
                    if metadata._meta_status["running"] else None)
            phone_now = phoneplay.now()
            # Additive (TODO 263): a paired device (the Android app) finds the
            # playing episode in its own library by its AniList slot.
            cur = None
            if self.remote_device is not None:
                with player._active_lock:
                    cur = next(iter(player._active), None)
            extra = (cur, peersync.now_extra(cur)) if cur else None
            # Additive (Decision 75): the lists' stamp and, while they are
            # read, how far — the page reloads itself when they arrive.
            lists = anilist.lists_status()
            # Additive (Decision 133): what each automatic download waits for.
            auto_dl = autodl.payload()
            # Additive (TODO 357): a notification click moves the open app window.
            go = notify.pending_route() if self.remote_device is None else None
            with player._active_lock:
                if not player._active:
                    payload = {"playing": False}
                    if phone_now:  # additive (Decision 71): an episode playing on the phone
                        payload["phone"] = phone_now
                    # Additive (TODO 24): a play click that produced nothing
                    # explains itself for a short window after the failure.
                    if player._session_error["error"] and time.time() - player._session_error["ts"] < 60:
                        payload["error"] = player._session_error["error"]
                        payload["error_id"] = player._session_error.get("seq", 0)
                    # Show-completion popup event (TODO 9, Decision 25):
                    # delivered until dismissed, then never again.
                    pending = progress.pending_completion_payload()
                    if pending:
                        payload["completed"] = pending
                    # Additive (TODO 10): a file finished, the next episode
                    # is online only — the hub asks before ani-cli fetches.
                    ask = player.next_prompt()
                    if ask:
                        payload["next_prompt"] = {**{k: ask.get(k) for k in ("id", "label", "show")},
                                                 # additive (D39): "online" or "aniskip"
                                                 "kind": ask.get("kind") or "online"}
                    if outbox_n:
                        # Quiet sync chip (TODO 14, Decision 3).
                        payload["outbox"] = outbox_n
                    if downloads:
                        payload["downloads"] = downloads
                    if notice:
                        payload["notice"] = notice
                    # Additive: the VPN chip follows the connection live.
                    payload["vpn"] = vpn
                    payload["auto_dl"] = auto_dl
                    if meta:
                        payload["meta"] = meta
                    if art:
                        payload["art"] = art
                    if lists:
                        payload["lists"] = lists
                    if peersync.stamp():  # additive (Decision 91): a sync changed this device
                        payload["synced"] = peersync.stamp()
                    if damage.stamp():  # additive (Decision 137): the damaged files changed
                        payload["damage"] = damage.stamp()
                    if go:
                        payload["go"] = go
                    self.send_json(payload)
                    return
                a = next(iter(player._active.values()))
                payload = {"playing": True, "show": a["show_title"], "label": a["label"],
                           "percent": a.get("percent") or 0, "episode_id": a["ep_id"],
                           "loading": player.is_loading(a), "vpn": vpn, "auto_dl": auto_dl}
                if meta:
                    payload["meta"] = meta
                if phone_now:
                    payload["phone"] = phone_now
                if extra and extra[0] == a["ep_id"]:
                    payload.update(extra[1])  # slot, cover, banner
                # Additive (TODO 10): where the next episode comes from.
                if a.get("next"):
                    payload["next"] = a["next"]
                # Additive (Decision 43): what the phone remote shows.
                for k in ("position", "duration", "paused", "volume", "tracks", "speed", "sub_delay",
                          "segments", "stop_after"):
                    if k in a:
                        payload[k] = a[k]
                if notice:
                    payload["notice"] = notice
                if outbox_n:
                    payload["outbox"] = outbox_n
                if downloads:
                    payload["downloads"] = downloads
                if art:
                    payload["art"] = art
                if go:
                    payload["go"] = go
                self.send_json(payload)
        elif route == "/api/autodl":
            self.send_json({"shows": autodl.payload()})
        elif route == "/api/downloads":
            self.send_json({"jobs": downloader.downloads_payload()})
        elif route == "/api/franchise":
            # The franchise page holding an entry (phase 4): every season,
            # movie and special, local and online episodes as one list.
            try:
                mid = int(qs.get("id", ["0"])[0])
            except ValueError:
                mid = 0
            if mid <= 0:
                self._bad("'id' must be a positive integer")
            else:
                # peek (additive, TODO 61): the page as stored, starting no
                # background work — a card's hover prefetch.
                peek = qs.get("peek", ["0"])[0] == "1"
                self.send_json(pages.franchise_view(mid, peek=peek))
        elif route == "/api/start":
            # Additive (Decision 152): how far an episode's start is, answered
            # the moment it is another step than the one the page knows.
            ep, had = qs.get("id", [""])[0], qs.get("step", [""])[0]
            end = time.monotonic() + 10
            while (step := player.start_step(ep)) == had and time.monotonic() < end:
                time.sleep(0.03)
            self.send_json({"step": step})
        elif route == "/api/recap":
            # Additive (TODO 133, Decision 85): before the first episode of a
            # season, whether to remind of the season before, and with what.
            ep = qs.get("id", [""])[0]
            if not ep:
                self._bad("'id' must be an episode id")
            else:
                self.send_json(recap.for_episode(ep))
        elif route == "/api/about":
            # The show page's About extras (TODO 172): genres, tags,
            # characters. Public AniList data, no login needed.
            try:
                mid = int(qs.get("id", ["0"])[0])
            except ValueError:
                mid = 0
            if mid <= 0:
                self._bad("'id' must be a positive integer")
                return
            try:
                with anilist.quick():
                    about = anilist.media_about(mid)
            except Exception as e:
                self.send_json({"error": anilist.friendly_error(e)}, 502)
                return
            if about is None:
                self.send_json({"error": "AniList has no such entry"}, 404)
            else:
                self.send_json(about)
        elif route.startswith(("/img/", "/epimg/", "/icons/", "/fonts/")) and not file_name(route):
            self.send_error(404)  # a Windows drive name (Decision 41)
        elif route.startswith("/img/"):
            self.send_art(config.POSTERS / file_name(route))
        elif route.startswith("/alpic/"):
            self.send_alpic(route[len("/alpic/"):])
        elif route == "/api/phone/video":
            # The phone player's file (Decision 71): by episode id, never a path.
            try:
                version = int((qs.get("v") or ["0"])[0])
            except ValueError:
                version = 0
            hit = phoneplay.file_of((qs.get("id") or [""])[0], version)
            if hit:
                self.send_video(hit[0])
            else:
                self.send_error(404)
        elif route == "/api/phone/filesub":
            # A subtitle file beside the phone player's file, as WebVTT (by episode id, never a path).
            try:
                text = phoneplay.file_subtitle((qs.get("id") or [""])[0], int((qs.get("v") or ["0"])[0]),
                                               int((qs.get("n") or ["0"])[0]))
            except ValueError:
                text = None
            except OSError as e:
                util.log("phone subtitles: %s" % e)
                text = None
            if text is None:
                self.send_error(404)
                return
            self.send_file_body(text.encode(), "text/vtt; charset=utf-8")
        elif route.startswith("/api/phone/relay/"):
            # An online episode for the phone, through the PC (Decision 71).
            u = (qs.get("u") or [""])[0]
            self.send_relay(route.rsplit("/", 1)[1], u)
        elif route.startswith("/api/phone/sub/"):
            parts = route.split("/")
            try:
                text = phoneplay.subtitle(parts[4], int(parts[5]))
            except (IndexError, ValueError, phoneplay.RelayRefused):
                self.send_error(404)
                return
            except (OSError, HTTPException) as e:
                util.log("phone subtitles: %s" % e)
                self.send_error(502)
                return
            self.send_file_body(text.encode(), "text/vtt; charset=utf-8")
        elif route in ("/hls.min.js", "/hls.light.min.js"):
            # Full hls.js build (Apache-2.0, web/vendor): includes alt-audio
            # controllers for split audio/video streams (ani-cli --audio-file).
            # /hls.light.min.js stays as an alias for any cached older page.
            self.send_file(WEB / "vendor" / "hls.min.js", "text/javascript; charset=utf-8", cache=True)
        elif route == "/api/phone/episodes":
            # The phone player's Episodes list: the same list as mpv's (player.episode_menu).
            ep = (qs.get("id") or [""])[0]
            try:
                eps = player.episode_menu(ep) if ep else []
            except Exception as e:
                util.log("phone episodes: %s" % e)
                eps = []
            self.send_json({"episodes": eps})
        elif route == "/api/phone/skips":
            try:
                dur = float((qs.get("d") or ["0"])[0])
                version = int((qs.get("v") or ["0"])[0])
                if not math.isfinite(dur):
                    raise ValueError(dur)
            except ValueError:
                self._bad("'d' must be a number and 'v' an integer")
                return
            try:
                segs = phoneplay.segments((qs.get("id") or [""])[0], dur, version)
            except Exception as e:
                util.log("phone skips: %s" % e)
                segs = []
            self.send_json({"segments": segs})
        elif route.startswith("/epimg/"):
            self.send_file(config.EPIMGS / file_name(route), "image/jpeg", cache=True, corp=True)
        elif route == "/api/remote":
            self.send_json(remote.payload())
        elif route == "/api/sync/facts":
            # The Android app asks for this PC's watching (Decision 91).
            self.send_json(peersync.facts_payload())
        elif route == "/api/sync/wait":
            # Additive (Decision 99): held until this PC changes something the
            # app should sync, or ~15 s pass. ?since=<mark from the last answer>.
            since = (qs.get("since") or [""])[0]
            self.send_json(peersync.wait_payload(since[:64]))
        elif route == "/api/backup/file":
            # Additive (Decision 134): the backup POST /api/backup just made, as a download.
            try:
                path, name = backup.download_file((qs.get("t") or [""])[0])
                self.send_download(path, name)
            except (backup.BackupError, OSError):
                self.send_error(404)
        elif route == "/api/peer":
            # Settings → PC in the Android app (Decision 91).
            self.send_json(peersync.status())
        elif route == "/api/peer/now":
            # Additive (TODO 263): the Android app's "playing on the PC" bar.
            self.send_json(peersync.pc_now())
        elif route == "/manifest.webmanifest":
            self.send_file_body(json.dumps(MANIFEST).encode(), "application/manifest+json")
        elif route == "/icon.svg":
            self.send_file(WEB / "icon.svg", "image/svg+xml", cache=True)
        elif route.startswith("/icons/") and route.endswith(".svg"):
            # One app icon per accent colour (TODO 139). Basename only, as for fonts.
            self.send_file(WEB / "icons" / file_name(route), "image/svg+xml", cache=True)
        elif route == "/sw.js":
            # Lets phones install the app (Decision 44); never cached, so an
            # update reaches the phone on its next visit.
            self.send_web("sw.js", "text/javascript")
        elif route in ("/icon-180.png", "/icon-192.png", "/icon-512.png"):
            self.send_file(WEB / route.lstrip("/"), "image/png", cache=True)
        elif route in ("/", "/index.html"):
            try:
                body = index_html()
            except OSError:
                self.send_error(404)
                return
            self.send_page_file(body, "text/html; charset=utf-8")
        elif route == "/style.css":
            self.send_web("style.css", "text/css")
        elif route == "/app.js":
            self.send_web("app.js", "text/javascript")
        elif route == "/api/fonts":
            # Additive (TODO 122, Decision 69): the fonts imported in Settings → Appearance.
            self.send_json({"fonts": fonts.all_fonts()})
        elif route == "/api/fonts/system":
            # Additive (TODO 122): the fonts installed on this PC, to add one with a click.
            self.send_json({"fonts": fonts.system_fonts()})
        elif route == "/api/subtitles":
            # Additive: list custom subtitles for one episode, an AniList entry, a folder show, or a slot.
            ep = (qs.get("ep") or [""])[0]
            slot = (qs.get("slot") or [""])[0]
            mid_s = (qs.get("media_id") or [""])[0]
            show_id = (qs.get("show_id") or [""])[0]
            if ep or slot:
                keys = ([slot] if slot else []) + (subtitles.slot_keys_for_episode(ep) if ep else [])
                items = subtitles.list_for_slots(keys)
            elif mid_s:
                try:
                    mid = int(mid_s)
                except ValueError:
                    self._bad("'media_id' must be an integer")
                    return
                items = subtitles.list_for_entry(mid)
            elif show_id:
                s = next((x for x in library.scan_library() if x["id"] == show_id), None)
                ep_ids = [e["id"] for e in library.eps_of(s)] if s else []
                items = subtitles.list_for_slots([subtitles.ep_slot(i) for i in ep_ids])
            else:
                self._bad("pass 'ep', 'slot', 'media_id' or 'show_id'")
                return
            self.send_json({"subtitles": items})
        elif route.startswith("/api/subtitles/") and route.endswith("/vtt"):
            sub_id = route[len("/api/subtitles/"):-len("/vtt")]
            if "/" in sub_id or not sub_id:
                self.send_error(404)
                return
            text = subtitles.vtt_text(sub_id)
            if text is None:
                self.send_error(404)
                return
            self.send_file_body(text.encode("utf-8"), "text/vtt; charset=utf-8")
        elif route.startswith("/user-fonts/"):
            p = fonts.font_path(os.path.basename(unquote(route)))
            if p:
                self.send_file(p, fonts.TYPES[p.suffix.lstrip(".").lower()], cache=True)
            else:
                self.send_error(404)
        elif route.startswith("/fonts/") and route.endswith(".woff2"):
            # TODO 60 (Decision 38): the UI fonts ship with the app, so it
            # looks the same offline. Basename only — no path walking.
            self.send_file(WEB / "fonts" / file_name(route), "font/woff2", cache=True)
        else:
            self.send_error(404)

    def send_download(self, path, name):
        """A file the browser saves instead of showing."""
        with open(path, "rb") as f:
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            shutil.copyfileobj(f, self.wfile, 1 << 20)

    def _backup_upload(self):
        """POST /api/backup/check: the chosen file as it is (JSON would need
        it whole in memory). Its type keeps other sites out as JSON's does:
        a page elsewhere can't send it without asking first."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = -1
        try:
            if system.ANDROID:
                raise backup.BackupError("Backups are on the PC.")
            self.send_json(backup.receive(self.rfile, length))
        except backup.BackupError as e:
            self.close_connection = True
            self.send_json({"error": str(e)}, 400)

    def _drain(self):
        """Read the body of a refused POST: Windows resets a connection that
        closes with unread data, and the client loses the refusal itself
        (TODO 74)."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return
        if 0 < length <= 1_000_000:
            self.rfile.read(length)

    def do_POST(self):
        self._guarded(self._do_post)

    def _do_post(self):
        if not self.check_local():
            self._drain()
            return
        # Media type parsed properly (TODO 22): a substring check let
        # "text/plain; note=application/json" through — the classic
        # cross-site "simple POST" trick.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        route = urlparse(self.path).path
        if route == "/api/backup/check" and ctype == "application/octet-stream":
            self._backup_upload()
            return
        if ctype != "application/json":
            self.send_json({"error": "expected application/json"}, 415)
            self._drain()
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self.send_json({"error": "invalid Content-Length"}, 400)
            return
        if length < 0:
            # rfile.read(-1) would block the handler thread until EOF.
            self.send_json({"error": "invalid Content-Length"}, 400)
            return
        # Fonts and subtitle batches travel as base64 (up to 16 MB / 24 MB raw).
        max_len = (34_000_000 if route in ("/api/subtitles/upload", "/api/subtitles/batch-stage")
                   else 22_000_000 if route == "/api/fonts/import"
                   else 16_000_000 if route == "/api/sync/apply" else 1_000_000)
        if length > max_len:
            self.send_json({"error": "request body too large"}, 413)
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}", parse_constant=_no_constant)
        except ValueError as e:  # JSONDecodeError, or NaN/Infinity
            # Structured 400 (TODO 22): malformed JSON used to become an
            # empty body, whose empty episode id was written into the DB.
            self.send_json({"error": f"invalid JSON body: {e}"}, 400)
            return
        if not isinstance(body, dict):
            self.send_json({"error": "request body must be a JSON object"}, 400)
            return
        self._post(route, body)
        # A change worth handing to the paired PC soon (Decision 91).
        if route in SYNC_SOON or route == "/api/phone/progress" and (body.get("stop") or body.get("ended")):
            peersync.soon()

    def _post(self, route, body):
        if route == "/api/play":
            if "slot" in body and "id" not in body:
                # Additive (TODO 263): the Android app starts an episode here by its AniList slot.
                force_online = True if body.get("mode") in anicli.STREAM_MODES else (
                    True if body.get("source") == "online" else (False if body.get("source") == "local" else None))
                eid = peersync.episode_for_slot(body["slot"], online=force_online)
                if not eid:
                    self._bad("'slot' must look like \"<AniList id>:<episode>\"")
                    return
                body = {**body, "id": eid}
                # Additive: the PC asks its own VPN questions first, as its page does (TODO 274).
                vpn_ok = body.get("vpn_ok")  # the app's "Continue anyway"
                skp = body.get("aniskip") is None and player.aniskip_question(eid)
                if vpn_ok is not True and eid.startswith("stream:") and not settings.site_ok():
                    self.send_json({"ask": "vpn", "aniskip": skp, "vpn": settings.vpn_status(),
                                    "error": "No VPN on the PC. Turn one on there, then try again."})
                    return
                if skp:
                    self.send_json({"ask": "aniskip", "vpn": settings.vpn_status(),
                                    "error": "No VPN on the PC, so AniSkip would see its IP address."})
                    return
            if self._fields(body, strings=("id",), opt_ints=("version",)):
                mode = body.get("mode")
                start = body.get("from_start", False)  # additive: the episode menu's "Play from the start"
                rw = body.get("rewatch", False)  # additive: start a rewatch run with this play
                # additive: the user's answer to AniSkip without a VPN (Decision 39)
                aniskip_ok = body.get("aniskip")
                accent = body.get("accent")  # additive: the show's colour, for mpv's controls (Decision 52)
                if not isinstance(start, bool):
                    self._bad("'from_start' must be a boolean")
                elif not isinstance(rw, bool):
                    self._bad("'rewatch' must be a boolean")
                elif aniskip_ok is not None and not isinstance(aniskip_ok, bool):
                    self._bad("'aniskip' must be a boolean")
                elif mode is not None and mode not in anicli.STREAM_MODES:
                    self._bad("'mode' must be one of: %s" % ", ".join(anicli.STREAM_MODES))
                elif mode and body["id"].startswith("stream:"):
                    if rw:
                        progress.rewatch_start_for_episode(body["id"])
                        peersync.soon()
                        start = True
                    if aniskip_ok is not None:
                        player.answer_aniskip(body["id"], aniskip_ok)
                    # An online episode in the other language ("Play dubbed").
                    player.dismiss_next_prompt()
                    player.remember_accent(body["id"], accent)
                    self.send_json(streaming.start_stream(body["id"], mode, from_start=start))
                else:
                    if rw:
                        progress.rewatch_start_for_episode(body["id"])
                        peersync.soon()
                        start = True
                    if aniskip_ok is not None:
                        player.answer_aniskip(body["id"], aniskip_ok)
                    player.remember_accent(body["id"], accent)
                    self.send_json(player.start_play(body["id"], body.get("version", 0), from_start=start))
        elif route == "/api/recap":
            # Additive (Decision 85): the popup was answered for this season.
            if self._fields(body, ints=("media_id",)):
                recap.mark_done(body["media_id"])
                self.send_json({"ok": True})
        elif route == "/api/prepare":
            # Additive: Home's Continue banner gets its online episode ready;
            # `point`: the episode the mouse rests on (Decision 140).
            if self._fields(body, strings=("id",)):
                streaming.prepare_page(body["id"], point=body.get("point") is True)
                self.send_json({"ok": True})
        elif route == "/api/settings":
            # TODO 15: automation toggles + tour dismissal (Decision 5).
            # Only known boolean keys; everything else is a structured 400.
            keys = ("auto_progress_sync", "auto_add_watch", "auto_catch_up", "peer_bg_sync", "anilist_watched", "vpn_icon", "vpn_warn", "aniskip", "aniskip_vpn_warn", "aniskip_asked", "tour_done", "play_tip_done",
                    "upscale_banners", "hide_spoilers", "update_check", "update_vpn_only", "update_asked", "measure_lengths", "remember_tracks", "mpv_marks", "mpv_sub_sdh", "prepare_online", "phone_play_both",
                    "keep_running", "start_at_login", "recap_ask", "discord_status",
                    "notify_enabled", "notify_airing", "notify_downloads", "notify_updates")
            # ani-cli bridge preferences: closed vocabularies.
            custom_sub = ("mpv_sub_size", "mpv_sub_color", "mpv_sub_outline_color", "mpv_sub_font")
            choices = {"stream_quality": anicli.STREAM_QUALITIES, "stream_mode": anicli.STREAM_MODES,
                       "stream_mode_switch": settings.STREAM_MODE_SWITCH,
                       "notify_airing_lists": settings.NOTIFY_AIRING_LISTS,
                       "notify_airing_delay": settings.NOTIFY_AIRING_DELAYS,
                       "skip_op": settings.SKIP_MODES, "skip_ed": settings.SKIP_MODES,
                       **{key: settings.MPV_MODES for key in settings.MPV_OPTIONS},
                       "mpv_look": tuple(settings.PLAYER_LOOKS),
                       **{key: allowed for key, (_, allowed) in settings.MPV_CHOICES.items() if key not in custom_sub},
                       "upscale_style": tuple(upscale.STYLES), "update_channel": update.CHANNELS,
                       "recap_after": recap.AFTER_CHOICES}
            for key in keys:
                if key in body and not isinstance(body[key], bool):
                    self._bad("'%s' must be a boolean" % key)
                    return
            # PC-only lifecycle, security, update, worker, and mpv settings stay on the PC (Decision 51).
            if self.remote_device is not None and any(k in REMOTE_BLOCKED_SETTINGS for k in body):
                self._bad("This can only be changed on the PC.")
                return
            for key, allowed in choices.items():
                if key in body and body[key] not in allowed:
                    self._bad("'%s' must be one of: %s" % (key, ", ".join(allowed)))
                    return
            if not any(key in body for key in (*keys, *choices, "mpv_keys", "mpv_keys2", *custom_sub, "whats_new_seen")):
                self._bad("nothing to change — send one of: %s" % ", ".join((*keys, *choices, "mpv_keys", "mpv_keys2", *custom_sub, "whats_new_seen")))
                return
            if "whats_new_seen" in body:
                v = body["whats_new_seen"]
                if not (v is True or (isinstance(v, int) and not isinstance(v, bool) and v >= 0)):
                    self._bad("'whats_new_seen' must be true or a non-negative integer")
                    return
            if "mpv_keys" in body or "mpv_keys2" in body:
                # Settings → mpv → Keys: the whole set of moved keys (first, and second: TODO 296).
                try:
                    settings.set_player_keys(body["mpv_keys"] if "mpv_keys" in body else settings.key_overrides(),
                                             body.get("mpv_keys2"))
                except ValueError as e:
                    self._bad(str(e))
                    return
            if "mpv_sub_font" in body and not (
                isinstance(body["mpv_sub_font"], str)
                and (body["mpv_sub_font"] in settings.SUB_FONTS or (body["mpv_sub_font"].startswith("u:") and fonts.sub_font_info(body["mpv_sub_font"][2:])))
            ):
                self._bad("unknown subtitle font '%s'" % body["mpv_sub_font"])
                return
            if "mpv_sub_size" in body and not settings._valid_sub_size(body["mpv_sub_size"]):
                self._bad(f"'mpv_sub_size' must be a preset or {settings.SUB_SIZE_MIN}-{settings.SUB_SIZE_MAX}")
                return
            for ckey in ("mpv_sub_color", "mpv_sub_outline_color"):
                if ckey in body and not settings._valid_sub_color(ckey, body[ckey]):
                    self._bad(f"'{ckey}' must be a preset or #rrggbb")
                    return
            if "mpv_sub_font" in body:
                settings.set_sub_font(body["mpv_sub_font"])
            if "mpv_sub_size" in body:
                settings.set_sub_size(body["mpv_sub_size"])
            for ckey in ("mpv_sub_color", "mpv_sub_outline_color"):
                if ckey in body:
                    settings.set_sub_color(ckey, body[ckey])
            prev_notify_enabled = settings.automation_enabled("notify_enabled")
            for key in choices:
                if key in body:
                    settings.set_setting(key, body[key])
            if any(k in body for k in ("mpv_sub_easy_read", "mpv_sub_er_anchors", "mpv_sub_er_dim", "mpv_sub_er_font", "mpv_sub_er_tracking", "mpv_sub_er_contrast")):
                player.sync_easy_read()
            if "mpv_sharp" in body:
                player.sync_sharp()
            if "upscale_style" in body:
                upscale.style_changed()
            for key in keys:
                if key not in body:
                    continue
                if key in ("tour_done", "play_tip_done", "update_asked", "aniskip_asked"):
                    settings.set_setting(key, "1" if body[key] else "0")
                    if key == "tour_done" and body[key] and whats_new.raw_seen() is None:
                        whats_new.mark_seen(fresh=True)
                elif key == "upscale_banners":
                    try:
                        settings.set_upscale(body[key])
                    except ValueError as e:
                        self._bad(str(e))
                        return
                elif key in ("keep_running", "start_at_login"):
                    try:
                        settings.set_background(key, body[key])
                    except ValueError as e:
                        self._bad(str(e))
                        return
                else:
                    settings.set_automation(key, body[key])
                    if key == "aniskip":
                        settings.set_setting("aniskip_asked", "1")  # switched by hand: no offer after that
                    if key == "measure_lengths" and body[key]:
                        lengths.turned_on()
                    elif key == "auto_catch_up" and body[key]:
                        try:
                            sync.auto_catch_up()
                        except Exception as e:
                            util.log("auto catch-up on toggle failed: %s" % e)
                    elif key == "peer_bg_sync":
                        peersync.refresh_bg_schedule()
                    elif key == "discord_status":
                        discord.refresh()
            if "whats_new_seen" in body:
                v = body["whats_new_seen"]
                whats_new.mark_seen(None if v is True else v)
            notify_keys = [k for k in body if k.startswith("notify_")]
            if notify_keys:
                notify.on_settings_changed(notify_keys, prev_enabled=prev_notify_enabled)
            self.send_json(self._settings_response(ok=True))
        elif route == "/api/autodl":  # new episodes download by themselves (Decision 133)
            if not self._fields(body, ints=("media_id",)):
                return
            if not isinstance(body.get("on"), bool) or body["media_id"] <= 0:
                self._bad("'on' must be a boolean and 'media_id' a positive integer")
                return
            r = autodl.switch(body["media_id"], body["on"])
            self.send_json({**r, "shows": autodl.payload()}, 400 if r.get("error") else 200)
        elif route == "/api/notify/test":
            r = notify.send_test()
            self.send_json(r, 200 if r.get("ok") else 400)
        elif route == "/api/notify/pref":
            if not self._fields(body, ints=("media_id",)):
                return
            mode = body.get("mode")
            try:
                saved = notify.set_pref(body["media_id"], mode)
            except ValueError as e:
                self._bad(str(e))
                return
            self.send_json({"ok": True, "media_id": body["media_id"], "mode": saved, "prefs": notify.all_prefs()})
        elif route == "/api/notify/open":  # AnimeHub.exe, for a window that is open already (TODO 357)
            if not self._fields(body, strings=("route",)):
                return
            self.send_json(notify.show_route(body["route"]))
        elif route == "/api/notify/action":
            if not self._fields(body, strings=("token",)):
                return
            r = notify.consume_action(body["token"])
            self.send_json(r, 200 if not (isinstance(r, dict) and r.get("error")) else 400)
        elif route in ("/api/subtitles/profile", "/api/player/profile"):
            # Built-in presets + user-saved profiles: the subtitle look (TODO 290)
            # and Settings → Player (TODO 296).
            try:
                (settings.SUB_PROFILES if route == "/api/subtitles/profile" else settings.PLAYER_PROFILES).run(body)
            except ValueError as e:
                self._bad(str(e))
                return
            if route == "/api/subtitles/profile" and body.get("op") in ("apply", "reset"):
                player.sync_easy_read()
            self.send_json(self._settings_response(ok=True))
        elif route == "/api/phone/play":
            # The phone plays a file itself (Decision 71).
            if self._fields(body, strings=("id",), opt_ints=("version",)):
                start = body.get("from_start", False)
                rw = body.get("rewatch", False)
                if not isinstance(start, bool):
                    self._bad("'from_start' must be a boolean")
                    return
                if not isinstance(rw, bool):
                    self._bad("'rewatch' must be a boolean")
                    return
                mode, aniskip_ok = body.get("mode"), body.get("aniskip")
                if mode is not None and mode not in anicli.STREAM_MODES:
                    self._bad("'mode' must be one of: %s" % ", ".join(anicli.STREAM_MODES))
                    return
                if aniskip_ok is not None:
                    if not isinstance(aniskip_ok, bool):
                        self._bad("'aniskip' must be a boolean")
                        return
                    player.answer_aniskip(body["id"], aniskip_ok)
                at, switch = body.get("at"), body.get("switch", False)  # additive: a Sub/Dub switch
                if at is not None and (isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 <= at < math.inf):
                    self._bad("'at' must be a number ≥ 0")
                    return
                if not isinstance(switch, bool):
                    self._bad("'switch' must be a boolean")
                    return
                if rw:
                    progress.rewatch_start_for_episode(body["id"])
                    peersync.soon()
                    start = True
                if body["id"].startswith("stream:"):
                    r = phoneplay.start_online(body["id"], mode, from_start=start, at=at, switch=switch)
                else:
                    r = phoneplay.start(body["id"], body.get("version", 0), from_start=start, at=at)
                self.send_json(r, 404 if r.get("error") else 200)
        elif route == "/api/phone/progress":
            ep, pos, dur = body.get("id"), body.get("position"), body.get("duration")
            nums = all(isinstance(x, (int, float)) and not isinstance(x, bool) and 0 <= x < math.inf for x in (pos, dur))
            flags = all(isinstance(body.get(k, False), bool) for k in ("ended", "stop"))
            if not isinstance(ep, str) or not ep or not nums or not flags:
                self._bad("needs 'id', 'position' and 'duration' (numbers ≥ 0); 'ended' and 'stop' are booleans")
                return
            self.send_json(phoneplay.report(ep, float(pos), float(dur), body.get("ended", False), body.get("stop", False)))
        elif route == "/api/control":
            # The phone remote's buttons (Decision 43).
            if not isinstance(body.get("action"), str):
                self._bad("'action' must be a string")
                return
            r = player.control(body["action"], body.get("value"))
            self.send_json(r, 400 if r.get("error") and r["error"] != "nothing is playing" else 200)
        elif route == "/api/sync/apply":
            # The Android app's merge for this PC (Decision 91).
            bad = peersync.check_apply(body)
            if bad:
                self._bad(bad)
                return
            self.send_json(peersync.apply_payload(body))
        elif route == "/api/peer":
            # Settings → PC in the Android app: {op: "pair", address, code, take} / "now" / "forget" / "sync".
            # take (additive, Decision 98): "combine" (default), "pc", "phone", "new", or "none" (PC controls only).
            op = body.get("op")
            try:
                if op == "pair":
                    self.send_json(peersync.pair(body.get("address"), body.get("code"), body.get("take") or "combine"))
                elif op == "now":
                    peersync.sync_once()
                    self.send_json(peersync.status())
                elif op == "soon":
                    peersync.away(False)
                    peersync.soon(0)
                    self.send_json(peersync.status())
                elif op == "away":
                    # Additive (Decision 99): the page went to the back; stop waiting on the PC.
                    peersync.away(True)
                    self.send_json({"ok": True})
                elif op == "forget":
                    peersync.forget()
                    self.send_json(peersync.status())
                elif op == "sync":
                    # Additive (Decision 98 amended): pause or resume data sync without unpairing.
                    if not isinstance(body.get("on"), bool):
                        self._bad("'on' must be a boolean")
                        return
                    self.send_json(peersync.set_sync(body["on"], body.get("take") or "combine"))
                elif op == "play":
                    # Additive (TODO 263): Play on the PC from the app.
                    if not isinstance(body.get("id"), str) or not isinstance(body.get("from_start", False), bool) \
                            or not isinstance(body.get("rewatch", False), bool) \
                            or body.get("mode") not in (None, *anicli.STREAM_MODES) \
                            or any(body.get(k) not in (None, True, False) for k in ("vpn_ok", "aniskip")):
                        self._bad("'id' must be a string, 'from_start', 'rewatch', 'vpn_ok' and 'aniskip' booleans, 'mode' one of: %s"
                                  % ", ".join(anicli.STREAM_MODES))
                        return
                    # vpn_ok / aniskip (additive, TODO 274): the answers to the PC's VPN questions.
                    r = peersync.pc_play(body["id"], body.get("from_start", False), body.get("mode"),
                                         vpn_ok=body.get("vpn_ok"), aniskip=body.get("aniskip"),
                                         rewatch=body.get("rewatch", False))
                    self.send_json(r, 400 if r.get("error") else 200)
                elif op == "control":
                    # Additive (TODO 263): the app's remote for the PC hands a button on.
                    if not isinstance(body.get("action"), str):
                        self._bad("'action' must be a string")
                        return
                    r = peersync.pc_control(body["action"], body.get("value"))
                    self.send_json(r, 400 if r.get("error") and r["error"] != "nothing is playing" else 200)
                elif op == "download":
                    # Additive (TODO 250): queue downloads on the paired PC from the app.
                    mid = body.get("media_id")
                    eps = body.get("episodes")
                    vpn_ok = body.get("vpn_ok")
                    if not (isinstance(mid, int) and not isinstance(mid, bool) and mid > 0) \
                            or not (isinstance(eps, list) and eps and all(isinstance(e, str) and e for e in eps)) \
                            or not (vpn_ok is None or isinstance(vpn_ok, bool)):
                        self._bad("'media_id' must be a positive integer, 'episodes' a non-empty list of strings, and 'vpn_ok' a boolean")
                        return
                    r = peersync.pc_download(mid, eps, vpn_ok=vpn_ok)
                    self.send_json(r, 400 if r.get("error") else 200)
                elif op == "download_cancel":
                    # Additive (TODO 250/249): cancel one or many downloads on the paired PC.
                    if "ids" in body:
                        jids = body.get("ids")
                        if not isinstance(jids, list) or not jids or not all(isinstance(x, int) and not isinstance(x, bool) for x in jids):
                            self._bad("'ids' must be a non-empty list of integers")
                            return
                        r = peersync.pc_download_cancel_many(jids)
                    else:
                        jid = body.get("id")
                        if not (isinstance(jid, int) and not isinstance(jid, bool)):
                            self._bad("'id' must be an integer")
                            return
                        r = peersync.pc_download_cancel(jid)
                    self.send_json(r, 400 if r.get("error") else 200)
                elif op == "download_clear":
                    # Additive (TODO 250): clear finished downloads on the paired PC.
                    r = peersync.pc_download_clear()
                    self.send_json(r, 400 if r.get("error") else 200)
                else:
                    self._bad("'op' is one of: pair, now, soon, away, forget, sync, control, play, download, download_cancel, download_clear")
            except peersync.SyncError as e:
                self.send_json({**peersync.status(), "error": str(e)}, 400)
        elif route == "/api/remote":
            # Settings → Phone remote: {on}, {new_code: true} or {remove: id}.
            if "on" in body:
                if not isinstance(body["on"], bool):
                    self._bad("'on' must be a boolean")
                    return
                remote.set_enabled(body["on"], RemoteHandler)
            elif body.get("new_code") is True:
                if not remote.enabled():
                    self._bad("switch the phone remote on first")
                    return
                remote.new_code()
                firewall.forget()  # a fresh code looks at the firewall again (TODO 258)
            elif body.get("firewall_allow") is True:
                # Windows: open the port for phones, one UAC prompt (TODO 258).
                if not remote.enabled():
                    self._bad("switch the phone remote on first")
                    return
                problem = firewall.allow(config.REMOTE_PORT)
                if problem:
                    self.send_json({"ok": False, **remote.payload(), "firewall_error": problem})
                    return
            elif "remove" in body:
                if not isinstance(body["remove"], int) or isinstance(body["remove"], bool):
                    self._bad("'remove' must be a phone's id")
                    return
                remote.remove(body["remove"])
            else:
                self._bad("send one of: on, new_code, firewall_allow, remove")
                return
            self.send_json({"ok": True, **remote.payload()})
        elif route == "/api/watched":
            if self._fields(body, strings=("id",), bools=("watched",)):
                progress.set_watched(body["id"], body["watched"])
                self.send_json({"ok": True})
        elif route == "/api/bulk-watched":
            # TODO 6 (Decision 27): one mark for a season or whole show —
            # bookkeeping, not playback; the Decision 27 sync rides the
            # outbox afterwards.
            if self._fields(body, strings=("show_id",), bools=("watched",)):
                season = body.get("season")
                if season is not None and (isinstance(season, bool)
                                           or not isinstance(season, int)
                                           or season < 0):
                    self._bad("'season' must be a non-negative integer or null")
                    return
                ids = body.get("ids")
                if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)):
                    self._bad("'ids' must be a list of episode ids")
                    return
                r = progress.bulk_watched(body["show_id"], season, body["watched"], ids)
                self.send_json(r, 200 if r.get("ok") else 404)
        elif route == "/api/entry-watched":
            # The franchise page's marks: one entry's episodes (all, or the
            # listed numbers), file and online alike.
            if self._fields(body, ints=("media_id",), bools=("watched",)):
                nums = body.get("numbers")
                if not body.get("media_id") or body["media_id"] < 0:
                    self._bad("'media_id' must be a positive integer")
                elif nums is not None and (not isinstance(nums, list) or not all(
                        isinstance(n, (int, float)) and not isinstance(n, bool) for n in nums)):
                    self._bad("'numbers' must be a list of episode numbers")
                else:
                    self.send_json(pages.entry_watched(body["media_id"], body["watched"], nums))
        elif route == "/api/rewatch":
            # Active rewatch runs (Decision 18.3): start, restore (Undo), or end.
            if self._fields(body, strings=("ref",), bools=("active",)):
                ref = body["ref"]
                if not progress.REWATCH_REF_RE.match(ref):
                    self._bad("'ref' must be \"aid:<AniList id>\" or \"sid:<show id>\"")
                    return
                restore = body.get("restore")
                if restore is not None:
                    if not (isinstance(restore, dict) and isinstance(restore.get("started_at"), str)
                            and isinstance(restore.get("done"), list)):
                        self._bad("'restore' must be {started_at, done}")
                        return
                if body["active"]:
                    rw = progress.rewatch_start(ref, restore=restore)
                    self.send_json({"ok": True, "ref": ref, "rewatch": rw})
                else:
                    prev = progress.rewatch_end(ref)
                    self.send_json({"ok": True, "ref": ref, "rewatch": None, "prev": prev})
        elif route == "/api/reset":
            if self._fields(body, strings=("id",)):
                progress.reset_progress(body["id"])
                self.send_json({"ok": True})
        elif route == "/api/open":
            if self._fields(body, strings=("url",)):
                try:
                    open_in_browser(body["url"])
                    self.send_json({"ok": True})
                except Exception as e:
                    self.send_json({"error": str(e)}, 400)
        elif route == "/api/open-folder":
            if self._fields(body, strings=("show_id",)):
                try:
                    open_show_folder(body["show_id"])
                    self.send_json({"ok": True})
                except Exception as e:
                    self.send_json({"error": str(e)}, 400)
        elif route == "/api/delete-files":
            ids = body.get("episode_ids")
            dry = body.get("dry_run", False)
            if not isinstance(ids, list) or not ids or not all(isinstance(x, str) and x for x in ids):
                self._bad("'episode_ids' must be a non-empty list of episode id strings")
            elif not isinstance(dry, bool):
                self._bad("'dry_run' must be a boolean")
            else:
                res = library.delete_episode_files(ids, dry_run=dry)
                self.send_json(res, 200 if res.get("ok") else 400)
        elif route == "/api/damage":
            # Additive (Decision 137): damaged files, replaced only by the same version.
            paths, op, mode = body.get("paths"), body.get("op"), body.get("mode")
            if op not in ("fix", "hide", "show", "other"):
                self._bad("'op' must be one of: fix, hide, show, other")
            elif not isinstance(paths, list) or not paths or not all(isinstance(x, str) and x for x in paths):
                self._bad("'paths' must be a non-empty list of library paths")
            elif mode is not None and mode not in damage.MODES:
                self._bad("'mode' must be \"sub\" or \"dub\"")
            else:
                res = damage.fix(paths, mode) if op == "fix" else damage.answer(paths, op)
                self.send_json(res, 200 if res.get("ok") else 400)
        elif route == "/api/adopt-root":
            res = settings.adopt_root()
            self.send_json(res, 200 if res.get("ok") else 400)
        elif route == "/api/browse/mkdir":
            # Create a folder inside the browsed directory (Tour + Settings picker).
            if self._fields(body, strings=("parent",)):
                if not isinstance(body.get("name"), str):
                    self._bad("'name' must be a string")
                    return
                try:
                    self.send_json(settings.make_dir(body["parent"], body["name"]))
                except ValueError as e:
                    self._bad(str(e))
        elif route == "/api/library-root":
            # Decision 32: choose the library folder from the UI; adopt is
            # the user's confirmed switch away from an indexed root (23.7).
            if self._fields(body, strings=("path",)):
                if "adopt" in body and not isinstance(body["adopt"], bool):
                    self._bad("'adopt' must be a boolean")
                    return
                try:
                    self.send_json(settings.set_library_root(body["path"], body.get("adopt", False)))
                except ValueError as e:
                    self._bad(str(e))
        elif route == "/api/library-extra":
            # Decision 42: {"path": …} adds an extra folder, {"remove": id} drops one.
            try:
                if isinstance(body.get("path"), str):
                    self.send_json(settings.add_library_extra(body["path"]))
                elif isinstance(body.get("remove"), int) and not isinstance(body["remove"], bool):
                    self.send_json(settings.remove_library_extra(body["remove"]))
                else:
                    self._bad("send 'path' (a folder) or 'remove' (an extra folder's id)")
            except ValueError as e:
                self._bad(str(e))
        elif route == "/api/match":
            if self._fields(body, strings=("show_id",)):
                aid = body.get("anilist_id")
                if aid is not None and (isinstance(aid, bool) or not isinstance(aid, int)):
                    self._bad("'anilist_id' must be an integer")
                elif "query" in body and (not isinstance(body["query"], str) or not body["query"].strip()):
                    self._bad("'query' must be a non-empty string")
                else:
                    self.send_json(metadata.set_match(body["show_id"], aid, body["query"].strip() if "query" in body else None))
        elif route == "/api/season-match":
            # One season of a folder → a chosen entry ("wrong entry?"),
            # none: true = no entry, neither = back to the automatic mapping.
            if self._fields(body, strings=("show_id", "season")):
                aid = body.get("anilist_id")
                if aid is not None and (isinstance(aid, bool) or not isinstance(aid, int)):
                    self._bad("'anilist_id' must be an integer")
                else:
                    self.send_json(mapping.set_season_pin(body["show_id"], body["season"], aid,
                                                  none=body.get("none") is True))
        elif route == "/api/episode-numbers":
            # Needs a look: the user's numbers for files their names give none
            # for ({episode id: number}; sending the shown ones confirms them).
            if self._fields(body, strings=("show_id",)):
                nums = body.get("numbers")
                if not isinstance(nums, dict) or not nums or not all(
                        isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 9999 for v in nums.values()):
                    self._bad("'numbers' must map episode ids to numbers 0–9999")
                else:
                    res = library.set_episode_numbers(body["show_id"], nums)
                    self.send_json(res, 200 if res.get("ok") else 400)
        elif route == "/api/anicli-get":
            self.send_json(anicli.fetch_anicli())
        elif route == "/api/anicli-check":
            self.send_json(anicli.check_update())
        elif route == "/api/anicli-upgrade":
            self.send_json(anicli.upgrade_start())
        elif route == "/api/tools-install":
            groups = body.get("groups")
            r = tools.install([g for g in groups if isinstance(g, str)] if isinstance(groups, list) else None)
            self.send_json(r, 400 if r.get("error") else 200)
        elif route == "/api/update-check":
            r = update.check()
            if r.get("ok") and anicli.anicli_path():
                a = anicli.check_update()
                if a.get("ok"):
                    r["anicli"] = a.get("found")
            self.send_json(r)
        elif route == "/api/update-install":
            self.send_json(update.install())
        elif route == "/api/update-restart":
            r = update.restart(restart_busy())
            self.send_json(r, 400 if r.get("error") else 200)
            if r.get("ok"):
                threading.Thread(target=stop_serving, daemon=True).start()
        elif route in ("/api/backup", "/api/backup/restore", "/api/backup/undo", "/api/backup/auto", "/api/backup/look"):
            # Additive (Decision 134): {look} → a download token / {token, look} / {} → what Undo brings back /
            # {dir: folder or null} / {look}.
            try:
                if system.ANDROID:
                    raise backup.BackupError("Backups are on the PC.")
                if route == "/api/backup":
                    self.send_json(backup.download(body.get("look")))
                elif route == "/api/backup/undo":
                    self.send_json(backup.undo_check())
                elif route == "/api/backup/look":
                    backup.set_look(body.get("look"))
                    self.send_json({"ok": True})
                elif route == "/api/backup/auto":
                    if body.get("dir") is not None and not isinstance(body["dir"], str):
                        raise backup.BackupError("'dir' must be a folder or null")
                    backup.set_auto(body.get("dir"))
                    self.send_json({"ok": True, "backup": backup.payload()})
                else:
                    r = backup.restore(body.get("token"), body.get("look"), playing())
                    self.send_json(r)
                    threading.Thread(target=anilist.background_work(metadata.refresh_meta), daemon=True).start()
            except ValueError as e:  # BackupError, or a folder that isn't one
                self.send_json({"error": str(e)}, 400)
        elif route == "/api/playlists":
            # Additive (Decision 64): one route, {op: create/rename/delete/add/remove/move}.
            try:
                self.send_json(playlists.apply(body))
            except playlists.PlaylistError as e:
                self.send_json({"error": str(e)}, 400)
        elif route in ("/api/fonts/import", "/api/fonts/add", "/api/fonts/delete"):
            # Additive (TODO 122, Decision 69): {name, data (base64)} / {family} / {id}.
            try:
                if route == "/api/fonts/import":
                    self.send_json({"ok": True, "font": fonts.import_font(body.get("name"), body.get("data")), "fonts": fonts.all_fonts()})
                elif route == "/api/fonts/add":
                    self.send_json({"ok": True, "font": fonts.add_system_font(body.get("family")), "fonts": fonts.all_fonts()})
                else:
                    fonts.delete_font(body.get("id"))
                    self.send_json({"ok": True, "fonts": fonts.all_fonts()})
            except fonts.FontError as e:
                self.send_json({"error": str(e)}, 400)
        elif route == "/api/subtitles/upload":
            try:
                slot = body.get("slot")
                if not slot:
                    ep_id = body.get("ep_id")
                    mid = body.get("media_id")
                    num = body.get("number")
                    if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0 and num is not None and not isinstance(num, bool):
                        slot = subtitles.aid_slot(mid, num)
                    elif isinstance(ep_id, str) and ep_id:
                        slot = subtitles.primary_slot_for_episode(ep_id)
                sub = subtitles.import_base64(slot, body.get("name"), body.get("data"),
                                              label=body.get("label"), lang=body.get("lang"))
                player.attach_live_sub(slot, sub)
                self.send_json({"ok": True, "subtitle": sub, "subtitles": subtitles.list_for_slots([slot])})
            except subtitles.SubtitleError as e:
                self.send_json({"error": str(e)}, 400)
        elif route == "/api/subtitles/batch-stage":
            try:
                nums = body.get("numbers")
                valid = [n for n in nums if isinstance(n, (int, float)) and not isinstance(n, bool)] if isinstance(nums, list) else None
                self.send_json(subtitles.stage_batch(body.get("files"), valid))
            except subtitles.SubtitleError as e:
                self.send_json({"error": str(e)}, 400)
        elif route == "/api/subtitles/batch-commit":
            try:
                added = subtitles.commit_batch(body.get("token"), body.get("picks"))
                for sub in added:
                    player.attach_live_sub(sub["slot"], sub)
                self.send_json({"ok": True, "added": added, "count": len(added)})
            except subtitles.SubtitleError as e:
                self.send_json({"error": str(e)}, 400)
        elif route == "/api/subtitles/update":
            if self.remote_device is not None and body.get("label") is not None:
                self.send_json({"error": "Only subtitle timing can be changed from a phone."}, 403)
                return
            try:
                lbl = None if self.remote_device is not None else body.get("label")
                sub = subtitles.update_subtitle(body.get("id"), label=lbl, delay=body.get("delay"))
                self.send_json({"ok": True, "subtitle": sub})
            except subtitles.SubtitleError as e:
                self.send_json({"error": str(e)}, 400)
        elif route == "/api/subtitles/remove":
            try:
                sub_id = body.get("id")
                ids = body.get("ids")
                mid = body.get("media_id")
                ep_id = body.get("ep_id")
                slot = body.get("slot")
                show_id = body.get("show_id")
                if isinstance(sub_id, str) and sub_id:
                    removed, undo = subtitles.remove_ids([sub_id])
                elif isinstance(ids, list):
                    removed, undo = subtitles.remove_ids(ids)
                elif isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
                    removed, undo = subtitles.remove_for_entry(mid)
                elif (isinstance(ep_id, str) and ep_id) or (isinstance(slot, str) and slot):
                    keys = ([slot] if isinstance(slot, str) and slot else []) + (subtitles.slot_keys_for_episode(ep_id) if isinstance(ep_id, str) and ep_id else [])
                    removed, undo = subtitles.remove_for_slots(keys)
                elif isinstance(show_id, str) and show_id:
                    s = next((x for x in library.scan_library() if x["id"] == show_id), None)
                    ep_ids = [e["id"] for e in library.eps_of(s)] if s else []
                    removed, undo = subtitles.remove_for_slots([subtitles.ep_slot(i) for i in ep_ids])
                else:
                    self._bad("pass 'id', 'ids', 'ep_id', 'slot', 'media_id' or 'show_id'")
                    return
                player.remove_live_subs(removed)
                self.send_json({"ok": True, "count": len(removed), "undo_token": undo})
            except subtitles.SubtitleError as e:
                self.send_json({"error": str(e)}, 400)
        elif route == "/api/subtitles/undo":
            try:
                restored = subtitles.undo_remove(body.get("token"))
                for sub in restored:
                    player.attach_live_sub(sub["slot"], sub)
                self.send_json({"ok": True, "restored": restored, "count": len(restored)})
            except subtitles.SubtitleError as e:
                self.send_json({"error": str(e)}, 400)
        elif route == "/api/keep-local":
            # TODO 12c: "Not on AniList — keep local" (keep: false undoes it).
            if self._fields(body, strings=("show_id",)):
                if "keep" in body and not isinstance(body["keep"], bool):
                    self._bad("'keep' must be a boolean")
                else:
                    res = metadata.set_kept_local(body["show_id"], body.get("keep", True))
                    self.send_json(res, 200 if res.get("ok") else 400)
        elif route == "/api/termux-check":
            # The Android app's "Check again" (Decision 88): read Termux's ani-cli now.
            if not system.ANDROID:
                self.send_json({"error": "Only in the Android app."}, 400)
            else:
                ok = android.fetch_anicli(force=True)
                if ok:
                    android.dl_check(force=True)
                self.send_json({"ok": ok, "problem": android.problem(), "dl_ready": android.dl_status()})
        elif route == "/api/termux-dl-check":
            # Additive (TODO 249): live check of yt-dlp, ffmpeg and Termux storage access.
            if not system.ANDROID:
                self.send_json({"error": "Only in the Android app."}, 400)
            else:
                android.dl_check(force=True)
                self.send_json(android.dl_status())
        elif route == "/api/termux-dl-install":
            # Additive (TODO 249): install python-yt-dlp + ffmpeg in Termux on the user's click.
            if not system.ANDROID:
                self.send_json({"error": "Only in the Android app."}, 400)
            else:
                self.send_json(android.dl_install_start())
        elif route == "/api/title-search":
            # The search box's instant half (Decision 68): the local title
            # list only, no AniList. ready=false until the list is here.
            if self._fields(body, strings=("query",)):
                hits = metadata.instant_media_candidates(body["query"])
                self.send_json({"ready": hits is not None, "hits": hits or []})
        elif route == "/api/match-candidates":
            if self._fields(body, strings=("query",)):
                for flag in ("fresh", "fuzzy"):
                    if flag in body and not isinstance(body[flag], bool):
                        self._bad(f"'{flag}' must be a boolean")
                        return
                try:
                    # fuzzy (additive, the search box): the local title list
                    # first (Decision 68); AniList's own search until it's here.
                    box = body.get("fuzzy") is True
                    with anilist.quick() if box else contextlib.nullcontext():  # the box never hangs on a busy AniList
                        local = metadata.local_media_candidates(body["query"]) if box else None
                        found = local or metadata.fetch_media_candidates(body["query"], body.get("fresh") is True)
                        if not found and local is None:
                            # AniList matches exact words only; without the list a
                            # typo gets a second try with guessed spellings.
                            found = metadata.fuzzy_media_candidates(body["query"])
                    self.send_json(found[:10])
                except Exception as e:
                    self.send_json({"error": anilist.friendly_error(e)}, 502)
        elif route == "/api/auth/start":
            r = anilist.auth_start()
            self.send_json(r, 200 if r.get("url") else 400)
        elif route == "/api/auth/callback":
            # The redirect page's one-shot POST; token came via the URL
            # fragment (never a server-visible URL), correlation is the
            # pending-flow check inside auth_finish.
            if self._fields(body, strings=("access_token",)):
                ei = body.get("expires_in")
                if ei is not None and (isinstance(ei, bool) or not isinstance(ei, int) or ei <= 0):
                    self._bad("'expires_in' must be a positive integer")
                else:
                    r = anilist.auth_finish(body["access_token"], ei, require_pending=True)
                    self.send_json(r, 200 if r.get("ok") else 400)
        elif route == "/api/auth/token":
            # Manual paste fallback (Decision 20): also the expiry recovery.
            if self._fields(body, strings=("token",)):
                r = anilist.auth_finish(body["token"], require_pending=False)
                self.send_json(r, 200 if r.get("ok") else 400)
        elif route == "/api/auth/logout":
            # Additive `service` (Decision 75): which login goes; default the one in use.
            which = body.get("service")
            if which is not None and which not in anilist.SERVICES:
                self._bad("'service' must be \"anilist\" or \"mal\"")
            else:
                self.send_json(anilist.auth_disconnect(which))
        elif route == "/api/auth/use":
            # Decision 75 (additive): which logged-in service the lists and tracking use.
            r = anilist.use_service(body.get("service"))
            self.send_json(r, 200 if r.get("ok") else 400)
        elif route == "/api/auth/mal/start":
            # Decision 75 (additive): MyAnimeList's authorize address.
            r = mal.auth_start()
            self.send_json(r, 200 if r.get("url") else 400)
        elif route == "/api/auth/mal/paste":
            # The address MAL sent the browser to, when it landed elsewhere.
            if self._fields(body, strings=("url",)):
                r = mal.auth_paste(body["url"])
                self.send_json(r, 200 if r.get("ok") else 400)
        elif route == "/api/continue-hide":
            # Additive (Decision 81): {show_id, hide?} — off Home's Continue
            # watching until the show plays again; hide=false puts it back.
            if self._fields(body, strings=("show_id",)):
                if not isinstance(body.get("hide", True), bool):
                    self._bad("'hide' must be a boolean")
                else:
                    self.send_json(library.hide_continue(body["show_id"], body.get("hide", True)))
        elif route == "/api/next-prompt/dismiss":
            player.dismiss_next_prompt()
            self.send_json({"ok": True})
        elif route == "/api/completion-seen":
            if self._fields(body, ints=("media_id", "count")):
                progress._dismiss_completion(body["media_id"], body["count"])
                self.send_json({"ok": True})
        elif route == "/api/reconcile":
            # TODO 16 (Decisions 14, 48): connect-time merge. Local progress
            # goes to AniList inside (automatic); episodes AniList is ahead
            # on and curation conflicts come back for the user to decide.
            try:
                self.send_json(sync.reconcile_analyze())
            except Exception as e:
                self.send_json({"error": anilist.friendly_error(e)}, 502)
        elif route == "/api/reconcile/apply":
            # TODO 16: curation winners, plus additive `mark_watched`: the
            # answer to `marks` (Decision 48).
            decisions = body.get("decisions")
            if not isinstance(decisions, list):
                self._bad("'decisions' must be a list")
                return
            mark = body.get("mark_watched", False)
            if not isinstance(mark, bool):
                self._bad("'mark_watched' must be a boolean")
                return
            try:
                marked = sync.reconcile_mark_watched() if mark else 0
                applied = sync.reconcile_apply(decisions)
            except Exception as e:
                self.send_json({"error": anilist.friendly_error(e)}, 502)
                return
            threading.Thread(target=anilist.refresh_user_data, kwargs={"force": True},
                             daemon=True).start()
            self.send_json({"ok": True, "applied": applied, "marked": marked})
        elif route == "/api/outbox/flush":
            # TODO 14: the sync chip's "try now" — every held row, this moment.
            before = sync.outbox_count()
            sync.outbox_retry_now()
            sent = sync.outbox_flush()
            self.send_json({"sent": sent, "before": before, "left": sync.outbox_count()})
        elif route == "/api/outbox/cancel":
            if self._fields(body, ints=("id",)):
                self.send_json({"ok": sync.outbox_cancel(body["id"]), "left": sync.outbox_count()})
        elif route == "/api/reconcile/dismiss":
            sync.reconcile_clear(seed=True)
            self.send_json({"ok": True})
        elif route == "/api/reconcile/start":
            # TODO 191: Settings → Account → Compare — the connect check
            # (Decisions 14, 48, 80) on demand; /api/reconcile then answers.
            account = anilist.account_id()
            if account is None:
                self.send_json({"error": "Connect an account first."}, 400)
            else:
                sync.reconcile_mark_pending(account)
                self.send_json({"ok": True})
        elif route == "/api/entry":
            # TODO 9: one editing route — AniList writes through the
            # chokepoint when connected, local curation overlay otherwise
            # (Decision 10's no-AniList nuance, Decision 18.5).
            if not isinstance(body.get("media_id"), int) or isinstance(body.get("media_id"), bool) \
                    or body["media_id"] <= 0:
                self._bad("'media_id' must be an integer")
                return
            patch = body.get("patch") or {}
            fav = body.get("favourite")
            if not isinstance(patch, dict):
                self._bad("'patch' must be an object")
                return
            patch = {k: v for k, v in patch.items()
                     if k in ("status", "score", "progress", "repeat",
                              "started_at", "completed_at")}
            if "patch" in body and not patch and fav is None:
                self.send_json({"error": "empty patch"})
                return
            which = body.get("service")
            if which is not None and which not in anilist.SERVICES:
                self._bad("'service' must be \"anilist\" or \"mal\"")
                return
            ref = "aid:%d" % body["media_id"]
            if "status" in patch and patch["status"] not in anilist.ENTRY_STATUS:
                self._bad("invalid status")
                return
            if "score" in patch:
                try:
                    patch["score"] = float(patch["score"])
                except (TypeError, ValueError):
                    self._bad("'score' must be a number")
                    return
                if not 0 <= patch["score"] <= 100:  # also rejects nan/inf
                    self._bad("'score' must be between 0 and 100")
                    return
            for k in ("progress", "repeat"):
                if k in patch:
                    if isinstance(patch[k], bool) or not isinstance(patch[k], int) or patch[k] < 0:
                        self._bad("'%s' must be a non-negative integer" % k)
                        return
            # Validate everything before the local write: a rejected field
            # must not leave the overlay disagreeing with AniList.
            for k in ("started_at", "completed_at"):
                if k in patch:
                    if patch[k] in ("", None):
                        patch[k] = None
                    elif not isinstance(patch[k], str) or anilist._fuzzy_date_frag(patch[k]) is None:
                        self._bad("'%s' must be a YYYY[-MM[-DD]] date" % k)
                        return
            if fav is not None and not isinstance(fav, bool):
                self._bad("'favourite' must be a boolean")
                return
            cpatch = {k: v for k, v in patch.items() if k in
                      ("status", "score", "rewatches", "started_at", "finished_at")}
            if "repeat" in patch:
                cpatch["rewatches"] = patch["repeat"]
            if "completed_at" in patch:
                cpatch["finished_at"] = patch["completed_at"]
            if fav is not None:
                cpatch["favourite"] = fav
            # Additive (Decision 83): `service` saves to AniList or MyAnimeList —
            # the editor's own pick — instead of the one in use.
            with anilist.using(which):
                self._entry_post(body, patch, fav, ref, cpatch)
        elif route == "/api/entry-remove":
            # Additive (Decision 136): off the AniList / MyAnimeList list.
            if not self._fields(body, ints=("media_id",)):
                return
            mid = body["media_id"]
            if mid <= 0:
                self._bad("'media_id' must be a positive integer")
                return
            if not anilist.account_present():
                self.send_json({"error": "No account connected."}, 400)
                return
            account = anilist.account_id()
            try:
                with sync.media_save_lock(mid):
                    res = anilist.anilist_entry_remove(mid)
                    if res.get("ok"):
                        res["dropped"] = sync.outbox_drop_media(mid, account)
                        library.curation_set("aid:%d" % mid, {"status": None, "score": None})
                self.send_json(res, 200 if res.get("ok") else 502)
            except Exception as e:
                self.send_json({"error": anilist.friendly_error(e)}, 502)
        elif route == "/api/anilist/refresh":
            # Additive (Decision 121): refresh AniList / MyAnimeList lists on
            # demand (force=True) or when returning to the app (force=False,
            # max_age=60 s) so watched episodes catch up immediately.
            force = body.get("force", False)
            if not isinstance(force, bool):
                self._bad("'force' must be a boolean")
                return
            if not anilist.anilist_connected() or not anilist.account_name():
                if force:
                    self.send_json({"ok": False, "error": "No account connected."}, 400)
                else:
                    self.send_json({"ok": True, "skipped": True})
                return
            if not force:
                self.send_json({"ok": True})
                threading.Thread(target=anilist.refresh_user_data, kwargs={"max_age": 60}, daemon=True).start()
            else:
                try:
                    data = anilist.anilist_user_data(force=True, catch_up=False)
                    caught = sync.auto_catch_up(data)
                except Exception as e:
                    self.send_json({"ok": False, "error": anilist.friendly_error(e)}, 502)
                    return
                st = anilist.lists_status() or {}
                self.send_json({"ok": True, "caught_up": caught, "stamp": st.get("stamp")})
        elif route == "/api/refresh":
            self.send_json({"ok": True})
            threading.Thread(target=anilist.background_work(metadata.refresh_meta), daemon=True).start()
            if anilist.anilist_connected() and anilist.account_name():
                threading.Thread(target=anilist.refresh_user_data, kwargs={"max_age": 10}, daemon=True).start()
        elif route.startswith("/api/stream/") or route.startswith("/api/download"):
            self._stream_route(route, body)
        else:
            self.send_error(404)

    def _entry_post(self, body, patch, fav, ref, cpatch):
        if "score" in cpatch:
            cur_prefs = dict((library.curation_get(ref) or {}).get("prefs") or {})
            cur_prefs["score_format"] = "POINT_10" if anilist.service() == "mal" else (anilist._score_format() or "POINT_10")
            cpatch = {**cpatch, "prefs": cur_prefs}
        library.curation_set(ref, cpatch)
        fav_result = None
        if anilist.account_present():
            # Read before the call: an auth failure clears the token, and
            # the queued row must keep this account (Decision 24).
            account = anilist.account_id()
            try:
                if patch or fav is not None:
                    with sync.media_save_lock(body["media_id"]):
                        result = anilist.anilist_entry_save(body["media_id"], patch) \
                            if patch else anilist.anilist_entry_state(body["media_id"])
                        if patch and result and not result.get("error"):
                            # The newest word on these fields: older queued
                            # rows must not send theirs over it later.
                            saved = (result.get("entry") or {}).get("progress")
                            sync.outbox_trim_saved(body["media_id"], patch, account, saved)
                        if fav is not None and not result.get("error"):
                            fav_result = anilist.anilist_favourite_set(body["media_id"], fav)
                            if fav_result and fav_result.get("error"):
                                self.send_json({"error": fav_result["error"]})
                                return
                            if fav_result:
                                result = fav_result
                                sync.outbox_trim_saved(body["media_id"], {"favourite"}, account)
                    if result and not result.get("error"):
                        cpatch2 = {}
                        ent = result.get("entry") or {}
                        if ent.get("status"):
                            cpatch2["status"] = ent["status"]
                        if ent.get("score") is not None:
                            cpatch2["score"] = ent["score"]
                            if result.get("score_format"):
                                prefs2 = dict((library.curation_get(ref) or {}).get("prefs") or {})
                                prefs2["score_format"] = result["score_format"]
                                cpatch2["prefs"] = prefs2
                        if ent.get("repeat") is not None:
                            cpatch2["rewatches"] = ent["repeat"]
                        if ent.get("started_at"):
                            cpatch2["started_at"] = ent["started_at"]
                        if ent.get("completed_at"):
                            cpatch2["finished_at"] = ent["completed_at"]
                        if result.get("is_favourite") is not None:
                            # favourite lives top-level on the state, not
                            # inside entry — without this the local
                            # overlay never records AniList favourites.
                            cpatch2["favourite"] = bool(result["is_favourite"])
                        library.curation_set(ref, cpatch2)
                    self.send_json(result if result else {"error": "unknown failure"})
                    return
            except anilist.AniListAuthError as e:
                # Dormant outbox (Decision 24): the intent is kept,
                # held until a valid token exists again.
                sync.outbox_enqueue(body["media_id"], patch=patch, favourite=fav,
                                    account=account, wake=False)
                self.send_json({"error": e.reason, "auth": True,
                                "queued": True}, 401)
                return
            except anilist.AniListTransientError as e:
                # Offline / AniList down (TODO 14, Decision 3): the
                # local change is already committed; the intent waits.
                sync.outbox_enqueue(body["media_id"], patch=patch, favourite=fav,
                                    account=account, wake=False)
                cur = library.curation_get(ref) or {}
                self.send_json({"queued": True, "local": True,
                                "entry": cur, "reason": anilist.friendly_error(e)})
                return
            except ValueError as e:
                # AniList rejected the mutation itself (HTTP 400 with a
                # non-auth GraphQL error). The local change stands; the
                # message goes to the user (D18.4: never queue).
                self.send_json({"error": str(e), "local": True})
                return
            except Exception as e:
                self.send_json({"error": anilist.friendly_error(e)}, 502)
                return
        # No-AniList mode (Decision 10): the same fields store locally.
        out = library.curation_get(ref) or {}
        if fav is not None:
            library.curation_set(ref, {"favourite": fav})
            out = library.curation_get(ref)
        self.send_json({"local": True, "entry": out})

    def _entry_get(self, mid):
        if not anilist.account_present():
            # No-AniList mode (Decision 10's local fallback, TODO 17):
            # the editing surface renders from the curation overlay
            # instead of demanding a connection — same fields, local
            # store. A present-but-expired token still falls through to
            # the live read, which raises the re-auth prompt.
            self.send_json({"local": True,
                            "entry": library.curation_get("aid:%d" % mid)})
            return
        try:
            # pending (additive): a queued outbox intent for this media
            # drives the panel's "Waiting to sync" chip. A queued edit
            # isn't in any stored read yet, so that panel reads live.
            # Otherwise the panel never waits (TODO 61): a known state
            # comes back at once, "stale" (additive) while a live read
            # runs — the page asks again — and a live read waits at
            # most a few seconds for an AniList slot.
            pending = bool(sync.outbox_pending_for(mid))
            with anilist.quick():
                state = anilist.anilist_entry_state(mid) if pending else anilist.anilist_entry_state_quick(mid)
            out = {"state": state, "score_format": anilist._score_format(), "pending": pending}
            if state and state.pop("stale", False):
                out["stale"] = True
            self.send_json(out)
        except anilist.AniListAuthError as e:
            self.send_json({"error": e.reason, "auth": True}, 401)
        except Exception as e:
            # why + retry_in (additive): the page waits and asks again itself
            self.send_json({"error": anilist.friendly_error(e), **anilist.error_hint(e)}, 502)

    def _stream_route(self, route, body):
        """The ani-cli bridge's routes. AniCliError is ani-cli (or the site
        behind it) failing — a readable 502, never a traceback."""
        try:
            if route == "/api/stream/search":
                if self._fields(body, strings=("query",)):
                    self.send_json(anicli.anicli_search(body["query"]))
            elif route == "/api/stream/link":
                if not self._fields(body, strings=("query",), ints=("media_id",), opt_ints=("index",)):
                    return
                title, mode, display = body.get("title"), body.get("mode"), body.get("display")
                if body["media_id"] <= 0:
                    self._bad("'media_id' must be a positive integer")
                elif title is not None and not isinstance(title, str):
                    self._bad("'title' must be a string or null")
                elif mode is not None and mode not in anicli.STREAM_MODES:
                    self._bad("'mode' must be one of: %s" % ", ".join(anicli.STREAM_MODES))
                elif display is not None and not isinstance(display, str):
                    self._bad("'display' must be a string")
                else:
                    self.send_json(streaming.stream_link_set(body["media_id"], body["query"], title,
                                                   body.get("index") or 1, mode, display))
            elif route == "/api/stream/refresh":
                if self._fields(body, ints=("media_id",)):
                    self.send_json(streaming.stream_refresh(body["media_id"]))
            elif route == "/api/stream/mode":
                if not self._fields(body, strings=("mode",), ints=("media_id",)):
                    return
                if body["mode"] not in anicli.STREAM_MODES:
                    self._bad("'mode' must be one of: %s" % ", ".join(anicli.STREAM_MODES))
                else:
                    self.send_json(streaming.stream_switch_mode(body["media_id"], body["mode"]))
            elif route == "/api/stream/source":
                if not self._fields(body, strings=("source",), ints=("media_id",)):
                    return
                if body["media_id"] <= 0:
                    self._bad("'media_id' must be a positive integer")
                elif body["source"] not in streaming.SOURCE_PREFS:
                    self._bad("'source' must be one of: %s" % ", ".join(streaming.SOURCE_PREFS))
                else:
                    self.send_json(streaming.source_pref_set(body["media_id"], body["source"]))
            elif route == "/api/download":
                eps = body.get("episodes")
                if not self._fields(body, ints=("media_id",)):
                    return
                # Additive (TODO 250): a paired Android app passes vpn_ok=False first so
                # the PC checks its own VPN before touching the streaming site.
                vpn_ok = body.get("vpn_ok")
                if vpn_ok is not None and not isinstance(vpn_ok, bool):
                    self._bad("'vpn_ok' must be a boolean")
                elif not isinstance(eps, list) or not eps or not all(isinstance(e, str) and e for e in eps):
                    self._bad("'episodes' must be a non-empty list of episode strings")
                elif vpn_ok is False and not settings.site_ok():
                    self.send_json({"ask": "vpn", "vpn": settings.vpn_status(),
                                    "error": "No VPN on the PC. Turn one on there, then try again."})
                else:
                    self.send_json(downloader.download_enqueue(body["media_id"], eps))
            elif route == "/api/download/cancel":
                if "ids" in body:
                    jids = body.get("ids")
                    if not isinstance(jids, list) or not jids or not all(isinstance(x, int) and not isinstance(x, bool) for x in jids):
                        self._bad("'ids' must be a non-empty list of integers")
                    else:
                        self.send_json(downloader.download_cancel_many(jids))
                elif self._fields(body, ints=("id",)):
                    self.send_json(downloader.download_cancel(body["id"]))
            elif route == "/api/download/clear":
                self.send_json(downloader.download_clear())
            else:
                self.send_error(404)
        except anicli.AniCliError as e:
            self.send_json(anicli.error_dict(e, streaming.reach_error(str(e))), 502)

    def _bad(self, msg):
        self.send_json({"error": msg}, 400)
        return False

    def _fields(self, body, strings=(), ints=(), bools=(), opt_ints=()):
        """Typed request fields (TODO 22): structured 400s instead of
        silent empty-string writes. Strings must be non-empty; ints reject
        bools and must be present (opt_ints may be left out); bools must
        actually be booleans."""
        for name in strings:
            v = body.get(name)
            if not isinstance(v, str) or not v:
                return self._bad(f"missing or invalid '{name}'")
        for name in (*ints, *opt_ints):
            if name not in body and name in opt_ints:
                continue
            v = body.get(name)
            if isinstance(v, bool) or not isinstance(v, int):
                return self._bad(f"'{name}' must be an integer")
        for name in bools:
            if not isinstance(body.get(name), bool):
                return self._bad(f"'{name}' must be a boolean")
        return True



class RemoteHandler(Handler):
    """The phone remote's Wi-Fi listener (Decision 43). Any Host name (the
    phone uses the PC's address), but every request needs a paired phone's
    cookie except the pairing page; a phone can't use remote.BLOCKED."""

    # Any device on the Wi-Fi reaches this door: a connection that sends
    # nothing (or half a body) lets its thread go after a minute instead of
    # holding it for good. A paused video's piece just ends; the player asks again.
    timeout = 60

    def check_local(self):
        route = urlparse(self.path).path
        self.remote_device = remote.device_of(self.headers.get("Cookie"))
        remote.bind_conn(self.connection, self.remote_device)
        if remote.allowed(route, self.remote_device):
            return True
        if self.remote_device is None and self.command == "GET" and not route.startswith("/api/"):
            self.send_response(302)
            self.send_header("Location", "/pair")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.remote_device is None:
            self.send_json({"error": "this phone isn't paired — open the pairing link again"}, 401)
        else:
            self.send_json({"error": "a phone can't change this — use the PC"}, 403)
        return False

    def pair_page(self, msg=""):
        self.send_file_body(PAIR_PAGE.replace("@BODY@", PAIR_FORM.replace("@MSG@", msg)).encode(), "text/html; charset=utf-8")

    def pair_choice(self, code):
        body = (PAIR_CHOICE.replace("@APP@", html.escape(remote.app_link(self.headers.get("Host"), code)))
                .replace("@GET@", html.escape(remote.APP_GET)).replace("@CODE@", code))
        self.send_file_body(PAIR_PAGE.replace("@BODY@", body).encode(), "text/html; charset=utf-8")

    def paired(self, token, location=None):
        """Hand the phone its cookie: a redirect into the app (QR link) or
        a JSON ok (typed code)."""
        body = b"" if location else json.dumps({"ok": True, "name": socket.gethostname()}).encode()
        self.send_response(302 if location else 200)
        self.send_header("Set-Cookie", remote.cookie_header(token))
        if location:
            self.send_header("Location", location)
        else:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _get(self):
        url = urlparse(self.path)
        if url.path == "/pair":
            code = (parse_qs(url.query).get("c") or [""])[0]
            if code and remote.app_choice(self.headers.get("User-Agent")):
                if remote.peek(code):
                    self.pair_choice(code.strip())
                else:
                    self.pair_page("This code has run out. Show a new one on the PC.")
                return
            token = remote.pair(code, self.headers.get("User-Agent")) if code else None
            if token:
                self.paired(token, "/")
            else:
                self.pair_page("This code has run out. Show a new one on the PC." if code else "")
            return
        super()._get()

    def _do_post(self):
        if urlparse(self.path).path != "/api/remote/pair":
            return super()._do_post()
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = -1
        if ctype != "application/json" or not 0 <= length <= 10_000:
            self._drain()
            self.send_json({"error": "expected a small JSON body"}, 400)
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            body = None  # not JSON, or not UTF-8: a wrong code, never a 500
        token = remote.pair(body.get("code"), self.headers.get("User-Agent")) if isinstance(body, dict) else None
        if token:
            self.paired(token)
        else:
            self.send_json({"error": "Wrong or expired code. Check the PC for the current one."}, 400)


_serving = {"server": None}


def playing():
    """Why a restore has to wait, or None: the player keeps saving where it is."""
    with player._active_lock:
        if player._active:
            return "Something is playing. Close the player, then restore."
    return "The phone is playing. Stop it, then restore." if phoneplay.now() else None


def restart_busy():
    """What a restart would cut off, in words, or None."""
    with player._active_lock:
        if player._active:
            return "Something is playing. Close the player, then restart."
    if phoneplay.now():
        return "The phone is playing. Stop it, then restart."
    if any(j.get("status") in ("queued", "running") for j in downloader.downloads_payload()):
        return "A download is running. Restart when it's done, or cancel it."
    return None


def stop_serving():
    """Ends serve_forever once the answer is out; main() then restarts."""
    time.sleep(0.3)
    if _serving["server"]:
        _serving["server"].shutdown()


def open_ui():
    """How the user reaches the UI on startup (Decision 26). "app": a
    Chromium-family app-mode window — a standalone window with no tabs or
    address bar, so the hub feels like a desktop app; falls back to a plain
    browser tab when no such browser exists. "browser": always a plain tab.
    "none" (or --no-browser for one run): nothing opens; the server just
    runs. Closing the window never stops the server."""
    url = f"http://127.0.0.1:{config.PORT}"
    if config.WINDOW == "app":
        exe = next(iter(system.app_browsers(APP_BROWSERS)), None)
        if exe:
            subprocess.Popen([exe, f"--app={url}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             **system.detached())
            return
    import webbrowser
    webbrowser.open(url)


def main():
    no_browser = "--no-browser" in sys.argv
    system.utf8_stdio()
    system.install_ca_bundle()
    for w in CONFIG_WARNINGS:
        print(f"anime-hub: {w}", file=sys.stderr, flush=True)
    steps = [("loading", time.monotonic())]
    for d in (config.DATA, config.CACHE, config.POSTERS, config.EPIMGS):
        d.mkdir(parents=True, exist_ok=True)
    saved = backup.before_update()
    database.init_db()
    backup.updated(saved)
    steps.append(("database", time.monotonic()))
    try:
        database.cache_prune()
    except Exception as e:
        print(f"anime-hub: cache prune skipped — {e}", file=sys.stderr, flush=True)
    steps.append(("cache prune", time.monotonic()))
    try:
        server = system.http_server_class()(("127.0.0.1", config.PORT), Handler)
        steps.append(("bind", time.monotonic()))
    except OSError as e:
        # A bind failure must be readable (found by the cold-machine
        # simulation): the default case is a second instance or a taken
        # configured port, not a Python mystery.
        print(f"anime-hub: cannot bind 127.0.0.1:{config.PORT} — {e}. "
              f"Is another instance already running, or is the configured 'port' taken?",
              file=sys.stderr, flush=True)
        sys.exit(1)
    # A slow start says where the time went (the desktop app waits on it; a
    # first start on Windows once took ~28 s that no test machine showed).
    if steps[-1][1] - LOADED_AT > 3:
        times, last = [], LOADED_AT
        for name, at in steps:
            times.append(f"{name} {at - last:.1f} s")
            last = at
        print("anime-hub: slow start — " + ", ".join(times), file=sys.stderr, flush=True)
    threading.Thread(target=anilist.background_work(metadata.refresh_meta), daemon=True).start()
    # Warm the AniList cache so the spine (TODO 8) is populated on the very
    # first library view; /api/anilist visits keep it fresh afterwards.
    if anilist.account_name():
        threading.Thread(target=anilist.refresh_user_data, kwargs={"max_age": 30}, daemon=True).start()
    # Durable-write flush loop (TODO 14): retries held intents with backoff.
    threading.Thread(target=sync.outbox_loop, daemon=True).start()
    # Spine freshness (TODO 8/17): keep the AniList cache warm in the
    # background — a stale cache must never read as a disconnect.
    threading.Thread(target=anilist.background_work(sync.anilist_refresh_loop), daemon=True).start()
    threading.Thread(target=anilist.background_work(franchise.franchise_refresh_loop), daemon=True).start()
    # Banner upscaling (opt-in): pick up banners saved while it was off.
    threading.Thread(target=upscale.queue_all, daemon=True).start()
    # Episode lengths: measure the files the scans find.
    lengths.start()
    damage.start()
    threading.Thread(target=background.refresh, daemon=True).start()
    # Discord status (Decision 126, opt-in).
    discord.refresh()
    update.tidy()
    downloader.recover()
    threading.Thread(target=update.loop, daemon=True).start()
    threading.Thread(target=notify.loop, daemon=True).start()
    if not system.ANDROID:
        threading.Thread(target=autodl.loop, daemon=True).start()
        threading.Thread(target=backup.loop, daemon=True).start()
    if system.ANDROID:
        # Termux's ani-cli may have changed since the last start (Decision 88).
        threading.Thread(target=android.fetch_anicli, kwargs={"force": True}, daemon=True).start()
    # Windows (Decision 87): tools installed since this session's PATH was
    # made are found, and a zip copy puts itself in the Start menu once.
    system.refresh_path()
    threading.Thread(target=tools.start_menu_once, daemon=True).start()
    # The Android app syncs with its paired PC (Decision 91); idle until paired.
    peersync.start()
    # The phone remote's Wi-Fi listener, when switched on (Decision 43).
    if remote.enabled():
        remote.start(RemoteHandler)
    print(f"Anime Hub → http://127.0.0.1:{config.PORT}", flush=True)
    print(f"  config   {CONFIG_PATH}{' (missing — defaults in use)' if not CONFIG_PATH.exists() else ''}", flush=True)
    print(f"  library  {config.LIBRARY or 'not configured — choose a folder in Settings (or set library_root in the config file)'}", flush=True)
    a = anilist.auth_status()
    print(f"  account  {anilist.service_name() + ' as ' + a['user'] if a.get('connected') else 'not connected (optional)'}",
          flush=True)
    if not no_browser and config.WINDOW != "none":
        open_ui()
    _serving["server"] = server
    server.serve_forever()
    # Only a restart stops the loop (an update just installed): the ports go
    # free first, then the new version takes this process's place.
    server.server_close()
    if not update.restart_wanted():
        return
    remote.stop()
    print("anime-hub: restarting for the new version", flush=True)
    system.hand_over(update.restart_command(sys.argv))
