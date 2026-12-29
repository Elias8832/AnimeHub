"""Operating-system differences in one place (TODO 74, Decision 40: the
Windows port). The rest of the hub asks these helpers instead of checking
sys.platform itself; on Linux every helper does what the code did before."""

import errno
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

WINDOWS = sys.platform == "win32"
# The Android app (Decision 88): Python 3.13 says "android"; older builds
# only have the API-level call.
ANDROID = sys.platform == "android" or hasattr(sys, "getandroidapilevel")

# Windows has no SIGKILL; Popen.send_signal(SIGTERM) is TerminateProcess
# there, which already is the hard stop.
SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)


# Windows: a console program started by a hub without a console (the
# desktop app) would flash a black console window — CREATE_NO_WINDOW.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def detached():
    """Popen keyword arguments for a child in its own process group: a new
    session on POSIX (stop_process_group signals the whole group); on
    Windows a new process group, so a Ctrl+C in the hub's console doesn't
    reach it, and no console window."""
    if WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | _NO_WINDOW}
    return {"start_new_session": True}


def quiet():
    """subprocess.run keyword arguments for a short helper run (a version
    check, taskkill): no console window on Windows, nothing on POSIX."""
    return {"creationflags": _NO_WINDOW} if WINDOWS else {}


def http_server_class():
    """The hub's ThreadingHTTPServer. Windows: without SO_REUSEADDR, which
    there lets a second program bind a port already in use — a second hub
    (or anything else on the port) "started" and shared its requests instead
    of failing with "cannot bind" as on Linux (found on Windows, TODO 74)."""
    from http.server import ThreadingHTTPServer
    if not WINDOWS:
        return ThreadingHTTPServer

    class Server(ThreadingHTTPServer):
        allow_reuse_address = False

    return Server


def utf8_stdio():
    """Windows: print UTF-8 to a pipe or file too. Python writes those in the
    ANSI code page (cp1252) there, so the startup banner's "→" or a
    Japanese library path crashed the hub whenever its output was not a
    console (the desktop app). A console already gets Unicode; POSIX is
    left as it is."""
    if not WINDOWS:
        return
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


BUNDLED_CA = Path(__file__).resolve().parent.parent / "bundled" / "cacert.pem"


def ca_bundle():
    """Windows: path to the Mozilla CA file the Windows zip ships
    (app\\bundled\\cacert.pem; build.ps1 says why not in python\\), else
    certifi if installed, else None. Off Windows always None."""
    if not WINDOWS:
        return None
    if BUNDLED_CA.is_file():
        return str(BUNDLED_CA)
    try:
        import certifi
        path = certifi.where()
        if path and Path(path).is_file():
            return str(path)
    except Exception:
        pass
    return None


def install_ca_bundle(bundle=None):
    """Windows: add the bundled CA roots on top of Windows's certificate store
    for default HTTPS contexts (TODO 326). Clean Windows 11 installs ship only
    ~15 cached root CAs and fetch the rest lazily through CryptoAPI; Python's
    OpenSSL never triggers that fetch, so HTTPS to scoop.sh, AniList, GitHub
    and ani.zip failed with CERTIFICATE_VERIFY_FAILED. Loading via
    load_verify_locations(cafile=...) instead of SSL_CERT_FILE keeps Windows's
    own ROOT/CA stores, works in Unicode paths, and doesn't leak into child
    processes. No-op off Windows or when no bundle is found."""
    if not WINDOWS:
        return False
    path = str(bundle) if bundle else ca_bundle()
    if not path or not Path(path).is_file():
        return False
    import ssl
    orig = ssl.create_default_context
    if getattr(orig, "_animehub_ca", None) == path:
        return True
    base = getattr(orig, "_animehub_ca_orig", orig)

    def create_default_context(purpose=ssl.Purpose.SERVER_AUTH, *, cafile=None, capath=None, cadata=None):
        ctx = base(purpose=purpose, cafile=cafile, capath=capath, cadata=cadata)
        if (purpose == ssl.Purpose.SERVER_AUTH
                and cafile is None and capath is None and cadata is None
                and not os.environ.get("SSL_CERT_FILE") and not os.environ.get("SSL_CERT_DIR")):
            try:
                ctx.load_verify_locations(cafile=path)
            except (OSError, ssl.SSLError):
                pass
        return ctx

    create_default_context._animehub_ca = path
    create_default_context._animehub_ca_orig = base
    if ssl._create_default_https_context is orig:
        ssl._create_default_https_context = create_default_context
    ssl.create_default_context = create_default_context
    return True


def _patiently(attempt, seconds):
    """Windows: run `attempt` until it gets past a file lock, trying every
    few milliseconds for up to `seconds`. A lock is short but comes back
    often (page requests reading a banner), so frequent tries catch a gap
    that a few long waits missed (TODO 145's test failed on CI that way)."""
    deadline = time.monotonic() + seconds
    while WINDOWS and time.monotonic() < deadline:
        try:
            return attempt()
        except PermissionError:
            time.sleep(0.005)
    return attempt()


def replace(src, dst):
    """os.replace that outlasts Windows' file locks: there it fails while
    anything has `dst` open (the hub serving that banner, a virus scanner),
    so it keeps trying for a few seconds. POSIX never refuses."""
    _patiently(lambda: os.replace(src, dst), 5.0)


def read_bytes(path):
    """The other side of replace: on Windows, opening a file in the moment
    it is being replaced fails too, which a reader took for "no such file"
    (a banner's 404, the AniList cache "gone"). Keeps trying for a moment."""
    return _patiently(lambda: Path(path).read_bytes(), 1.0)


