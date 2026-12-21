"""Windows sets itself up (Decision 87). One click installs what Anime Hub
needs and the PC lacks: Scoop (scoop.sh, into the user's own folder, no
admin rights), then Git for Windows, mpv, ani-cli and yt-dlp through it.
Only on that click, never from a phone, and a step counts as done when the
program is really there afterwards (Scoop's exit codes don't say). The hub
holds no installer of its own: Scoop's official script does the work.

Also here: the Start menu shortcut a zip copy gives itself once."""

import codecs
import re
import subprocess
import threading
import time
from http.client import HTTPException
from pathlib import Path
from urllib.parse import unquote
from urllib.request import Request, urlopen

from . import anicli, settings, system, util
from .config import config

SCOOP_URL = "https://get.scoop.sh"
SCOOP_MAX = 1_000_000
STEP_LIMIT = 30 * 60  # one step: Git is the big download
TAIL = 12
LOG_LINES = 80
LINE_MAX = 240

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_PCT_RE = re.compile(r"(?<!\d)(100|[1-9]?\d)(?:\.\d+)?%")
_RULE_RE = re.compile(r"^[-=_.*•\s]+$")
_DL_RE = re.compile(r"^Downloading\s+(\S+?)(?:\s*\(([^)]+)\))?(?:\.{2,}|…)?$", re.I)
_CACHE_RE = re.compile(r"^Loading\s+(.+?)\s+from\s+cache", re.I)
_HASH_RE = re.compile(r"^Checking\s+hash\s+of\s+(.+?)(?:\s*\.{2,}.*)?$", re.I)
_EXTRACT_RE = re.compile(r"^Extracting\s+(.+?)(?:\s*\.{2,}.*)?$", re.I)
_INST_RE = re.compile(r"^Installing\s+'([^']+)'\s*\(([^)]+)\)", re.I)
_DONE_RE = re.compile(r"^'([^']+)'\s*\(([^)]+)\)\s+was\s+installed\s+successfully", re.I)
_LINK_RE = re.compile(r"^Linking\s+.+?[/\\]apps[/\\]([^/\\]+)[/\\]current\s*=>\s*.+?[/\\]([^/\\]+)$", re.I)
_SHIM_RE = re.compile(r"^Creating\s+shim\s+for\s+'([^']+)'", re.I)
_SHORTCUT_RE = re.compile(r"^Creating\s+shortcut\s+for\s+(.+?)\.?\s*$", re.I)
_UPD_BUCKET_RE = re.compile(r"^Updating\s+'([^']+)'\s+bucket", re.I)
_ADD_BUCKET_RE = re.compile(r"^Adding\s+'([^']+)'\s+bucket", re.I)
_GIT_DL_RE = re.compile(r"^(?:Receiving|Counting|Compressing)\s+objects:", re.I)
_GIT_UNPACK_RE = re.compile(r"^(?:Resolving\s+deltas|Updating\s+files|Checking\s+out\s+files):", re.I)
_NOISE_RE = re.compile(r"^(?:ok|done)\.?$", re.I)

# id, the name the page shows, what Scoop is asked for.
STEPS = (
    ("scoop", "Scoop", None),
    ("git", "Git for Windows", ("install", "git")),
    ("extras", "Scoop's extras list", ("bucket", "add", "extras")),
    ("mpv", "mpv", ("install", "extras/mpv")),
    ("ani-cli", "ani-cli", ("install", "ani-cli")),
    ("yt-dlp", "yt-dlp", ("install", "yt-dlp")),
)
NAMES = {i: name for i, name, _ in STEPS}
ASKS = {i: ask for i, _, ask in STEPS}
TOOLS = ("git", "mpv", "ani-cli", "yt-dlp")  # what the user is told about; the other two are the way there
# What the user picks (Elias: ani-cli and yt-dlp must be optional). Downloads
# go through ani-cli too, so they bring the online group along.
GROUPS = (
    ("play", "Playback", "mpv. Needed to play anything.", ("mpv",)),
    ("online", "Online episodes", "ani-cli, and Git for Windows to run it. Watch episodes you don't have as files.", ("git", "ani-cli")),
    ("download", "Downloads", "yt-dlp. Save online episodes into your library.", ("git", "ani-cli", "yt-dlp")),
)

_lock = threading.Lock()
_job = {"state": "idle", "steps": [], "error": None, "log": [], "_partial": "", "_t0": None, "_t1": None}


