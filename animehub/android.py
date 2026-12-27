"""The Android app (Decision 88): the hub runs inside the app, and ani-cli
runs in the user's Termux.

An Android app can't start Termux's programs, but Termux takes jobs from
other apps (RUN_COMMAND). So each ani-cli run becomes one Termux job: the
helper scripts the hub wrote (the menu helper, the player stand-in) are
recreated in a Termux temp folder, ani-cli runs there with the hub's
settings, and the files it wrote come back. The hub's callers get an object
that behaves like the Popen they always had. The app holds no provider
code: ani-cli does the finding, as on the PC (Decision 1).

Its spots elsewhere check system.ANDROID; tests swap `transport` for a
fake Termux that runs the job with the local bash."""

import base64
import binascii
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .config import config

# The app's own page carries this secret as a cookie (Decision 88): any app
# on the phone can reach 127.0.0.1, only AnimeHub's WebView has the key. A
# new one each start, from the app (animehub_start.run).
APP_COOKIE = "animehub_app"


def app_key():
    return os.environ.get("ANIMEHUB_APP_KEY", "")


TERMUX_PREFIX = "/data/data/com.termux/files/usr"
# What a hub-written script's "#!/bin/sh" becomes in Termux: Android has no
# /bin/sh, and a RUN_COMMAND job can't count on termux-exec to fix it.
TERMUX_SH = TERMUX_PREFIX + "/bin/sh"
BRIDGE_CLASS = "io.github.elias8832.animehub.TermuxBridge"
JOB_TIMEOUT = 180  # ani-cli's own startup limit is 90 s; this is the backstop
FETCH_TIMEOUT = 10

# The fixes, in the words the page shows. ani-cli's die() style (bold red)
# so anicli_message picks them out of the job's stderr.
NO_TERMUX = ("Watching online needs Termux with ani-cli. Install Termux from F-Droid or GitHub "
             "(not the Play Store), then run in it: pkg upgrade -y && pkg install -y ani-cli")
NO_ANICLI = "ani-cli isn't installed in Termux yet. Run in Termux: pkg upgrade -y && pkg install -y ani-cli"
NOT_ALLOWED = ("Termux doesn't let other apps use it yet. Run in Termux: mkdir -p ~/.termux && echo "
               "allow-external-apps=true >> ~/.termux/termux.properties && termux-reload-settings")
NOT_STARTED = "Android didn't let Termux start. Open Termux once, then try again."
NO_PERMISSION = ("AnimeHub may not use Termux yet. Allow it in Android's settings: Apps → AnimeHub → "
                 "Permissions → Run commands in Termux environment.")


def _java_transport(script, timeout):
    from java import jclass  # Chaquopy, only inside the app
    bridge = jclass(BRIDGE_CLASS)
    rid = bridge.run(script)
    got = False
    try:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r = bridge.result(rid)
            if r is not None:
                got = True
                out, err, rc, msg = (str(x) for x in r)
                return int(rc), out, err, msg
            time.sleep(0.1)
        return -1, "", "", "Termux did not answer within %d s" % timeout
    finally:
        if not got:
            bridge.drop(rid)


# (script, timeout) → (exit code, stdout, stderr, Termux's error text).
transport = _java_transport


def termux_error(msg, err=""):
    """Termux's own refusal, in the page's words; "" when there was none."""
    m = (msg + " " + err).lower()
    if "allow-external-apps" in m:
        return NOT_ALLOWED
    if "no-permission" in m or "permission denial" in m or "securityexception" in m:
        return NO_PERMISSION
    if "no-termux" in m or "unable to start service" in m or "not found" in m and "termux" in m:
        return NO_TERMUX
    if "not allowed to start service" in m or "background start" in m:
        return NOT_STARTED
    if "did not answer" in m:
        return msg
    return ""


def _red(text):
    return ("\x1b[1;31m%s\x1b[0m\n" % text).encode()


def _q(s):
    return shlex.quote(str(s))