def open_pty():
    """(master, slave) fds of a new pty, or (None, None) where there is no
    pty module (Windows)."""
    if WINDOWS:
        return None, None
    import pty
    return pty.openpty()


def kill_tree(pid):
    """Windows only: end a process and every process it started (an
    ani-cli session is bash with mpv or yt-dlp below it). Raises OSError
    when taskkill fails, so callers can fall back to the process itself."""
    try:
        rc = subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=10, **quiet()).returncode
    except subprocess.SubprocessError as e:
        raise OSError(f"taskkill failed: {e}")
    if rc != 0:
        raise OSError(f"taskkill exited {rc}")


# Windows: a job holds a run and everything it starts, also what taskkill /T
# can't see — a process whose parent already ended, or one Git Bash is still
# making when taskkill comes (TODO 158). The run starts suspended, so nothing
# it starts can run before it is in the job.
SUSPENDED = 0x00000004


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    k.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    k.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    return k


def job_start(proc, kill_on_close=False):
    """Windows only: put a process started with SUSPENDED in a job of its
    own, then let it run. Returns the job, or None when Windows won't make
    one (the run then goes as before, with taskkill alone). kill_on_close:
    the job ends the process when its last handle closes, so when this
    process ends, however it ends."""
    import ctypes
    from ctypes import wintypes
    handle = int(proc._handle)
    job = None
    try:
        k = _kernel32()
        job = k.CreateJobObjectW(None, None)
        if job and kill_on_close:
            info = _job_limits()
            info.basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            k.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
            if not k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):  # extended limits
                k.CloseHandle(job)
                job = None
        if job and not k.AssignProcessToJobObject(job, handle):
            k.CloseHandle(job)
            job = None
    except (OSError, AttributeError):
        job = None
    finally:
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
        ntdll.NtResumeProcess(handle)
    return job


def _job_limits():
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION, all zero."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("user_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
                    ("min_set", ctypes.c_size_t), ("max_set", ctypes.c_size_t), ("processes", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("process_memory", ctypes.c_size_t),
                    ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

    return Extended()


def hand_over(cmd):
    """This process ends and cmd runs in its place, for whoever started it
    (the desktop app holds the hub by its process). POSIX: exec, the same
    process, and the desktop app's leash (PR_SET_PDEATHSIG) carries over.
    Windows has no real exec: cmd runs as a child in a job that ends it when
    this process ends (the desktop app's Quit ends this one), and this
    process waits for it holding the GIL, so none of its other threads runs
    again. It ends with cmd's exit code. Never returns."""
    for f in (sys.stdout, sys.stderr):
        try:
            f.flush()
        except (AttributeError, OSError, ValueError):
            pass
    if not WINDOWS:
        os.execv(cmd[0], cmd)
    import ctypes
    from ctypes import wintypes
    out = [_std(f) for f in (sys.stdout, sys.stderr)]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out[0], stderr=out[1],
                            creationflags=SUSPENDED | _NO_WINDOW)
    job = job_start(proc, kill_on_close=True)  # noqa: F841  (open until this process ends)
    # PyDLL keeps the GIL through the call: the other threads stop here.
    wait = ctypes.PyDLL("kernel32").WaitForSingleObject
    wait.argtypes, wait.restype = (wintypes.HANDLE, wintypes.DWORD), wintypes.DWORD
    wait(int(proc._handle), 0xFFFFFFFF)
    os._exit(proc.wait() or 0)


def _std(f):
    """A stream for a child to write to: this one's, or nowhere."""
    try:
        f.fileno()
        return f
    except (AttributeError, OSError, ValueError):
        return subprocess.DEVNULL


def job_end(job):
    """End every process in the job."""
    try:
        _kernel32().TerminateJobObject(job, 1)
    except (OSError, AttributeError):
        pass


def job_close(job):
    try:
        _kernel32().CloseHandle(job)
    except (OSError, AttributeError):
        pass


# ---------- mpv's IPC server (TODO 74 item 3) ----------
# POSIX: a Unix socket file. Windows: a named pipe (\\.\pipe\<name>) — no
# file on disk, and a new client connection per open().
PIPE_PREFIX = "\\\\.\\pipe\\"


