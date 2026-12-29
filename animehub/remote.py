"""The phone remote over the home Wi-Fi (Decision 43): a second listener on
every address, off by default, where every request needs a paired phone.
Pairing: Settings shows a QR code (or the address plus a 6-digit code to
type in); the phone gets a long-lived cookie and the database keeps only
its SHA-256. The main server stays on 127.0.0.1 (Decision 36)."""

import hashlib
import ipaddress
import os
import re
import secrets
import socket
import socketserver
import threading
import time
import unicodedata
from urllib.parse import quote

from . import database, firewall, qr, settings, system, util
from .config import config

COOKIE = "animehub_remote"
# The Android app (Decision 88) and where to get it: the QR page's
# "Open in the app" falls back there when the app isn't installed.
APP_PACKAGE = "io.github.elias8832.animehub"
APP_GET = "https://github.com/Elias8832/AnimeHub/releases"
CODE_TTL = 600
CODE_TRIES = 5
SEEN_EVERY = 60

# Routes a paired phone may not use: they change the PC itself (folders,
# the AniList account, opening files there) or the remote's own pairing.
BLOCKED = ("/api/browse", "/api/library-root", "/api/library-extra", "/api/adopt-root",
           "/api/open", "/api/open-folder", "/api/delete-files", "/api/auth/start", "/api/auth/callback",
           "/api/auth/token", "/api/auth/logout", "/auth/callback",
           "/api/auth/mal/start", "/api/auth/mal/paste", "/auth/mal/callback", "/api/auth/use", "/api/remote", "/api/anicli-get", "/api/anicli-check", "/api/anicli-upgrade", "/api/tools-install", "/api/update-check", "/api/update-install", "/api/update-restart",
           "/api/fonts/import", "/api/fonts/add", "/api/fonts/delete", "/api/fonts/system",
           "/api/subtitles/upload", "/api/subtitles/batch-stage", "/api/subtitles/batch-commit",
           "/api/subtitles/remove", "/api/subtitles/undo", "/api/subtitles/profile",
           "/api/player/profile", "/api/reconcile", "/api/outbox/cancel",
           "/api/start", "/api/peer", "/api/notify", "/notify-action", "/api/backup", "/api/damage")
# What the pairing page itself needs before a phone is paired.
OPEN = ("/pair", "/api/remote/pair", "/style.css", "/manifest.webmanifest", "/icon.svg", "/icon-180.png", "/icon-192.png", "/icon-512.png")

_lock = threading.Lock()
_code = {"code": None, "until": 0.0, "tries": 0}
_listener = {"server": None, "error": None}
_seen = {}
_live = {}  # active RemoteHandler socket -> device_id or None (S5-1)
_cut = set()  # sockets cut by stop() or remove() while streaming
# At most this many connections on the Wi-Fi listener at once: each holds a
# thread (and a socket) for up to a minute, so a device that opens many and
# sends nothing would otherwise use up the PC's threads. One more is turned
# away with a 503; the phone's page and player ask again.
MAX_CONNECTIONS = 64
_slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
BUSY = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


def enabled():
    return settings.get_setting("phone_remote") == "1"


def _iface_ip(name):
    """An interface's IPv4 address (Linux SIOCGIFADDR), or None."""
    import fcntl
    import struct
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name[:15].encode()))
        return socket.inet_ntoa(packed[20:24])
    except OSError:
        return None
    finally:
        s.close()


def _iface_net(name, ip):
    """Linux: the network an interface's address sits in (SIOCGIFNETMASK),
    e.g. 192.168.2.0/24, or None."""
    import fcntl
    import struct
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(s.fileno(), 0x891B, struct.pack("256s", name[:15].encode()))
        return ipaddress.ip_network(f"{ip}/{socket.inet_ntoa(packed[20:24])}", strict=False)
    except (OSError, ValueError):
        return None
    finally:
        s.close()