def _ours(value):
    """A file the hub made for this run: its data folder or temp files."""
    try:
        p = Path(value)
        if not p.is_absolute():
            return False
        p = p.resolve()
    except (OSError, ValueError):
        return False
    for root in (config.DATA, Path(tempfile.gettempdir())):
        try:
            p.relative_to(Path(root).resolve())
            return True
        except (OSError, ValueError):
            pass
    return False


_ENV_KEY_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_READONLY_SCRIPTS = frozenset({"anicli-menu.sh", "anicli-mpv-phone.sh", "ffmpeg"})


def job_script(args, env, want_stdout, run=None):
    """The bash script one ani-cli run becomes, and [(local path, name)]
    of the files to bring back. `run(argv)` gives the lines that start
    ani-cli instead of the plain run (a download, TermuxDownload)."""
    lines = ['T=$(mktemp -d "${TMPDIR:-/tmp}/animehub.XXXXXX") || exit 97', 'cd "$T"']
    files = []
    idx = 0
    for k, v in env.items():
        if not (k.startswith("ANI_CLI_") or k.startswith("HUB_ANICLI_") or k == "TERM"):
            continue  # the app's own environment means nothing in Termux
        if not _ENV_KEY_RE.match(k):
            continue
        if not _ours(v) or Path(v).is_dir():  # a folder (where a download goes) is a place, not a file to send
            lines.append("export %s=%s" % (k, _q(v)))
            continue
        # Keep the file's name: ani-cli picks its player by it (*mpv*).
        idx += 1
        base = os.path.basename(str(v))
        name = "%d-%s" % (idx, base)
        try:
            data = Path(v).read_bytes() if Path(v).is_file() else b""
        except OSError:
            data = b""
        if data:
            data = re.sub(rb"\A#!/bin/sh\b", b"#!" + TERMUX_SH.encode(), data)
            lines.append("printf %%s %s | base64 -d > %s && chmod +x %s" % (
                _q(base64.b64encode(data).decode()), _q(name), _q(name)))
        if base not in _READONLY_SCRIPTS:
            files.append((str(v), name))
        lines.append('export %s="$T/"%s' % (k, _q(name)))
    lines.append('command -v ani-cli >/dev/null || { echo "@@NOANICLI"; cd /; rm -rf "$T"; exit 0; }')
    argv = " ".join(_q(a) for a in args)
    if run is None:
        lines.append('ani-cli %s </dev/null >"$T/@stdout" 2>"$T/@stderr"; echo "@@RC $?"' % argv)
    else:
        lines.extend(run(argv))
    back = files + ([(None, "@stdout")] if want_stdout else []) + [(None, "@stderr")]
    for _, name in back:
        lines.append('if [ -e %s ]; then echo %s; base64 -w0 %s; echo; fi' % (
            _q(name), _q("@@FILE " + name), _q(name)))
    lines.append('cd /; rm -rf "$T"')
    return "\n".join(lines), files


def parse_job(out):
    """(ani-cli's exit code or None, {name: bytes}, ani-cli missing)."""
    m = re.search(r"^@@RC (-?\d+)$", out, re.M)
    files = {}
    for name, b64 in re.findall(r"^@@FILE (\S+)\n([A-Za-z0-9+/=]*)$", out, re.M):
        try:
            files[name] = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            pass
    return (int(m[1]) if m else None), files, "@@NOANICLI" in out