def runtime_file(name):
    """A file every process of this user on this computer finds at the same
    place: the user's private runtime dir on Linux, else the temp dir (per
    user on Windows and macOS; a shared /tmp gets the user id in the name)."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not WINDOWS and runtime and Path(runtime).is_dir():
        return Path(runtime) / name
    uid = getattr(os, "getuid", None)
    return Path(tempfile.gettempdir()) / (name if WINDOWS or uid is None else "%d-%s" % (uid(), name))


class locked_file:
    """`with locked_file(path) as f:` — the file (made 0600 when new) held
    by this process alone: another process opening it waits. `f.text` is
    what it holds; set `f.text` to replace it when the block ends. Raises
    OSError when the file can't be opened or locked."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        try:
            if WINDOWS:
                import msvcrt
                msvcrt.locking(self.fd, msvcrt.LK_LOCK, 1)  # byte 0; retries for 10 s, then OSError
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_EX)
            chunks = []
            while True:
                b = os.read(self.fd, 65536)
                if not b:
                    break
                chunks.append(b)
            self.text = self._was = b"".join(chunks).decode("utf-8", "replace")
        except BaseException:
            os.close(self.fd)
            raise
        return self

    def __exit__(self, kind, *rest):
        try:
            if kind is None and self.text != self._was:
                os.lseek(self.fd, 0, os.SEEK_SET)
                os.ftruncate(self.fd, 0)
                os.write(self.fd, self.text.encode("utf-8"))
        finally:
            if WINDOWS:
                import msvcrt
                os.lseek(self.fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            os.close(self.fd)  # closing drops a POSIX lock too


def ipc_address(name):
    """Where mpv's --input-ipc-server listens for session `name`: a socket
    in the user's private runtime dir (TODO 52h; /tmp only when
    $XDG_RUNTIME_DIR is unset or missing), a named pipe on Windows."""
    if WINDOWS:
        return Path(PIPE_PREFIX + name)
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    base = Path(runtime) if runtime and Path(runtime).is_dir() else Path("/tmp")
    return base / f"{name}.sock"


def ipc_ready(address):
    """Whether mpv may be listening yet: the socket file exists. A named
    pipe has no file to look at — connecting is the only test there."""
    return True if WINDOWS else address.exists()


def ipc_go(address):
    """Where skip-credits.lua leaves the episode picked in mpv: beside the
    marker, the same way on every system."""
    marker = ipc_marker(address)
    return marker.with_name(marker.name + ".go")


def ipc_eof(address):
    """Where skip-credits.lua notes an EOF or playback error when mpv ends:
    beside the marker, the same way on every system."""
    marker = ipc_marker(address)
    return marker.with_name(marker.name + ".eof")


def ipc_played(address):
    """Marker touched once playback actually begins (first time-pos seen):
    tells ani-cli's menu helper to quit instead of falling back to another
    mirror when mpv later exits."""
    marker = ipc_marker(address)
    return marker.with_name(marker.name + ".played")


def ipc_tried(address):
    """State file listing mirrors/qualities already tried in this ani-cli run
    so fallback never repeats a failed source."""
    marker = ipc_marker(address)
    return marker.with_name(marker.name + ".tried")


def ipc_opened(address):
    """Where skip-credits.lua says the episode is opened: its window is next."""
    marker = ipc_marker(address)
    return marker.with_name(marker.name + ".open")


def ipc_shown(address):
    """Where skip-credits.lua says the player's window is there."""
    marker = ipc_marker(address)
    return marker.with_name(marker.name + ".shown")


def ipc_kept(address):
    """Where keep-ready.lua says it hid instead of quitting (Decision 141)."""
    marker = ipc_marker(address)
    return marker.with_name(marker.name + ".kept")


def memory_free():
    """Bytes programs can still get without swapping, or None (unknown)."""
    try:
        if WINDOWS:
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            *((n, ctypes.c_ulonglong) for n in ("total", "free", "a", "b", "c", "d", "e"))]
            s = Status(length=ctypes.sizeof(Status))
            return s.free if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)) else None
        with open("/proc/meminfo", encoding="ascii") as f:
            return next((int(line.split()[1]) * 1024 for line in f if line.startswith("MemAvailable:")), None)
    except (OSError, ValueError, AttributeError):
        return None


def ipc_marker(address):
    """The skip-credits lua's "finished by the hotkey" marker file: beside
    the socket on POSIX; a pipe can't have a file beside it, so on Windows
    it sits in the temp dir under the pipe's name."""
    if WINDOWS:
        name = str(address)
        name = name[len(PIPE_PREFIX):] if name.startswith(PIPE_PREFIX) else Path(name).name
        return Path(tempfile.gettempdir()) / (name + ".skip")
    return Path(str(address) + ".skip")


def ipc_remove(address):
    """Clean up after a session: the socket file (a pipe vanishes with mpv)."""
    if not WINDOWS:
        address.unlink(missing_ok=True)


def ipc_exchange(address, payload, timeout):
    """Send one request line to mpv and return the bytes it answered, up to
    and including its reply line. mpv may send event lines first (it tells
    every client about a seek); they are read past (TODO 149). Every failure is an OSError (missing socket/pipe,
    refused, timed out), the one error the watcher treats as "not there"."""
    if WINDOWS:
        return _pipe_exchange(str(address), payload, timeout)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(address))
        s.sendall(payload)
        return _read_reply(s.recv)
    finally:
        s.close()


def _read_reply(read):
    """Read until a whole line that isn't an mpv event, or the end."""
    buf = b""
    while True:
        lines = buf.split(b"\n")
        if any(not _is_event(line) for line in lines[:-1]):
            return buf
        chunk = read(4096)
        if not chunk:
            return buf
        buf += chunk


def _is_event(line):
    try:
        msg = json.loads(line)
    except ValueError:
        return False
    return isinstance(msg, dict) and "event" in msg


def _pipe_open(path, timeout):
    """Connect to mpv's pipe. mpv keeps one free end for the next client and
    makes a new one only after a client took it, so a second client right
    behind the first (the watcher and the skip ranges, a phone button) finds
    it busy — Python says EINVAL for ERROR_PIPE_BUSY — or briefly gone.
    Each is tried again; FileNotFoundError stays what mpv not being there
    (yet, or any more) looks like, after a short wait."""
    start = time.monotonic()
    while True:
        try:
            return open(path, "r+b", buffering=0)
        except FileNotFoundError:
            if time.monotonic() - start >= 0.25:
                raise
        except OSError as e:
            if e.errno != errno.EINVAL or time.monotonic() - start >= timeout:
                raise
        time.sleep(0.01)