def log_path():
    return config.DATA / "tools-install.log"


def _clean(text):
    text = _ANSI_RE.sub("", text or "")
    text = "".join(" " if ch in "\r\n\t" else ch for ch in text if ch in "\r\n\t" or ord(ch) >= 32)
    return " ".join(text.split())[:LINE_MAX]


def _url_file(raw_url):
    base = raw_url.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    name = unquote(base.rsplit("/", 1)[-1]) if "/" in base else ""
    return name if name and not name.startswith("http") else ""


def _parse_progress(line, step_id=""):
    """Turn a cleaned Scoop / installer / git output line into a step status
    update: {phase?, detail?, percent?, version?}. Only real numbers from the
    output ever set percent."""
    if not line or _RULE_RE.match(line) or _NOISE_RE.match(line):
        return {}
    m_pct = _PCT_RE.search(line)
    pct = int(m_pct.group(1)) if m_pct else None
    low = line.lower()

    if low.startswith("initializing"):
        return {"phase": "Initializing", "detail": "", "percent": None}
    m = _DL_RE.match(line)
    if m:
        fname = _url_file(m.group(1))
        size = (m.group(2) or "").strip()
        detail = f"{fname} ({size})" if fname and size else fname or size
        return {"phase": "Downloading", "detail": detail, "percent": pct}
    if low.startswith("downloading"):
        return {"phase": "Downloading", "detail": "", "percent": pct}
    m = _CACHE_RE.match(line)
    if m:
        return {"phase": "Loading cache", "detail": m.group(1).strip(), "percent": None}
    m = _HASH_RE.match(line)
    if m:
        return {"phase": "Checking hash", "detail": m.group(1).strip(), "percent": None}
    m = _EXTRACT_RE.match(line)
    if m:
        return {"phase": "Extracting", "detail": m.group(1).strip(), "percent": None}
    m = _INST_RE.match(line)
    if m:
        pkg, ver = m.group(1).strip(), m.group(2).strip()
        upd = {"phase": "Installing", "detail": f"{pkg} ({ver})", "percent": None}
        if pkg.lower() == step_id.lower():
            upd["version"] = ver
        return upd
    m = _DONE_RE.match(line)
    if m:
        pkg, ver = m.group(1).strip(), m.group(2).strip()
        upd = {"phase": "Installed", "detail": f"{pkg} ({ver})", "percent": None}
        if pkg.lower() == step_id.lower():
            upd["version"] = ver
        return upd
    if low.startswith("updating scoop"):
        return {"phase": "Updating Scoop", "detail": "", "percent": None}
    m = _UPD_BUCKET_RE.match(line)
    if m:
        return {"phase": "Updating", "detail": f"{m.group(1).strip()} bucket", "percent": None}
    if low.startswith("updating buckets"):
        return {"phase": "Updating", "detail": "Buckets", "percent": None}
    m = _ADD_BUCKET_RE.match(line)
    if m:
        return {"phase": "Adding bucket", "detail": m.group(1).strip(), "percent": None}
    if low.startswith("checking repo"):
        return {"phase": "Checking repo", "detail": "", "percent": None}
    if low.startswith("cloning into"):
        return {"phase": "Cloning", "detail": "", "percent": pct}
    if _GIT_DL_RE.match(line):
        return {"phase": "Downloading", "detail": line, "percent": pct}
    if _GIT_UNPACK_RE.match(line):
        return {"phase": "Unpacking", "detail": line, "percent": pct}
    m = _LINK_RE.match(line)
    if m:
        return {"phase": "Linking", "detail": f"{m.group(1).strip()} ({m.group(2).strip()})", "percent": None}
    if low.startswith("linking "):
        return {"phase": "Linking", "detail": "", "percent": None}
    m = _SHIM_RE.match(line)
    if m:
        return {"phase": "Creating shims", "detail": m.group(1).strip(), "percent": None}
    if low.startswith("creating shim"):
        return {"phase": "Creating shims", "detail": "", "percent": None}
    m = _SHORTCUT_RE.match(line)
    if m:
        return {"phase": "Creating shortcuts", "detail": m.group(1).strip(), "percent": None}
    if low.startswith("adding ") and "path" in low:
        return {"phase": "Updating PATH", "detail": "", "percent": None}
    if low.startswith(("running ", "persisting ")):
        return {"phase": "Finishing", "detail": line, "percent": None}
    if "was installed successfully" in low or "bucket was added successfully" in low:
        return {"phase": "Finishing", "detail": "", "percent": None}
    upd = {"detail": line}
    if pct is not None:
        upd["percent"] = pct
    return upd