class TermuxRun:
    """One ani-cli run in Termux, shaped like the Popen anicli_spawn used
    to return. pid is None, so stop_process_group falls back to
    send_signal, which can't reach a Termux job: it ends by itself."""

    def __init__(self, args, env, stdout, stderr):
        self.pid = None
        self.hub_pty = None
        self.hub_job = None
        self.returncode = None
        self._code = 1
        self._stdout, self._stderr = stdout, stderr
        self._out = self._err = b""
        self._done = threading.Event()
        want = stdout is not subprocess.DEVNULL and stdout is not None
        script, self._files = job_script(args, env, want)
        threading.Thread(target=self._run, args=(script,), daemon=True, name="termux-job").start()

    def _run(self, script):
        try:
            self._finish(*transport(script, JOB_TIMEOUT))
        except Exception as e:  # the hub's callers must always see an end
            self._err = _red("Termux could not be asked: %s" % e)
            self._code = 1
        finally:
            try:
                for target, data in ((self._stdout, self._out), (self._stderr, self._err)):
                    name = getattr(target, "name", None)
                    if isinstance(name, str) and data:  # the caller may have closed its handle already
                        with open(name, "ab") as f:
                            f.write(data)
            finally:
                # Only now "ended": callers read the files the moment poll() says so.
                self.returncode = self._code
                self._done.set()

    def _finish(self, rc, out, err, msg):
        code, files, missing = parse_job(out)
        for local, name in self._files:
            if name in files:
                tmp = f"{local}.{uuid.uuid4().hex}.tmp"
                try:
                    Path(tmp).write_bytes(files[name])
                    os.replace(tmp, local)
                except BaseException:
                    Path(tmp).unlink(missing_ok=True)
                    raise
        self._out = files.get("@stdout", b"")
        self._err = files.get("@stderr", b"")
        problem = NO_ANICLI if missing else termux_error(msg, err) if code is None else ""
        if problem:
            self._err += _red(problem)
        elif code is None:
            self._err += _red("Termux ended the job: %s" % ((msg or err).strip() or "no reason given"))
        self._code = code if code is not None else 1

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("ani-cli", timeout)
        return self.returncode

    def communicate(self, input=None, timeout=None):
        self.wait(timeout)
        return (self._out if self._stdout == subprocess.PIPE else None,
                self._err if self._stderr == subprocess.PIPE else None)

    def send_signal(self, sig):
        pass

    def terminate(self):
        pass

    def kill(self):
        pass


# ---- downloads to the phone (TODO 249) ----
# A download runs for minutes, so it can't be one plain job: the job's
# answer only comes at its end. ani-cli writes into the library folder on
# the phone's shared storage, where both Termux (termux-setup-storage) and
# the app (All files access) reach, and its output goes to a log beside
# the episode that the hub reads as it grows: the progress bar. Cancel is a
# stop file in the same place; the job watches for it and ends ani-cli's
# whole process group (yt-dlp, ffmpeg).

DL_TIMEOUT = 12 * 3600  # a film on a slow line; a stop file ends it after that
DL_POLL = 0.5
DL_CHECK_TIMEOUT = 12
DL_INSTALL_TIMEOUT = 300
DL_PREFIX = ".animehub-dl-"
# Termux packages yt-dlp as python-yt-dlp (there is no plain "yt-dlp" pkg);
# ffmpeg is needed by yt-dlp to mux HLS streams and by ani-cli for separate audio.
DL_PKG_CMD = "pkg install -y python-yt-dlp ffmpeg"
NO_STORAGE = ("Termux can't save into your library folder yet. Run in Termux: termux-setup-storage "
              "and allow it, then try again.")
NO_DL_TOOLS = "Downloads need yt-dlp and ffmpeg in Termux. Run in Termux: " + DL_PKG_CMD


def dl_files(dest, key):
    """The log and the stop file of one download, in its folder."""
    dest = Path(dest)
    return dest / f"{DL_PREFIX}{key}.log", dest / f"{DL_PREFIX}{key}.stop"