def _pipe_exchange(path, payload, timeout):
    """A pipe read has no timeout, so the exchange runs on its own thread,
    which also owns (and closes) the handle: if mpv never answers, the
    caller gets TimeoutError and the stuck thread ends with mpv."""
    f = _pipe_open(path, timeout)
    result = {}

    def run():
        try:
            f.write(payload)
            result["buf"] = _read_reply(f.read)
        except OSError as e:
            result["err"] = e
        finally:
            f.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"mpv did not answer on {path} within {timeout} s")
    if "err" in result:
        raise result["err"]
    return result["buf"]


# ---------- the desktop around the hub (TODO 74 items 7, 9, 10, 12) ----------

def open_external(target):
    """Open a folder in the file manager or a URL in the default browser."""
    if WINDOWS:
        try:
            # Whoever opens it (Explorer, the browser) may come to the front.
            _count_as_used().AllowSetForegroundWindow(-1)
        except (OSError, AttributeError):
            pass  # it opens all the same, only behind the app
        os.startfile(target)
        return
    if os.path.isdir(target) and _show_in_file_manager(target):
        return
    subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, **detached())


# The desktop's file manager answers here (Dolphin, Nautilus, Thunar, Nemo…).
# xdg-open follows the folder's default app, and a terminal can claim that
# (kitty-open.desktop opened show folders in kitty), so a folder asks the
# file manager first and only falls back to xdg-open when none answers.
_FILE_MANAGER = ("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1",
                 "org.freedesktop.FileManager1.ShowFolders")


def _show_in_file_manager(folder):
    """Ask the session's file manager to show a folder; False when there
    is none (no D-Bus tool, no session bus, no FileManager1 service)."""
    dest, obj, method = _FILE_MANAGER
    uri = Path(os.path.abspath(folder)).as_uri()  # quoted: no ' or , left
    if shutil.which("gdbus"):
        cmd = ["gdbus", "call", "--session", "--dest", dest, "--object-path", obj,
               "--method", method, f"['{uri}']", ""]
    elif shutil.which("dbus-send"):
        cmd = ["dbus-send", "--session", "--print-reply", f"--dest={dest}", obj,
               method, f"array:string:{uri}", "string:"]
    else:
        return False
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=10)
    except subprocess.TimeoutExpired:
        return True  # a file manager is still starting up: it will show it
    except OSError:
        return False
    return done.returncode == 0


