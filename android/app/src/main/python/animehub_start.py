"""Starts the hub copied out of the APK (Decision 88). Its folders go in the
app's own storage; everything else is the same hub as on the PC."""
import os
import socket
import sys
import threading


def _port(files_dir):
    """The app's own port: the one it had before when it is free (the page's
    saved state belongs to its address), else a new free one. Never the PC
    default 8787, which another app on the phone may hold."""
    keep = os.path.join(files_dir, "hub.port")
    try:
        with open(keep) as f:
            want = int(f.read().strip())
    except (OSError, ValueError):
        want = 0
    for port in ([want] if want else []) + [0]:
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            port = s.getsockname()[1]
        except OSError:
            continue
        finally:
            s.close()
        with open(keep, "w") as f:
            f.write(str(port))
        return port
    raise OSError("no free port")


_env_lock = threading.Lock()
_env_ready = False


def _setup_env(hub_dir, files_dir):
    global _env_ready
    with _env_lock:
        if _env_ready:
            return
        for name in ("DATA", "CONFIG", "CACHE"):
            os.environ["XDG_%s_HOME" % name] = os.path.join(files_dir, name.lower())
        os.environ.setdefault("HOME", files_dir)
        if hub_dir not in sys.path:
            sys.path.insert(0, hub_dir)
        _env_ready = True


def run(hub_dir, files_dir, key):
    """Start the hub; returns its port. key: this start's secret, which only
    the app's own page carries (a cookie), so other apps can't use the hub."""
    os.environ["ANIMEHUB_APP_KEY"] = key
    sys.argv = ["hub.py", "--no-browser"]
    _setup_env(hub_dir, files_dir)
    from animehub.config import config
    config.PORT = _port(files_dir)

    def serve():
        try:
            from animehub.server import main
            main()
        except BaseException:
            import traceback
            traceback.print_exc()

    threading.Thread(target=serve, name="hub", daemon=True).start()
    return config.PORT


def _java_unmetered_home():
    """Lan.unmeteredHome(): an unmetered Wi-Fi or Ethernet network under any
    VPN. Outside the app (no Chaquopy) there is no Android network to judge."""
    try:
        from java import jclass
    except ImportError:
        return True
    try:
        return bool(jclass("io.github.elias8832.animehub.Lan").unmeteredHome())
    except Exception:  # noqa: BLE001  (can't tell: wait for the next run)
        return False


# The job runs on any network (a VPN counts as metered); unmetered home
# Wi-Fi is checked here, on the real network. Tests swap it.
unmetered_home = _java_unmetered_home


def sync_once(hub_dir, files_dir):
    """Headless background Wi-Fi sync for Android's SyncJobService (Decision 121).
    Runs peersync.sync_once(background=True) without starting the HTTP server,
    only on unmetered Wi-Fi or Ethernet, even with a VPN on top."""
    if not unmetered_home():
        return False
    _setup_env(hub_dir, files_dir)
    from animehub import database, peersync, settings
    database.init_db()
    p = peersync.peer()
    if not p or not p.get("sync", True) or not settings.automation_enabled("peer_bg_sync"):
        peersync.refresh_bg_schedule()
        return False
    try:
        peersync.sync_once(background=True)
        try:
            from animehub import notify
            notify.refresh_android_schedule()
        except Exception:
            pass
        return True
    except peersync.SyncError:
        return False