def _dl_run_lines(log, stop):
    def lines(argv):
        return [
            'export PYTHONUNBUFFERED=1 PATH="$HOME/.local/bin:$PATH"',
            'L=%s S=%s' % (_q(log), _q(stop)),
            # Termux may write there (termux-setup-storage), and the log starts empty.
            '{ : >"$L"; } 2>/dev/null || { echo "@@NOSTORAGE"; cd /; rm -rf "$T"; exit 0; }',
            'command -v yt-dlp >/dev/null || command -v ffmpeg >/dev/null || { echo "@@NOTOOLS"; rm -f "$L"; cd /; rm -rf "$T"; exit 0; }',
            # The hub's stand-in for ffmpeg (ANICLI_FFMPEG_SH), only where there is a real one.
            'if [ -n "$HUB_ANICLI_FFMPEG" ] && command -v ffmpeg >/dev/null; then',
            '  mkdir "$T/bin" && cp "$HUB_ANICLI_FFMPEG" "$T/bin/ffmpeg" && chmod +x "$T/bin/ffmpeg" && PATH="$T/bin:$PATH"',
            'fi',
            # Keep the CPU awake while the screen is off so Android doesn't stall the download.
            'WL=0; command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock 2>/dev/null && WL=1',
            '_dl_unlock() { [ "$WL" = 1 ] && termux-wake-unlock 2>/dev/null || true; }',
            'trap _dl_unlock EXIT',
            # Its own process group, so a stop reaches yt-dlp and ffmpeg too.
            'set -m',
            'ani-cli %s </dev/null >>"$L" 2>&1 &' % argv,
            'p=$!',
            'set +m',
            'while kill -0 "$p" 2>/dev/null; do',
            '  if [ -e "$S" ]; then',
            '    kill -TERM -- "-$p" 2>/dev/null',
            '    i=0; while kill -0 "$p" 2>/dev/null && [ "$i" -lt 10 ]; do sleep 0.5; i=$((i+1)); done',
            '    kill -KILL -- "-$p" 2>/dev/null',
            '    break',
            '  fi',
            '  sleep 0.5',
            'done',
            'wait "$p"; echo "@@RC $?"',
            'rm -f "$S"',
        ]
    return lines


class _LogPipe:
    """The download's output as the hub reads a pipe: read1 gives what the
    log gained, and b"" once the job ended and everything was read."""

    def __init__(self, run):
        self._run = run
        self._pos = 0
        self._tail_sent = False

    def read1(self, n=65536):
        run = self._run
        while True:
            ended = run._done.is_set()
            try:
                with open(run.log, "rb") as f:
                    f.seek(self._pos)
                    chunk = f.read(n)
            except OSError:
                chunk = b""
            if chunk:
                self._pos += len(chunk)
                return chunk
            if ended:
                if not self._tail_sent:
                    self._tail_sent = True
                    if run._extra:
                        return run._extra
                return b""
            run._done.wait(DL_POLL)

    def close(self):
        self._run._closed()


class TermuxDownload:
    """One ani-cli -d run in Termux, shaped like the Popen the download
    queue reads: stdout grows as ani-cli writes, and terminate() asks the
    job to stop. Its log and stop file go once the queue is done with it."""

    def __init__(self, args, env, dest):
        self.pid = None
        self.hub_pty = None
        self.hub_job = None
        self.returncode = None
        self._extra = b""
        self._done = threading.Event()
        self._reader_done = False
        self.log, self.stop = dl_files(dest, uuid.uuid4().hex[:12])
        self.stdout = _LogPipe(self)
        script, self._files = job_script(args, env, False, run=_dl_run_lines(str(self.log), str(self.stop)))
        threading.Thread(target=self._run, args=(script,), daemon=True, name="termux-download").start()

    def _run(self, script):
        code = 1
        try:
            rc, out, err, msg = transport(script, DL_TIMEOUT)
            m = re.search(r"^@@RC (-?\d+)$", out, re.M)
            if "@@NOANICLI" in out:
                self._extra = _red(NO_ANICLI)
            elif "@@NOSTORAGE" in out:
                dl_probe_reset()
                self._extra = _red(NO_STORAGE)
            elif "@@NOTOOLS" in out:
                dl_probe_reset()
                self._extra = _red(NO_DL_TOOLS)
            elif m:
                code = int(m[1])
            else:
                # No answer in time, or Termux ended it: the job may still run.
                self.terminate()
                self._extra = _red(termux_error(msg, err)
                                   or "Termux ended the download: %s" % ((msg or err).strip() or "no reason given"))
        except Exception as e:
            self.terminate()
            self._extra = _red("Termux could not be asked: %s" % e)
        finally:
            self.returncode = code
            self._done.set()
            if self._reader_done:
                self._tidy()

    def _closed(self):
        """The queue stopped reading: an unfinished job is told to stop, and
        the files go as soon as it ended."""
        self._reader_done = True
        if not self._done.is_set():
            self.terminate()
        else:
            self._tidy()

    def _tidy(self):
        for p in (self.log, self.stop if self._done.is_set() else None):
            if p is not None:
                try:
                    p.unlink()
                except OSError:
                    pass

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("ani-cli", timeout)
        return self.returncode

    def send_signal(self, sig):
        self.terminate()

    def terminate(self):
        try:
            self.stop.write_bytes(b"")
        except OSError:
            pass

    def kill(self):
        self.terminate()