# Where Chromium-family browsers install on Windows (they're rarely on
# PATH there), in the same preference order as config.APP_BROWSERS; Edge
# comes with Windows, so an app window is almost always possible.
_WINDOWS_BROWSERS = (
    ("LOCALAPPDATA", "Chromium", "Application", "chrome.exe"),
    ("PROGRAMFILES", "Chromium", "Application", "chrome.exe"),
    ("PROGRAMFILES", "Google", "Chrome", "Application", "chrome.exe"),
    ("PROGRAMFILES(X86)", "Google", "Chrome", "Application", "chrome.exe"),
    ("LOCALAPPDATA", "Google", "Chrome", "Application", "chrome.exe"),
    ("PROGRAMFILES", "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
    ("LOCALAPPDATA", "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
    ("PROGRAMFILES", "imput", "Helium", "Application", "chrome.exe"),
    ("LOCALAPPDATA", "imput", "Helium", "Application", "chrome.exe"),
    ("PROGRAMFILES(X86)", "Microsoft", "Edge", "Application", "msedge.exe"),
    ("PROGRAMFILES", "Microsoft", "Edge", "Application", "msedge.exe"),
    ("LOCALAPPDATA", "Thorium", "Application", "thorium.exe"),
    ("PROGRAMFILES", "Thorium", "Application", "thorium.exe"),
    ("PROGRAMFILES", "Thorium", "thorium.exe"),
    ("LOCALAPPDATA", "Vivaldi", "Application", "vivaldi.exe"),
    ("PROGRAMFILES", "Vivaldi", "Application", "vivaldi.exe"),
)


def _count_as_used():
    """Windows gives the front only to programs the user just worked with, and
    that is the app's window, not the hub or what it starts: a full-screen
    episode opened behind the app, and so did a folder. An input event of the
    hub's own, one that does nothing, counts as "just worked with". Returns
    user32, a handle of our own: windll's is shared, argtypes and all."""
    import ctypes
    user32 = ctypes.WinDLL("user32")
    # INPUT is 40 bytes on 64-bit Windows, 28 on 32-bit; all zero: a mouse that moved by nothing.
    size = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    user32.SendInput(1, ctypes.create_string_buffer(size), size)
    return user32


def bring_to_front(window):
    """Windows: put this window in front, with the keyboard. True when it is.
    Where _count_as_used isn't enough, the hub joins the front window's input
    for a moment."""
    if not WINDOWS or not window:
        return False
    import ctypes
    from ctypes import wintypes
    user32 = _count_as_used()
    user32.GetForegroundWindow.restype = wintypes.HWND
    for name in ("SetForegroundWindow", "BringWindowToTop", "IsWindow"):
        getattr(user32, name).argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]

    def front():
        return user32.GetForegroundWindow() == window

    if not user32.IsWindow(window):
        return False
    if front():
        return True
    user32.SetForegroundWindow(window)
    if front():
        return True
    me = ctypes.WinDLL("kernel32").GetCurrentThreadId()
    other = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    joined = other and other != me and user32.AttachThreadInput(me, other, True)
    try:
        user32.BringWindowToTop(window)
        user32.SetForegroundWindow(window)
    finally:
        if joined:
            user32.AttachThreadInput(me, other, False)
    return front()


def window_in_front(window):
    """Windows: True or False, or None when that window is gone."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32")
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.GetForegroundWindow.restype = wintypes.HWND
    if not user32.IsWindow(window):
        return None
    return user32.GetForegroundWindow() == window


# The taskbar identity of the app's window, its shortcuts and its toasts
# (desktop/src/windows.rs APP_ID, notify.WINDOWS_APP_ID).
WINDOWS_APP_ID = "AnimeHub"
_app_icons = {}  # (file, pixels) -> icon handle, made once: Windows frees them with the hub


def _app_icon(exe, pixels):
    """The app's icon at exactly this size: the program's own drawing for it,
    or (a checkout has no AnimeHub.exe) the web app's picture scaled down."""
    import ctypes
    from ctypes import wintypes
    if (exe, pixels) in _app_icons:
        return _app_icons[exe, pixels]
    user32 = ctypes.WinDLL("user32")
    icon = wintypes.HICON()
    if exe and os.path.isfile(exe):
        user32.PrivateExtractIconsW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                                ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
        user32.PrivateExtractIconsW.restype = wintypes.UINT
        user32.PrivateExtractIconsW(str(exe), 0, pixels, pixels, ctypes.byref(icon), None, 1, 0)
    if not icon.value:
        data = (Path(__file__).resolve().parent.parent / "web" / "icon-192.png").read_bytes()
        user32.CreateIconFromResourceEx.argtypes = [ctypes.c_char_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
                                                    ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.CreateIconFromResourceEx.restype = wintypes.HICON
        icon.value = user32.CreateIconFromResourceEx(data, len(data), True, 0x30000, pixels, pixels, 0)
    if icon.value:
        _app_icons[exe, pixels] = icon.value
    return icon.value


def _window_texts(window, texts):
    """Write a window's taskbar properties, {number: text} of the
    System.AppUserModel set. IPropertyStore by hand: Python has no COM."""
    import ctypes
    import uuid
    from ctypes import wintypes

    class Key(ctypes.Structure):
        _fields_ = [("group", ctypes.c_byte * 16), ("number", wintypes.DWORD)]

    class Text(ctypes.Structure):  # PROPVARIANT, as far as a text needs it
        _fields_ = [("kind", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3), ("text", ctypes.c_wchar_p),
                    ("rest", ctypes.c_void_p)]

    def guid(text):
        return (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)

    ole32, shell32 = ctypes.WinDLL("ole32"), ctypes.WinDLL("shell32")
    shell32.SHGetPropertyStoreForWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    joined = ole32.CoInitializeEx(None, 2) >= 0  # this thread's own; an error means it already has one
    try:
        store = ctypes.c_void_p()
        if shell32.SHGetPropertyStoreForWindow(window, guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"), ctypes.byref(store)) < 0:
            return False
        table = ctypes.cast(ctypes.cast(store, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])
        set_value = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(Key), ctypes.POINTER(Text))(table[6])
        commit = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(table[7])
        try:
            app_model = guid("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3")
            done = [set_value(store, ctypes.byref(Key(app_model, number)), ctypes.byref(Text(31, text=text)))  # VT_LPWSTR
                    for number, text in texts.items()]
            return commit(store) >= 0 and min(done) >= 0
        finally:
            release(store)
    finally:
        if joined:
            ole32.CoUninitialize()


def dress_window(window, exe=None):
    """Windows: another program's window (mpv's) belongs to Anime Hub: one
    button in the taskbar with the app, and the app's icon in its title bar.
    `exe`: AnimeHub.exe, where there is one. True when all of it worked."""
    if not WINDOWS or not window:
        return False
    import ctypes
    from ctypes import wintypes
    texts = {5: WINDOWS_APP_ID}
    if exe and os.path.isfile(exe):  # what a pin of this window starts; the id comes last, it makes the taskbar look
        texts = {2: f'"{exe}"', 4: "Anime Hub", 3: f"{exe},0", **texts}
    ok = _window_texts(window, texts)
    user32 = ctypes.WinDLL("user32")
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_void_p,
                                           wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
    dpi = user32.GetDpiForWindow(window) or 96
    for kind, metric in ((0, 49), (1, 11)):  # ICON_SMALL and SM_CXSMICON, ICON_BIG and SM_CXICON
        icon = _app_icon(str(exe) if exe else None, user32.GetSystemMetricsForDpi(metric, dpi))
        # WM_SETICON; a player that is stuck gets half a second, no more
        ok = bool(icon and user32.SendMessageTimeoutW(window, 0x80, kind, icon, 2, 500, None)) and ok
    return ok


def app_browsers(names):
    """Chromium-family browsers that can open an app-mode window, best
    first: the given names on PATH, then (Windows) the usual install dirs."""
    found = [exe for exe in map(shutil.which, names) if exe]
    if WINDOWS:
        for var, *rel in _WINDOWS_BROWSERS:
            exe = os.path.join(os.environ.get(var) or "", *rel)
            if os.path.isabs(exe) and os.path.isfile(exe):
                found.append(exe)
    return list(dict.fromkeys(found))


def folder_name(name):
    """A show's title as one folder name. Windows and Android's shared storage
    (FUSE/exFAT) refuse < > : " \\ | ? * (a lot of titles have a colon), and a
    trailing dot or space vanishes from the name, so the path no longer finds
    the folder. A Windows device name (CON, NUL, COM1, "aux.txt", …) is no
    folder there at all, so it gets a leading "_"; "." and ".." (anywhere)
    would be the folder itself or its parent, so they become "_"."""
    if WINDOWS or ANDROID:
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name).rstrip(" .")
        if WINDOWS and name.split(".", 1)[0].rstrip(" ").upper() in WINDOWS_DEVICE_NAMES:
            name = "_" + name
    else:
        name = re.sub(r"[/\x00]", " ", name)
    return "_" if name in (".", "..") else name


WINDOWS_DEVICE_NAMES = frozenset(["CON", "PRN", "AUX", "NUL"] + ["COM%d" % i for i in range(1, 10)]
                                 + ["LPT%d" % i for i in range(1, 10)])


def check_folder_name(name):
    """Validate one folder name typed by the user in the folder picker.
    Returns the stripped name or raises ValueError with a UI-ready reason."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Enter a folder name.")
    if name in (".", ".."):
        raise ValueError("Choose a different folder name.")
    if "/" in name or "\\" in name:
        raise ValueError("Folder names can't contain / or \\.")
    if any(ord(c) < 32 for c in name):
        raise ValueError("Folder name has an unsupported character.")
    if WINDOWS or ANDROID:
        if re.search(r'[<>:"|?*]', name):
            raise ValueError('Folder names can\'t contain < > : " | ? *.')
        if name.endswith("."):
            raise ValueError("Folder names can't end with a dot.")
        if WINDOWS and name.split(".", 1)[0].rstrip(" ").upper() in WINDOWS_DEVICE_NAMES:
            raise ValueError(f'"{name}" is a reserved name on Windows.')
    return name


def mpv_conf_files():
    """Where mpv looks for the user's mpv.conf, whether or not it's there."""
    home = Path.home()
    if os.environ.get("MPV_HOME"):
        return [Path(os.environ["MPV_HOME"]) / "mpv.conf"]
    if WINDOWS:
        dirs = [Path(os.environ["APPDATA"]) / "mpv"] if os.environ.get("APPDATA") else []
        exe = shutil.which("mpv")
        if exe:  # a portable mpv keeps its config beside it
            dirs.insert(0, Path(exe).resolve().parent / "portable_config")
        dirs.append(Path(os.environ.get("SCOOP") or home / "scoop") / "apps" / "mpv" / "current" / "portable_config")
    else:
        base = os.environ.get("XDG_CONFIG_HOME")
        dirs = [(Path(base) if base and os.path.isabs(base) else home / ".config") / "mpv", home / ".mpv"]
    return [d / "mpv.conf" for d in dirs]


def mpv_conf_sets(option):
    """True when the user's mpv.conf sets `option` (a commented line doesn't count)."""
    line = re.compile(r"^\s*(?:--)?%s\s*(?:=|$)" % re.escape(option), re.M)
    for path in mpv_conf_files():
        try:
            if line.search(path.read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            continue
    return False


def pictures_dir():
    """The user's pictures folder, which needn't exist yet. Its name changes
    with the language (Bilder, Images) and Windows can move it into OneDrive,
    so ask the system. Linux: a folder set to the home folder itself means
    the desktop has it switched off."""
    home = Path.home()
    if WINDOWS:
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x27, None, 0, buf) == 0 and buf.value:  # CSIDL_MYPICTURES
                return Path(buf.value)
        except (OSError, AttributeError):
            pass
        return home / "Pictures"
    base = os.environ.get("XDG_CONFIG_HOME")
    base = Path(base) if base and os.path.isabs(base) else home / ".config"
    try:
        text = (base / "user-dirs.dirs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    m = re.search(r'^\s*XDG_PICTURES_DIR="(.*)"', text, re.M)
    value = m.group(1).replace("${HOME}", "$HOME").replace("$HOME", str(home)) if m else ""
    path = Path(value)
    return path if path.is_absolute() and path != home else home / "Pictures"


# The phone's own storage, as the Android app sees it with file access (Decision 88).
ANDROID_STORAGE = Path("/storage/emulated/0")


def browse_start():
    """Where the folder picker opens with no folder chosen yet."""
    return ANDROID_STORAGE if ANDROID else Path.home()


def browse_places():
    """The folder picker's shortcuts (Decision 32): Home plus where other
    disks show up — /mnt, /media, /run/media/$USER on Linux, the drive
    letters on Windows. Only folders that exist are offered. Android: the
    phone's storage and any SD card (/storage/XXXX-XXXX)."""
    home = Path.home()
    if ANDROID:
        cards = []
        try:
            cards = sorted(p for p in Path("/storage").iterdir() if p.name not in ("emulated", "self"))
        except OSError:
            pass
        return [("Phone", ANDROID_STORAGE)] + [("SD card", p) for p in cards if p.is_dir()]
    if WINDOWS:
        places = [("Home", home)] + [(f"{d}:", Path(f"{d}:\\")) for d in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
    else:
        user = os.environ.get("USER") or home.name
        places = [("Home", home), ("/mnt", Path("/mnt")), ("/media", Path("/media")),
                  (f"/run/media/{user}", Path("/run/media") / user)]
    return [(label, p) for label, p in places if p.is_dir()]


def space_free_path(path):
    """`path` spelled without whitespace or glob characters, for flags that
    get split on whitespace (ANI_CLI_PLAYER_FLAGS), or None. POSIX: a
    symlink in the private runtime dir. Windows: the 8.3 short name
    (symlinks need admin rights there); None when the disk has no short
    names."""
    bad = re.compile(r"[\s*?\[]")
    path = str(path)
    if not bad.search(path):
        return path
    if WINDOWS:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(path, buf, len(buf))
        short = buf.value if 0 < n < len(buf) else ""
        return short if short and not bad.search(short) else None
    run = os.environ.get("XDG_RUNTIME_DIR")
    # The whole path's hash keeps two same-named files apart; the name's own
    # spaces become "_" (the extension stays: mpv reads .lua by it).
    tag = hashlib.sha1(path.encode("utf-8", "surrogateescape")).hexdigest()[:10]
    link = Path(run or "") / ("anime-hub-%s-%s" % (tag, bad.sub("_", Path(path).name)))
    if not run or bad.search(str(link)):
        return None
    try:
        if not (link.is_symlink() and os.readlink(link) == path):
            link.unlink(missing_ok=True)
            link.symlink_to(path)
    except OSError:
        return None
    return str(link)


# ---------- shell scripts: ani-cli (TODO 74 items 4 and 6) ----------
# ani-cli is a POSIX shell script. Windows runs it in Git for Windows' bash
# (Scoop's ani-cli does the same); WSL's C:\Windows\System32\bash.exe would
# run it inside Linux, away from the Windows mpv, so it is never used.

def find_script(name):
    """A program on PATH by its bare name. Windows: a shell script has no
    .exe/.cmd extension, which shutil.which doesn't look for there, so
    PATH and Scoop's app folder are searched for the bare name first; a
    shim (ani-cli.cmd / .exe) is the fallback. Scoop's own sh shim
    (<scoop>\\shims\\ani-cli) is followed to the script it starts, which is
    the file the hub reads for its feature check."""
    if not WINDOWS:
        return shutil.which(name)
    dirs = os.environ.get("PATH", "").split(os.pathsep)
    dirs.append(str(scoop_root() / "apps" / name / "current"))
    for d in dirs:
        p = os.path.join(d, name)
        if d and os.path.isfile(p):
            real = Path(d).parent / "apps" / name / "current" / name
            if Path(d).name.lower() == "shims" and real.is_file():
                return str(real)
            return p
    return shutil.which(name)


def find_program(name):
    """A program on PATH. Windows: the .exe first — PATHEXT puts .COM ahead,
    and mpv ships an mpv.com console stub beside mpv.exe, which Settings
    then showed (playback itself always started mpv.exe)."""
    if WINDOWS:
        return shutil.which(name + ".exe") or shutil.which(name)
    return shutil.which(name)


def git_bash():
    """Git for Windows' bash.exe, or None."""
    cands = []
    git = shutil.which("git")
    if git:
        cands.append(Path(git).resolve().parent.parent / "bin" / "bash.exe")  # <Git>\cmd\git.exe
    for var, *rel in (("PROGRAMFILES", "Git"), ("PROGRAMW6432", "Git"), ("LOCALAPPDATA", "Programs", "Git")):
        if os.environ.get(var):
            cands.append(Path(os.environ[var], *rel, "bin", "bash.exe"))
    cands.append(scoop_root() / "apps" / "git" / "current" / "bin" / "bash.exe")
    return next((str(c) for c in cands if c.is_file()), None)


def script_needs(tools):
    """Which of `tools` a shell script can't reach, named as the user would
    install them. Windows: ani-cli runs in Git for Windows' bash, which
    carries curl, sed and grep itself (they aren't on PATH there), so only
    Git for Windows can be missing."""
    if WINDOWS:
        return [] if git_bash() else ["Git for Windows"]
    return [t for t in tools if not find_program(t)]


def script_argv(exe):
    """How to start `exe`: by itself, or on Windows a shell script through
    Git for Windows' bash (FileNotFoundError, worded for the user, when
    there is none)."""
    if not WINDOWS or os.path.splitext(exe)[1].lower() in (".exe", ".cmd", ".bat", ".com"):
        return [exe]
    bash = git_bash()
    if not bash:
        raise FileNotFoundError("Git for Windows was not found — ani-cli runs in its bash. "
                                "Install Git for Windows, then try again.")
    return [bash, exe]


def shell_path(path):
    """A path as a shell script gets it: unchanged on POSIX; with forward
    slashes on Windows (C:/Users/…), which Git Bash and Windows programs
    both read."""
    return str(path).replace("\\", "/") if WINDOWS else str(path)


def script_env():
    """Extra environment for a shell script run. Windows: Git Bash rewrites
    arguments that look like POSIX paths before a Windows program (mpv)
    gets them; the hub's mpv flags are Windows paths already and must
    reach mpv untouched."""
    return {"MSYS2_ARG_CONV_EXCL": "--input-ipc-server=;--script="} if WINDOWS else {}


# ---------- Windows sets itself up (Decision 87) ----------
# The tools come from Scoop (scoop.sh), which installs into the user's own
# folder without admin rights. A program installed while the hub runs is on
# the PATH Windows keeps for the user, not on the one this process started
# with, so the hub reads that PATH again after each step.

def scoop_root():
    """Where Scoop lives: %SCOOP% when the user moved it, else ~/scoop."""
    return Path(os.environ.get("SCOOP") or Path.home() / "scoop")


def scoop_script():
    """Scoop's own scoop.ps1, or None when Scoop isn't installed."""
    root = scoop_root()
    for p in (root / "apps" / "scoop" / "current" / "bin" / "scoop.ps1", root / "shims" / "scoop.ps1"):
        if p.is_file():
            return str(p)
    return None


def powershell():
    """Windows PowerShell, which every Windows since 7 carries, or None."""
    if not WINDOWS:
        return None
    builtin = Path(os.environ.get("SYSTEMROOT") or r"C:\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return str(builtin) if builtin.is_file() else shutil.which("powershell.exe")


def is_admin():
    """Windows: this process runs with admin rights (Scoop's installer wants
    to be told)."""
    if not WINDOWS:
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (OSError, AttributeError):
        return False


def stored_path_dirs():
    """Windows: the folders on the PATH Windows keeps for this user and for
    the PC (the registry), with %VARS% filled in. Elsewhere []."""
    if not WINDOWS:
        return []
    import winreg
    out = []
    for hive, key in ((winreg.HKEY_CURRENT_USER, "Environment"),
                      (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
        try:
            with winreg.OpenKey(hive, key) as k:
                value = winreg.QueryValueEx(k, "Path")[0]
        except OSError:
            continue
        out += [winreg.ExpandEnvironmentStrings(d) for d in str(value).split(os.pathsep) if d.strip()]
    return out


def refresh_path(more=None):
    """Put folders this process doesn't know yet on its PATH: Windows' stored
    PATH, Scoop's shims and Scoop's mpv (which has no shim), plus `more`.
    Only folders that exist, each once, after what is there. Returns the
    folders added. Does nothing off Windows unless `more` is given."""
    root = scoop_root()
    wanted = list(more or [])
    if WINDOWS:
        wanted += stored_path_dirs() + [str(root / "shims"), str(root / "apps" / "mpv" / "current")]
    have = os.environ.get("PATH", "").split(os.pathsep)
    seen = {os.path.normcase(os.path.normpath(d)) for d in have if d}
    added = []
    for d in wanted:
        key = os.path.normcase(os.path.normpath(d))
        if d and key not in seen and os.path.isdir(d):
            seen.add(key)
            added.append(d)
    if added:
        os.environ["PATH"] = os.pathsep.join([d for d in have if d] + added)
    return added


def start_menu_folder():
    """Windows: the user's Start menu "Programs" folder, or None."""
    if not WINDOWS:
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x02, None, 0, buf) == 0 and buf.value:  # CSIDL_PROGRAMS
            return Path(buf.value)
    except (OSError, AttributeError):
        pass
    base = os.environ.get("APPDATA")
    return Path(base, "Microsoft", "Windows", "Start Menu", "Programs") if base else None


SHORTCUT = "Anime Hub.lnk"
_SHORTCUT_PS = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:ANIME_HUB_LNK); "
                "$s.TargetPath = $env:ANIME_HUB_EXE; $s.WorkingDirectory = (Split-Path $env:ANIME_HUB_EXE); "
                "$s.IconLocation = $env:ANIME_HUB_EXE + ',0'; "
                "$s.Description = 'Your anime library, AniList sync and mpv playback'; $s.Save()")


def add_start_menu(exe, folder=None):
    """Windows: an "Anime Hub" shortcut to `exe` in the Start menu (or in
    `folder`). True when the shortcut is there afterwards. The paths travel
    in the environment, so no quoting can break on a folder's name."""
    folder = Path(folder) if folder else start_menu_folder()
    shell = powershell()
    if not folder or not shell:
        return False
    link = folder / SHORTCUT
    try:
        folder.mkdir(parents=True, exist_ok=True)
        subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _SHORTCUT_PS],
                       env={**os.environ, "ANIME_HUB_LNK": str(link), "ANIME_HUB_EXE": str(exe)},
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=60, **quiet())
    except (OSError, subprocess.SubprocessError):
        return False
    return link.is_file()