def have(step):
    """Is this step's result on the PC already?"""
    if step == "scoop":
        return bool(system.scoop_script())
    if step == "git":  # ani-cli runs in its bash, and Scoop's lists come through git
        return bool(system.git_bash() and system.find_program("git"))
    if step == "extras":
        return (system.scoop_root() / "buckets" / "extras").is_dir()
    if step == "ani-cli":
        return bool(anicli.anicli_path())
    return bool(system.find_program(step))


def wanted(groups):
    """The tools the picked groups need, in TOOLS order. None = all."""
    if groups is None:
        return list(TOOLS)
    need = {tool for g, _, _, tools_ in GROUPS if g in groups for tool in tools_}
    return [t for t in TOOLS if t in need]


def plan(groups=None):
    """The steps a click would run, in order: every missing tool the picked
    groups need, and the way to it (Scoop, its extras list) only when
    something needs it."""
    missing = [t for t in wanted(groups) if not have(t)]
    if not missing:
        return []
    out = [] if have("scoop") else ["scoop"]
    if "git" in missing:
        out.append("git")
    if ("mpv" in missing or "ani-cli" in missing) and not have("extras"):
        out.append("extras")
    return out + [t for t in missing if t != "git"]


def can():
    """This PC can be set up with a click: Windows with PowerShell."""
    return system.WINDOWS and bool(system.powershell())


def payload():
    """Additive in /api/settings: tools_install {can, missing, groups, job}."""
    ok = can()
    now = time.monotonic()
    with _lock:
        steps = []
        for s in _job["steps"]:
            st = {k: v for k, v in s.items() if not k.startswith("_")}
            t0 = s.get("_t0")
            if t0 is not None:
                st["elapsed"] = max(0, int((s.get("_t1") or now) - t0))
            steps.append(st)
        job = {k: v for k, v in _job.items() if not k.startswith("_")}
        job["steps"] = steps
        log = list(_job.get("log") or [])
        partial = _job.get("_partial") or ""
        if partial:
            log.append(partial)
        job["log"] = log[-LOG_LINES:]
        t0 = _job.get("_t0")
        if t0 is not None:
            job["elapsed"] = max(0, int((_job.get("_t1") or now) - t0))
    lacking = {t for t in TOOLS if not have(t)} if ok else set()
    groups = [{"id": g, "name": name, "what": what, "missing": True}
              for g, name, what, need in GROUPS if lacking & set(need)]
    return {"can": ok, "missing": [NAMES[t] for t in TOOLS if t in lacking], "groups": groups, "job": job}


def _new_step(step_id):
    return {
        "id": step_id,
        "name": NAMES[step_id],
        "state": "wait",
        "phase": None,
        "detail": None,
        "percent": None,
        "version": None,
        "_t0": None,
        "_t1": None,
    }


def install(groups=None):
    """POST /api/tools-install {groups?}: only on the user's click, only the
    picked groups (all when none are named)."""
    if not can():
        return {"error": "Only the Windows app installs its tools. Use your package manager."}
    if groups is not None:
        groups = [g for g in groups if g in {x[0] for x in GROUPS}]
        if not groups:
            return {"error": "Pick at least one thing to install."}
    steps = plan(groups)
    now = time.monotonic()
    with _lock:
        if _job["state"] == "working":
            return {"ok": True}
        if not steps:
            _job.update(state="done", steps=[], error=None, log=[], _partial="", _t0=now, _t1=now)
            return {"ok": True}
        _job.update(
            state="working",
            error=None,
            steps=[_new_step(s) for s in steps],
            log=[],
            _partial="",
            _t0=now,
            _t1=None,
        )
    threading.Thread(target=_work, args=(steps,), daemon=True).start()
    return {"ok": True}


def _mark(step, state, phase=None, detail=None):
    now = time.monotonic()
    with _lock:
        for s in _job["steps"]:
            if s["id"] == step:
                s["state"] = state
                if state == "working":
                    if s.get("_t0") is None:
                        s["_t0"] = now
                    s["_t1"] = None
                    if phase is not None:
                        s["phase"] = phase
                    if detail is not None:
                        s["detail"] = detail
                elif state in ("ok", "failed"):
                    s["_t1"] = now
                    s["percent"] = None
                    if phase is not None:
                        s["phase"] = phase
                    elif state == "ok":
                        s["phase"] = None
                    if detail is not None:
                        s["detail"] = detail
                    elif state == "ok":
                        s["detail"] = None