def dl_stop_leftovers(dest):
    """At the start, after the app was closed mid-download: a Termux job may
    still be going. Its stop file tells it to end; the logs go."""
    try:
        names = os.listdir(dest)
    except OSError:
        return False
    found = False
    for n in names:
        if n.startswith(DL_PREFIX) and n.endswith(".log"):
            found = True
            log = Path(dest) / n
            try:
                log.with_suffix(".stop").write_bytes(b"")
                log.unlink()
            except OSError:
                pass
    return found


def dl_clear_stops(dest):
    try:
        for n in os.listdir(dest):
            if n.startswith(DL_PREFIX) and n.endswith(".stop"):
                (Path(dest) / n).unlink(missing_ok=True)
    except OSError:
        pass


# ---- live download readiness check & tool installer (TODO 249) ----

_dl_probe_lock = threading.Lock()
_dl_probe = {"ts": float("-inf"), "dest": "", "checked": False, "ytdlp": False,
             "ffmpeg": False, "storage": False, "problem": ""}
_dl_install_lock = threading.Lock()
_dl_install = {"state": "idle", "error": None}


def dl_probe_reset():
    with _dl_probe_lock:
        _dl_probe.update(ts=float("-inf"), dest="", checked=False, ytdlp=False,
                         ffmpeg=False, storage=False, problem="")


def _dl_probe_target(dest=None):
    if dest is not None and Path(dest).is_dir():
        return str(dest)
    if config.LIBRARY and config.LIBRARY.is_dir():
        return str(config.LIBRARY)
    return "/storage/emulated/0"


def dl_check(dest=None, force=False):
    """Check in one fast Termux job whether yt-dlp, ffmpeg and shared-storage
    write access are ready. Cached for 30 s unless force=True or target changed."""
    target = _dl_probe_target(dest)
    with _dl_probe_lock:
        if (not force and _dl_probe["checked"] and _dl_probe["dest"] == target
                and time.monotonic() - _dl_probe["ts"] < 30):
            return dict(_dl_probe)
        script = (
            'export PATH="$HOME/.local/bin:$PATH"\n'
            'command -v yt-dlp >/dev/null && echo "@@YTDLP 1" || echo "@@YTDLP 0"\n'
            'command -v ffmpeg >/dev/null && echo "@@FFMPEG 1" || echo "@@FFMPEG 0"\n'
            'D=%s\n'
            'P="$D/.animehub-probe-$$"\n'
            'if { : >"$P"; } 2>/dev/null; then rm -f "$P" 2>/dev/null; echo "@@STORAGE 1"; else echo "@@STORAGE 0"; fi\n'
            % _q(target)
        )
        try:
            rc, out, err, msg = transport(script, DL_CHECK_TIMEOUT)
        except Exception as e:
            rc, out, err, msg = -1, "", "", str(e)
        now = time.monotonic()
        if "@@YTDLP " in out:
            _dl_probe.update(
                ts=now, dest=target, checked=True,
                ytdlp="@@YTDLP 1" in out,
                ffmpeg="@@FFMPEG 1" in out,
                storage="@@STORAGE 1" in out,
                problem="",
            )
        else:
            _dl_probe.update(
                ts=now, dest=target, checked=True,
                ytdlp=False, ffmpeg=False, storage=False,
                problem=termux_error(msg, err) or NO_TERMUX,
            )
        return dict(_dl_probe)