def lan_link(ip):
    """Linux: (interface, network) holding the home address `ip`, for the
    firewall check (TODO 258). (None, None) elsewhere or when not found."""
    if system.WINDOWS or not ip or not os.path.isdir("/sys/class/net"):
        return None, None
    for n in sorted(os.listdir("/sys/class/net")):
        if _iface_ip(n) == ip:
            return n, _iface_net(n, ip)
    return None, None


def _candidates():
    """Addresses this PC might have on the home network. Linux: every up
    interface that isn't a VPN, Tailscale, container or loopback (the VPN
    chip's own name rules — a VPN's address is no use to a phone).
    Elsewhere: the host's addresses, then the default route's."""
    out = []
    if not system.WINDOWS and os.path.isdir("/sys/class/net"):
        for n in sorted(os.listdir("/sys/class/net")):
            if settings.VPN_IFACE_SKIP.match(n) or settings.VPN_IFACE_RE.match(n):
                continue
            base = os.path.join("/sys/class/net", n)
            try:
                with open(os.path.join(base, "operstate")) as f:
                    state = f.read().strip()
                with open(os.path.join(base, "type")) as f:
                    kind = f.read().strip()
            except OSError:
                continue
            if state == "down" or kind == "65534":
                continue
            ip = _iface_ip(n)
            if ip:
                out.append(ip)
        return out
    try:
        out += [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # a UDP connect sends nothing
        out.append(s.getsockname()[0])
    except OSError:
        pass
    finally:
        s.close()
    return out


def lan_ip():
    """The PC's address on the home network: a private address, the usual
    home-router ranges first (192.168.x, then 172.16–31.x, then 10.x).
    Tailscale's 100.64/10 and link-local addresses never count."""
    def rank(ip):
        a = ipaddress.ip_address(ip)
        if a.is_loopback or a.is_link_local or not a.is_private or a in ipaddress.ip_network("100.64.0.0/10"):
            return None
        return next(i for i, net in enumerate(("192.168.0.0/16", "172.16.0.0/12", "10.0.0.0/8", "0.0.0.0/0"))
                    if a in ipaddress.ip_network(net))
    good = [(r, ip) for ip in dict.fromkeys(_candidates()) if (r := rank(ip)) is not None]
    return min(good)[1] if good else None


def address():
    ip = lan_ip()
    return f"http://{ip}:{config.REMOTE_PORT}" if ip else None


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


# --- pairing --------------------------------------------------------------

def new_code():
    """A fresh 6-digit pairing code (the old one stops working)."""
    with _lock:
        _code.update(code="%06d" % secrets.randbelow(10 ** 6), until=time.time() + CODE_TTL, tries=0)
        return _code["code"]


def code_info():
    with _lock:
        if _code["code"] and time.time() < _code["until"] and _code["tries"] < CODE_TRIES:
            return {"code": _code["code"], "left": int(_code["until"] - time.time())}
    return None


def _match_code(code, expected):
    """Compare a user-typed pairing code with the live 6-digit code in
    constant time. Normalizes full-width IME digits (NFKC) and rejects any
    remaining non-ASCII input cleanly instead of raising in compare_digest."""
    if not isinstance(code, str) or not expected:
        return False
    norm = unicodedata.normalize("NFKC", code).strip()
    if not norm.isascii():
        return False
    return secrets.compare_digest(norm.encode("ascii"), expected.encode("ascii"))


def peek(code):
    """Whether this is the live code, without using it up (the QR link on an
    Android phone first asks: the app or this browser). A wrong one counts
    as a try, as in pair."""
    with _lock:
        live = _code["code"] and time.time() < _code["until"] and _code["tries"] < CODE_TRIES
        if not live:
            return False
        if not _match_code(code, _code["code"]):
            _code["tries"] += 1
            return False
        return True


def pair(code, name):
    """Trade a pairing code for a phone's token, or None. One use; a few
    wrong tries void the code (6 digits are guessable otherwise)."""
    with _lock:
        live = _code["code"] and time.time() < _code["until"] and _code["tries"] < CODE_TRIES
        if not live:
            return None
        if not _match_code(code, _code["code"]):
            _code["tries"] += 1
            return None
        _code.update(code=None, until=0.0, tries=0)
    token = secrets.token_urlsafe(32)
    now = util.utc_stamp()
    with database.db() as c:
        c.execute("INSERT INTO remote_devices(name, token_hash, created, last_seen) VALUES(?,?,?,?)",
                  (device_name(name), _hash(token), now, now))
    return token


def device_name(ua):
    """A readable name from the phone's User-Agent ("iPhone", "Android
    phone", …)."""
    ua = ua or ""
    for key, label in (("AnimeHub-App", "Android app"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android phone"),
                       ("Windows", "Windows PC"), ("Macintosh", "Mac"), ("Linux", "Linux device")):
        if key in ua:
            return label
    return "Phone"


def app_link(host, code):
    """The QR page's "Open in the app": Android's intent link, carrying the
    address the phone reached this PC on and the code. No app installed:
    the browser goes to APP_GET instead."""
    host = (host or "").strip()
    if not re.fullmatch(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?", host):
        host = ""  # odd: the app leaves the address for typing
    return (f"intent://pair?a={quote(host, safe='')}&c={quote(code, safe='')}#Intent;scheme=animehub;"
            f"package={APP_PACKAGE};S.browser_fallback_url={quote(APP_GET, safe='')};end")


def app_choice(ua):
    """An Android phone's browser (not the app itself): the QR link offers
    the Anime Hub app before pairing the browser."""
    ua = ua or ""
    return "Android" in ua and "AnimeHub-App" not in ua


def cookie_header(token):
    return f"{COOKIE}={token}; Max-Age=315360000; Path=/; HttpOnly; SameSite=Strict"


def device_of(cookie_header_value):
    """The paired phone a request's cookie names, or None."""
    token = None
    for part in (cookie_header_value or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE:
            token = v
    if not token:
        return None
    h = _hash(token)
    with database.db() as c:
        r = c.execute("SELECT id FROM remote_devices WHERE token_hash=?", (h,)).fetchone()
    if not r:
        return None
    now = time.time()
    with _lock:
        due = now - _seen.get(r[0], 0) > SEEN_EVERY
        if due:
            _seen[r[0]] = now
    if due:
        with database.db() as c:
            c.execute("UPDATE remote_devices SET last_seen=? WHERE id=?", (util.utc_stamp(), r[0]))
    return r[0]


def devices():
    with database.db() as c:
        rows = c.execute("SELECT id, name, created, last_seen FROM remote_devices ORDER BY id").fetchall()
    return [{"id": i, "name": n, "created": cr, "last_seen": ls} for i, n, cr, ls in rows]


def register_conn(sock):
    with _lock:
        _live[sock] = None


def bind_conn(sock, device_id):
    with _lock:
        if sock in _live:
            _live[sock] = device_id


def unregister_conn(sock):
    with _lock:
        _live.pop(sock, None)
        _cut.discard(sock)


def conn_ok(sock):
    with _lock:
        return sock not in _cut


def _cut_conns(device_id=None):
    """Shut down open remote sockets (all on remote off, or one device on
    remove) so an in-progress video/relay stream stops immediately (S5-1)."""
    with _lock:
        targets = [s for s, dev in _live.items() if device_id is None or dev == device_id]
        _cut.update(targets)
    for s in targets:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def remove(device_id):
    with database.db() as c:
        gone = c.execute("DELETE FROM remote_devices WHERE id=?", (device_id,)).rowcount > 0
    with _lock:
        _seen.pop(device_id, None)
    _cut_conns(device_id)
    return gone


def allowed(route, device):
    """Whether the remote listener answers this route."""
    if route in OPEN or route.startswith("/fonts/"):
        return True
    return device is not None and not any(route == b or route.startswith(b + "/") for b in BLOCKED)


# --- the listener ---------------------------------------------------------

def _bounded_server_class():
    """The hub's server class, holding at most MAX_CONNECTIONS connections
    (each its own thread) at once; one more gets a 503 and is closed."""
    base = system.http_server_class()

    class Bounded(base):
        slots = _slots  # the one each request takes and gives back

        def server_bind(self):
            # HTTPServer's own asks DNS for 0.0.0.0's full name (getfqdn),
            # which took seconds here; nothing reads that name.
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address[:2]

        def process_request(self, request, client_address):
            if not self.slots.acquire(blocking=False):
                try:
                    request.sendall(BUSY)
                    request.shutdown(socket.SHUT_WR)
                    # Read what the phone sent first: Windows resets a link closed
                    # with unread bytes, and the phone lost the 503 with it.
                    # Only briefly, though: this runs on the accept loop, and a
                    # client that keeps trickling bytes would hold it for good.
                    request.settimeout(0.2)
                    end, left = time.monotonic() + 0.5, 1 << 16
                    while left > 0 and time.monotonic() < end:
                        got = request.recv(65536)
                        if not got:
                            break
                        left -= len(got)
                except OSError:
                    pass
                self.close_request(request)
                return
            try:
                super().process_request(request, client_address)
            except BaseException:
                self.slots.release()  # no thread started: give the slot back
                raise

        def process_request_thread(self, request, client_address):
            register_conn(request)
            try:
                super().process_request_thread(request, client_address)
            finally:
                unregister_conn(request)
                self.slots.release()

    return Bounded


def start(handler):
    """Open the Wi-Fi listener (all addresses, config.REMOTE_PORT)."""
    with _lock:
        if _listener["server"]:
            return True
        try:
            srv = _bounded_server_class()(("0.0.0.0", config.REMOTE_PORT), handler)
        except OSError as e:
            _listener["error"] = f"Port {config.REMOTE_PORT} is taken ({e.strerror or e}). Set another \"remote_port\" in the config file."
            util.log("phone remote: " + _listener["error"])
            return False
        srv.daemon_threads = True
        _listener.update(server=srv, error=None)
        # Started under the lock: a stop() right after start() always finds
        # serve_forever on its way, so its shutdown() returns.
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return True


def stop():
    with _lock:
        srv = _listener["server"]
        _listener["server"] = None
    _cut_conns()
    if srv:
        srv.shutdown()
        srv.server_close()


def set_enabled(on, handler):
    settings.set_setting("phone_remote", "1" if on else "0")
    if on:
        start(handler)
        if not code_info() and not devices():
            new_code()
    else:
        stop()
        with _lock:
            _code.update(code=None, until=0.0, tries=0)


def firewall_status():
    """Is a firewall in the way of phones (TODO 258)? See firewall.py."""
    iface, net = lan_link(lan_ip())
    tailscale = not system.WINDOWS and os.path.isdir("/sys/class/net/tailscale0")
    return firewall.status(config.REMOTE_PORT, iface, net, tailscale)


def payload():
    """Settings → Phone remote."""
    on = enabled()
    addr = address() if on else None
    code = code_info() if on else None
    with _lock:
        listening = bool(_listener["server"])
        error = _listener["error"]
    out = {"on": on, "listening": listening, "error": error if on else None,
           "address": addr, "port": config.REMOTE_PORT, "devices": devices(), "code": None,
           "firewall": None, "vpn": None}
    if on and addr and listening:
        out["firewall"] = firewall_status()
        # A VPN's kill switch can drop the home network too (Proton's
        # "Allow LAN" off): named only while a code is up, as a maybe.
        vpn = settings.vpn_status() if code else None
        out["vpn"] = vpn["iface"] if vpn and vpn["active"] else None
    if code and addr:
        link = f"{addr}/pair?c={code['code']}"
        out["code"] = {**code, "link": link, "qr": qr.svg(link)}
    return out