def _step_status(step, **fields):
    with _lock:
        for s in _job["steps"]:
            if s["id"] == step:
                for k, v in fields.items():
                    s[k] = v


def _log_append(line):
    if not line:
        return
    with _lock:
        log = _job.setdefault("log", [])
        log.append(line)
        if len(log) > LOG_LINES:
            del log[:-LOG_LINES]
        _job["_partial"] = ""


def _log_partial(line):
    with _lock:
        _job["_partial"] = line or ""


def _update_active(line):
    with _lock:
        active = next((s for s in _job["steps"] if s["state"] == "working"), None)
        if not active:
            return
        upd = _parse_progress(line, active["id"])
        for k, v in upd.items():
            active[k] = v


def _work(steps):
    """Runs the steps; whatever happens, the job ends as done or failed
    (never left "working", which would block every later click)."""
    error = "Setup stopped unexpectedly."
    try:
        error = _steps(steps)
    except Exception as e:
        util.log("tools install: %s" % (str(e) or type(e).__name__))
        now = time.monotonic()
        with _lock:
            for s in _job["steps"]:
                if s["state"] in ("working", "wait"):
                    s["state"] = "failed"
                    s["_t1"] = now
                    s["percent"] = None
                    error = "%s didn't install. %s" % (s["name"], str(e) or type(e).__name__)
                    break
    finally:
        with _lock:
            _job.update(state="failed" if error else "done", error=error, _partial="", _t1=time.monotonic())


def _steps(steps):
    """The steps in order; the error the page shows, or None."""
    try:
        log_path().parent.mkdir(parents=True, exist_ok=True)
        log_path().write_text("", encoding="utf-8")
    except OSError:
        pass
    for step in steps:
        _mark(step, "working", phase="Starting", detail="")
        already = have(step)
        try:
            if already:
                tail = ""
            else:
                if step == "scoop":
                    _step_status(step, phase="Fetching installer", detail="get.scoop.sh")
                argv = _command(step)
                if step == "scoop":
                    _step_status(step, phase="Installing", detail="scoop-install.ps1")
                elif step == "extras":
                    _step_status(step, phase="Adding bucket", detail="extras")
                else:
                    _step_status(step, phase="Installing", detail="")
                tail = _run(argv)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            tail = str(e) or type(e).__name__
            _log_append("ERROR: " + _clean(tail))
        if not already:
            _step_status(step, phase="Verifying", detail="", percent=None)
        system.refresh_path()
        if have(step):
            _mark(step, "ok", phase="Already installed" if already else None, detail="")
            continue
        _mark(step, "failed", phase="Failed", detail=_clean(tail) if tail else None)
        error = "%s didn't install.%s" % (NAMES[step], " " + tail if tail else "")
        util.log("tools install: %s" % error)
        return error
    return None


def _shell():
    return [system.powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]


def _command(step):
    """What to start for a step. Scoop itself: its official installer,
    fetched first and looked at, then run from a file."""
    if step != "scoop":
        return _shell() + [system.scoop_script() or ""] + list(ASKS[step])
    try:
        with urlopen(Request(SCOOP_URL, headers={"User-Agent": "anime-hub/1.0"}), timeout=30) as r:
            raw = r.read(SCOOP_MAX + 1)
    except (OSError, HTTPException) as e:
        detail = str(e) or type(e).__name__
        util.log("tools install: scoop fetch failed: %s" % detail)
        try:
            with open(log_path(), "a", encoding="utf-8", errors="replace") as log:
                log.write("\n> fetch %s\n%s\n" % (SCOOP_URL, detail))
        except OSError:
            pass
        raise ValueError("Could not reach scoop.sh. Check the internet connection.")
    if len(raw) > SCOOP_MAX or b"Scoop" not in raw or b"<html" in raw[:300].lower():
        raise ValueError("The download from scoop.sh didn't look like Scoop's installer.")
    script = config.DATA / "scoop-install.ps1"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(raw)
    # Scoop's installer stops under admin rights unless it is told.
    return _shell() + [str(script)] + (["-RunAsAdmin"] if system.is_admin() else [])