def dl_install_job():
    with _dl_install_lock:
        return dict(_dl_install)


def dl_status():
    """Additive download readiness snapshot for /api/settings on Android."""
    f_ok = files_ok()
    lib_ok = bool(config.LIBRARY and config.LIBRARY.is_dir())
    with _dl_probe_lock:
        p = dict(_dl_probe)
    tools_ok = bool(p["ytdlp"] or p["ffmpeg"])
    return {
        "files_ok": f_ok,
        "library_ok": lib_ok,
        "checked": bool(p["checked"]),
        "ytdlp": bool(p["ytdlp"]),
        "ffmpeg": bool(p["ffmpeg"]),
        "tools_ok": tools_ok,
        "storage": bool(p["storage"]),
        "problem": p["problem"],
        "ok": bool(f_ok and lib_ok and p["checked"] and not p["problem"] and tools_ok and p["storage"]),
        "install_job": dl_install_job(),
    }


DL_INSTALL_SCRIPT = (
    'T=$(mktemp -d "${TMPDIR:-/tmp}/animehub-dl.XXXXXX") || exit 97\n'
    'printf \'DPkg::Options { "--force-confdef"; "--force-confold"; };\\n\' > "$T/apt.conf"\n'
    'export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none APT_CONFIG="$T/apt.conf"\n'
    'pkg update -y </dev/null && pkg install -y python-yt-dlp ffmpeg </dev/null\n'
    'rc=$?\n'
    'rm -rf "$T"\n'
    'echo "@@DLRC $rc"\n'
    'exit $rc\n'
)


def dl_install_start():
    """Install python-yt-dlp and ffmpeg in Termux on the user's click."""
    with _dl_install_lock:
        if _dl_install["state"] == "working":
            return {"ok": True}
        _dl_install.update(state="working", error=None)
    threading.Thread(target=_dl_install_work, daemon=True, name="termux-dl-install").start()
    return {"ok": True}


def _dl_install_work():
    error = None
    try:
        rc, out, err, msg = transport(DL_INSTALL_SCRIPT, DL_INSTALL_TIMEOUT)
        m = re.search(r"^@@DLRC (-?\d+)$", out or "", re.M)
        code = int(m[1]) if m else None
        if code is None:
            error = termux_error(msg, err) or f"Termux ended the install: {(msg or err).strip() or 'no reason given'}"
        elif code != 0:
            lines = [line.strip() for line in ((err or "") + "\n" + (out or "")).splitlines()
                     if line.strip() and not line.strip().startswith("@@DLRC")]
            tail = " ".join(lines[-2:])[:300]
            error = f"Could not install yt-dlp and ffmpeg in Termux.{(' ' + tail) if tail else ''}"
        else:
            st = dl_check(force=True)
            if not (st.get("ytdlp") or st.get("ffmpeg")):
                error = "Install finished, but yt-dlp and ffmpeg still weren't found in Termux."
    except Exception as e:
        error = f"Termux could not be asked: {e}"
    with _dl_install_lock:
        _dl_install.update(state="failed" if error else "done", error=error)


# ---- the VPN check ----
# Android hides /sys/class/net from apps, so the Linux check can't tell
# (known False: no warning at all). Android names the VPN itself.

def _java_vpn():
    from java import jclass
    return str(jclass("io.github.elias8832.animehub.NetCheck").vpn())


vpn_probe = _java_vpn  # tests swap it


def vpn_status():
    """settings.vpn_status's answer on Android: a VPN carrying the phone's
    internet traffic (a mesh VPN like Tailscale without an exit node doesn't
    count, as on the PC)."""
    try:
        name = vpn_probe()
    except Exception:
        return {"active": False, "iface": None, "known": False}
    return {"active": bool(name), "iface": name or None, "known": True}


# ---- your own files ----
# Listing the storage's top folders works without any permission, so only
# Android itself can say whether the app may read the files in them.

def _java_files():
    from java import jclass
    return bool(jclass("io.github.elias8832.animehub.NetCheck").files())