# ---------- network adapters: the VPN check (TODO 74 item 8) ----------

def windows_adapters():
    """Windows only: [(friendly name, description, up)] for every network
    adapter, from GetAdaptersAddresses (iphlpapi) — no PowerShell, which
    takes about a second per call. Raises OSError when the call fails."""
    import ctypes
    from ctypes import wintypes

    class Adapter(ctypes.Structure):
        pass

    # The leading fields of IP_ADAPTER_ADDRESSES — the struct only grows at
    # the end, so reading this prefix through the pointer is safe.
    Adapter._fields_ = [
        ("Length", wintypes.ULONG), ("IfIndex", wintypes.DWORD),
        ("Next", ctypes.POINTER(Adapter)), ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.c_void_p), ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p), ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", ctypes.c_wchar_p), ("Description", ctypes.c_wchar_p),
        ("FriendlyName", ctypes.c_wchar_p), ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wintypes.ULONG), ("Flags", wintypes.ULONG),
        ("Mtu", wintypes.ULONG), ("IfType", wintypes.ULONG), ("OperStatus", ctypes.c_int),
    ]
    skip = 0x2 | 0x4 | 0x8  # GAA_FLAG_SKIP_ANYCAST | _MULTICAST | _DNS_SERVER
    size = wintypes.ULONG(16384)
    for _ in range(3):
        buf = ctypes.create_string_buffer(size.value)
        rc = ctypes.windll.iphlpapi.GetAdaptersAddresses(0, skip, None, buf, ctypes.byref(size))
        if rc != 111:  # ERROR_BUFFER_OVERFLOW: size now holds what it needs
            break
    if rc != 0:
        raise OSError(f"GetAdaptersAddresses failed ({rc})")
    out = []
    p = ctypes.cast(buf, ctypes.POINTER(Adapter))
    while p:
        a = p.contents
        out.append((a.FriendlyName or "", a.Description or "", a.OperStatus == 1))  # IfOperStatusUp
        p = a.Next
    return out