def _run(argv):
    """Run one step to its end, streaming its output into the log file and live
    job state (including partial Write-Host -NoNewline lines and \\r progress).
    Returns the last lines it printed, as one line (shown on failure)."""
    lines = []
    cmd_label = " ".join(argv[6:] or argv)
    _log_append("> " + _clean(cmd_label))
    with open(log_path(), "a", encoding="utf-8", errors="replace") as log:
        log.write("\n> %s\n" % cmd_label)
        log.flush()
        spawn = system.quiet()
        if system.WINDOWS:  # in a job of its own, so the time limit ends what Scoop started too
            spawn["creationflags"] = spawn.get("creationflags", 0) | system.SUSPENDED
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              bufsize=0, **spawn) as proc:
            job = system.job_start(proc) if system.WINDOWS else None
            stop = threading.Timer(STEP_LIMIT, _stop, (proc, job))
            stop.start()
            dec = codecs.getincrementaldecoder("utf-8")("replace")
            buf = ""
            try:
                while True:
                    chunk = proc.stdout.read(4096)
                    if not chunk:
                        break
                    text = dec.decode(chunk, False)
                    if not text:
                        continue
                    log.write(text.replace("\r\n", "\n"))
                    log.flush()
                    buf += text
                    while True:
                        idx_n = buf.find("\n")
                        idx_r = buf.find("\r")
                        if idx_r != -1 and (idx_n == -1 or idx_r < idx_n):
                            end_r = idx_r
                            while end_r < len(buf) and buf[end_r] == "\r":
                                end_r += 1
                            if end_r == len(buf):
                                break  # wait for the next byte to distinguish \r+\n vs \r
                            if buf[end_r] == "\n":
                                raw_line, buf = buf[:idx_r], buf[end_r + 1:]
                                is_cr = False
                            else:
                                raw_line, buf = buf[:idx_r], buf[end_r:]
                                is_cr = True
                        elif idx_n != -1:
                            raw_line, buf = buf[:idx_n], buf[idx_n + 1:]
                            is_cr = False
                        else:
                            break
                        cleaned = _clean(raw_line)
                        if cleaned:
                            if is_cr:
                                _log_partial(cleaned)
                            else:
                                lines = (lines + [cleaned])[-TAIL:]
                                _log_append(cleaned)
                            _update_active(cleaned)
                    partial = _clean(buf.rstrip("\r"))
                    if partial:
                        _log_partial(partial)
                        _update_active(partial)
                    elif not buf:
                        _log_partial("")
                tail_text = dec.decode(b"", True)
                if tail_text:
                    log.write(tail_text.replace("\r\n", "\n"))
                    log.flush()
                    buf += tail_text
                rem = _clean(buf)
                if rem:
                    lines = (lines + [rem])[-TAIL:]
                    _log_append(rem)
                    _update_active(rem)
                _log_partial("")
                proc.wait()
            finally:
                stop.cancel()
                if job:
                    system.job_close(job)
    return ("Last output: " + " ".join(lines[-3:])[:400]) if lines else ""


def _stop(proc, job):
    """A step past its time: end PowerShell and every process it started
    (7z, aria2c, an installer). They hold the output pipe too, so killing
    PowerShell alone would leave the read above waiting for good."""
    if job:
        system.job_end(job)
    elif system.WINDOWS:
        try:
            system.kill_tree(proc.pid)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


# ---------- the Start menu (TODO 220) ----------

def start_menu_once(exe=None, folder=None):
    """A copy from the Windows zip puts "Anime Hub" into the Start menu the
    first time it runs, and again when its folder moved. A shortcut the user
    deleted stays deleted. Returns what it did: "added", "kept" or None."""
    from . import update  # update.py needs settings; keep this module light to import
    if not system.WINDOWS or not (exe or update.zip_copy()):
        return None
    exe = str(exe or update.ROOT / "AnimeHub.exe")
    folder = Path(folder) if folder else system.start_menu_folder()
    was = settings.get_setting("start_menu_exe")
    if was == exe or not folder:
        return "kept"
    if was and not (folder / system.SHORTCUT).is_file():
        settings.set_setting("start_menu_exe", exe)  # deleted by the user: not our place to bring it back
        return "kept"
    if not system.add_start_menu(exe, folder):
        return None
    settings.set_setting("start_menu_exe", exe)
    return "added"