files_probe = _java_files  # tests swap it


def files_ok():
    """The app may read the phone's files (Android's "All files access")."""
    try:
        return bool(files_probe())
    except Exception:
        return False


# ---- ani-cli's script, read from Termux ----
# The hub checks ani-cli's text before it drives it (anicli_check). Termux's
# copy can't be read from here, so it is fetched and kept in the data folder.

def anicli_copy():
    return config.DATA / "termux-ani-cli"


_fetch_lock = threading.Lock()
_last = {"ts": float("-inf"), "problem": ""}  # never tried: monotonic() counts from boot, so 0.0 would hold the first try back on a freshly started phone or CI machine


def fetch_anicli(force=False):
    """Bring Termux's ani-cli script over. True when a copy is here; a failure
    keeps what was there and remembers why (problem())."""
    with _fetch_lock:
        if not force and time.monotonic() - _last["ts"] < 20:
            return anicli_copy().is_file()
        _last["ts"] = time.monotonic()
        try:
            rc, out, err, msg = transport('command -v ani-cli >/dev/null || { echo "@@NOANICLI"; exit 0; }\n'
                                          'cat "$(command -v ani-cli)"', FETCH_TIMEOUT)
        except Exception as e:
            rc, out, err, msg = -1, "", "", str(e)
        if out.startswith("#!"):
            p = anicli_copy()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(out, encoding="utf-8")
            os.replace(tmp, p)
            _last["problem"] = ""
            return True
        _last["problem"] = NO_ANICLI if "@@NOANICLI" in out else termux_error(msg, err) or NO_TERMUX
        return anicli_copy().is_file()


def problem():
    """Why ani-cli can't be reached in Termux, in the page's words; "" if it can."""
    return _last["problem"]


def anicli_version():
    try:
        m = re.search(r'version_number="?([0-9][0-9.]*)', anicli_copy().read_text(encoding="utf-8"))
    except OSError:
        return None
    return m[1] if m else None


UPGRADE_TIMEOUT = 180
UPGRADE_SCRIPT = (
    'T=$(mktemp -d "${TMPDIR:-/tmp}/animehub-up.XXXXXX") || exit 97\n'
    'printf \'DPkg::Options { "--force-confdef"; "--force-confold"; };\\n\' > "$T/apt.conf"\n'
    'export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none APT_CONFIG="$T/apt.conf"\n'
    'pkg update -y </dev/null && pkg install -y ani-cli </dev/null\n'
    'rc=$?\n'
    'rm -rf "$T"\n'
    'echo "@@UPRC $rc"\n'
    'exit $rc\n'
)


def upgrade_anicli():
    """Upgrade ani-cli inside Termux on the user's click, then refresh the
    cached script copy so version/checks update immediately."""
    try:
        rc, out, err, msg = transport(UPGRADE_SCRIPT, UPGRADE_TIMEOUT)
    except Exception as e:
        return {"error": f"Termux could not be asked: {e}"}
    m = re.search(r"^@@UPRC (-?\d+)$", out or "", re.M)
    code = int(m[1]) if m else None
    if code is None:
        return {"error": termux_error(msg, err) or f"Termux ended the upgrade: {(msg or err).strip() or 'no reason given'}"}
    if code != 0:
        lines = [line.strip() for line in ((err or "") + "\n" + (out or "")).splitlines()
                 if line.strip() and not line.strip().startswith("@@UPRC")]
        tail = " ".join(lines[-2:])[:300]
        return {"error": f"Could not update ani-cli in Termux.{(' ' + tail) if tail else ''}"}
    fetch_anicli(force=True)
    return {"ok": True, "version": anicli_version()}


def update_bg_sync(on):
    """Schedule or cancel Android's periodic Wi-Fi background sync job
    (SyncJobService, Decision 121). Safe no-op outside the Android app."""
    try:
        from java import jclass  # Chaquopy, only inside the app
        jclass("io.github.elias8832.animehub.SyncJobService").schedule(bool(on))
        return True
    except Exception:
        return False
