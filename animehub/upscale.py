"""Optional banner upscaling through Upscayl (Flatpak, AppImage, a normal
install, or Windows): one banner at a time on a background worker."""

import json
import ntpath
import os
import re
import shutil
import subprocess
import threading
import time
import zlib
from collections import deque
from pathlib import Path

from . import system, util
from .config import config


UPSCAYL_FLATPAK = "org.upscayl.Upscayl"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
# Two looks, picked in Settings (setting 'upscale_style'): Natural =
# high-fidelity-4x, keeps soft shading as it is (~2 s a banner); Digital art
# = digital-art-4x with TTA (8 passes, ~6 s), crisper lines — Upscayl's own
# Digital Art + TTA Mode. upscayl-standard-4x (used until 2026-10-26)
# flattened dark gradients into blotches and shifted colours — Elias saw it
# on Home's up-next card and continue tiles.
STYLES = {"natural": ("high-fidelity-4x", False), "digital": ("digital-art-4x", True)}
DEFAULT_STYLE = "natural"
JPEG_QUALITY = "95"


def style():
    from . import settings  # settings imports this module
    v = settings.get_setting("upscale_style")
    return v if v in STYLES else DEFAULT_STYLE


def model_id(name=None):
    """What the record stores: the model, plus "+tta" for the 8-pass mode."""
    model, tta = STYLES[name or style()]
    return model + ("+tta" if tta else "")
# AniList banners are ~1900 px wide; a 4x run makes them ~7600. A banner
# narrower than this is an original straight from AniList.
UPSCALED_WIDTH = 3000


def jpeg_dimensions(data):
    """(width, height) straight from the JPEG's SOF marker, or None.
    Stdlib-only — enough for a sanity check, never a full decode."""
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return (w, h)
        if marker in (0xD9,) or marker == 0xDA:
            return None  # EOI / start-of-scan before any SOF: not a baseline we can measure
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def image_dimensions(data):
    """(width, height) of a JPEG or PNG, or None. AniList serves a few
    banners as PNG, saved under the same .banner.jpg name (Upscayl reads
    both and always writes a JPEG back)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
    return jpeg_dimensions(data)


def jpeg_looks_blank(data):
    """True for a JPEG of one flat colour — what Upscayl writes when the GPU
    run fails (found again 2026-10-26: a Flatpak NVIDIA driver older than the
    system's gave all-black 7600×1600 banners while reporting success). A
    flat picture's compressed image data repeats the same few bits, so zlib
    shrinks it ~97×; real banners shrink ≤1.3×, real upscales ≤4.2× (a
    mostly plain banner; 34 older upscales ≤2.7×). Fast, stdlib-only."""
    i = data.find(b"\xff\xda")
    scan = data[i:] if i >= 0 else b""
    if len(scan) < 1024:
        return True
    return len(scan) / len(zlib.compress(scan, 1)) > 20


def upscale_looks_sane(src_bytes, out_bytes):
    """Guard for the banner upscaler (TODO 37: six real banners were once
    replaced by black voids, one batch even at a runaway 27440×5776): the
    output must be a 4x-reach of the source's size and not one flat colour."""
    src, out = image_dimensions(src_bytes), jpeg_dimensions(out_bytes)
    if not src or not out:
        return False
    return (src[0] // 2 <= out[0] <= src[0] * 4.5 + 8 and
            src[1] // 2 <= out[1] <= src[1] * 4.5 + 8 and
            not jpeg_looks_blank(out_bytes))


# Fatal environment failures from upscayl-bin: every banner in the queue will
# hit the same wall, so stop the worker and surface the real cause in Settings.
_VULKAN_INIT_RE = re.compile(
    r"vkCreateInstance\s+failed|vkEnumeratePhysicalDevices\s+failed|"
    r"vkCreateDevice\s+failed|invalid\s+gpu\s+device|no\s+vulkan\s+device|"
    r"vulkan[^.\r\n]*not\s+supported",
    re.IGNORECASE,
)
_MODEL_MISSING_RE = re.compile(
    r"(?:load_param|load_model)[^\r\n]*failed|fopen[^\r\n]*\.(?:param|bin)[^\r\n]*failed",
    re.IGNORECASE,
)
# Windows loader NTSTATUS exit codes (missing DLL / bad DLL / init failed).
_WINDOWS_DLL_CODES = frozenset((0xC0000135, 0xC000007B, 0xC0000142))


def _output_text(stderr, stdout=b""):
    parts = []
    for blob in (stderr or b"", stdout or b""):
        text = blob.decode("utf-8", "replace") if isinstance(blob, (bytes, bytearray)) else str(blob)
        if text.strip():
            parts.append(text)
    return "\n".join(parts)


def _error_detail(text):
    """One short line from upscayl-bin's output for hub.log."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if "error" in ln.lower() or "failed" in ln.lower():
            return ln[:160]
    return lines[-1][:160] if lines else ""


def fatal_error(returncode, stderr=b"", stdout=b""):
    """Human-readable error when upscayl-bin cannot run on this machine
    (no Vulkan GPU, missing Windows DLL, missing models), or None."""
    if returncode not in (0, None) and (returncode & 0xFFFFFFFF) in _WINDOWS_DLL_CODES:
        return ("Upscayl couldn't start (a required Windows DLL is missing). "
                "Reinstall Upscayl or install the Microsoft Visual C++ Redistributable, then switch this off and on.")
    text = _output_text(stderr, stdout)
    if _VULKAN_INIT_RE.search(text):
        return ("Upscayl couldn't use a Vulkan graphics card on this PC. "
                "Update the graphics driver, then switch this off and on.")
    if _MODEL_MISSING_RE.search(text):
        return "Upscayl couldn't open its model files. Reinstall Upscayl, then switch this off and on."
    return None


def _run_env():
    """Environment for upscayl-bin: passive OpenMP wait keeps its thread
    pool from spin-waiting at ~1000% CPU while the GPU does the work."""
    env = dict(os.environ)
    env.setdefault("OMP_WAIT_POLICY", "PASSIVE")
    return env


def _registry_dirs():
    """Windows: the folder Upscayl's installer wrote into its uninstall
    entry, so an install into a folder of one's own is found too. Its
    entry is named by an app id, so every entry's DisplayName is read."""
    try:
        import winreg
    except ImportError:  # not Windows (or tests pretending to be)
        return []
    out = []
    keys = [(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY), (winreg.HKEY_LOCAL_MACHINE, UNINSTALL_KEY),
            (winreg.HKEY_LOCAL_MACHINE, UNINSTALL_KEY.replace("Software\\", "Software\\WOW6432Node\\", 1))]
    for hive, key in keys:
        try:
            with winreg.OpenKey(hive, key) as root:
                names = [winreg.EnumKey(root, i) for i in range(winreg.QueryInfoKey(root)[0])]
                for name in names:
                    try:
                        with winreg.OpenKey(root, name) as k:
                            if not str(winreg.QueryValueEx(k, "DisplayName")[0]).lower().startswith("upscayl"):
                                continue
                            vals = {}
                            for v in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                try:
                                    vals[v] = str(winreg.QueryValueEx(k, v)[0])
                                except OSError:
                                    pass
                    except OSError:
                        continue
                    folder = _entry_folder(vals)
                    if folder and folder / "resources" not in out:
                        out.append(folder / "resources")
        except OSError:
            continue
    return out


def _entry_folder(vals):
    """The install folder from an uninstall entry: InstallLocation, else
    the folder of the icon ("C:\\…\\Upscayl.exe,0") or of the uninstaller
    ('"C:\\…\\Uninstall Upscayl.exe" /currentuser')."""
    if vals.get("InstallLocation", "").strip():
        return Path(vals["InstallLocation"].strip().strip('"'))
    for v in ("DisplayIcon", "UninstallString"):
        s = vals.get(v, "").strip()
        if s.startswith('"'):
            s = s[1:].partition('"')[0]
        else:
            s = s.partition(",")[0]
            s = s[:s.lower().find(".exe") + 4] if ".exe" in s.lower() else s
        if s:
            return Path(ntpath.dirname(s))  # Windows paths, also when tests run elsewhere
    return None


def _install_dirs():
    """Where Upscayl's own installers put their `resources` folder."""
    if system.WINDOWS:
        dirs = [Path(os.environ[v]) / "Upscayl" / "resources"
                for v in ("PROGRAMFILES", "PROGRAMW6432") if os.environ.get(v)]
        if os.environ.get("LOCALAPPDATA"):
            dirs.insert(0, Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Upscayl" / "resources")
        return dirs + [d for d in _registry_dirs() if d not in dirs]
    # Linux packages (AUR, .deb, .rpm) keep Electron's layout under /opt or /usr/lib.
    return [Path(p) / "resources" for p in ("/opt/Upscayl", "/opt/upscayl", "/usr/lib/upscayl", "/usr/share/upscayl")]


def _find_native():
    exe = "upscayl-bin.exe" if system.WINDOWS else "upscayl-bin"
    for res in _install_dirs():
        if (res / "bin" / exe).is_file() and (res / "models").is_dir():
            return {"cmd": [str(res / "bin" / exe)], "models": str(res / "models"),
                    "where": str(res / "bin" / exe)}
    # A bare upscayl-bin on PATH, its models beside it or in share/.
    on_path = shutil.which("upscayl-bin")
    if on_path:
        base = Path(on_path).resolve().parent
        for models in (base / "models", base.parent / "models", base.parent / "share" / "upscayl" / "models"):
            if models.is_dir():
                return {"cmd": [on_path], "models": str(models), "where": on_path}
    return None


# Where people keep AppImages: AppImageLauncher (~/Applications), Gear Lever
# (~/AppImages), ~/.local/bin, or just Downloads. Desktop entries in
# ~/.local/share/applications point at any other place.
APPIMAGE_DIRS = ("Applications", "AppImages", ".local/bin", "bin", "Apps", "App", "Downloads")


def _appimage_candidates():
    home = Path.home()
    found = []
    dirs = [home / d for d in APPIMAGE_DIRS]
    dirs += [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    for d in dirs:
        try:
            found += [p for p in d.iterdir() if "upscayl" in p.name.lower()]
        except OSError:
            pass
    apps = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "applications"
    try:
        entries = [p for p in apps.glob("*.desktop") if "upscayl" in p.name.lower()]
    except OSError:
        entries = []
    for entry in entries:
        try:
            lines = entry.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            key, _, value = line.partition("=")
            if key.strip() in ("TryExec", "Exec") and value.strip():
                v = value.strip()
                found.append(Path(v[1:].partition('"')[0] if v.startswith('"') else v.split()[0]))
    out = []
    for p in found:
        try:
            p = p.resolve()
            if p.name.lower().endswith(".appimage") and p.is_file() and p not in out:
                out.append(p)
        except OSError:
            pass
    # The newest one wins: an update usually lands beside the old file.
    return sorted(out, key=lambda p: p.stat().st_mtime, reverse=True)


def _appimage_models():
    return sorted({model for model, _ in STYLES.values()})


def _unpack_appimage(appimage):
    """Upscayl's AppImage can't be run as a command line tool, but its
    upscayl-bin and models can be taken out of it (`--appimage-extract`
    needs no FUSE). Kept in the cache, done again when the file changes."""
    st = appimage.stat()
    stamp = {"path": str(appimage), "size": st.st_size, "mtime": st.st_mtime}
    home = config.CACHE / "upscayl"
    res = home / "resources"
    tool = {"cmd": [str(res / "bin" / "upscayl-bin")], "models": str(res / "models"),
            "where": str(appimage)}
    try:
        if json.loads(system.read_bytes(home / "source.json")) == stamp and (res / "bin" / "upscayl-bin").is_file():
            return tool
    except (OSError, ValueError):
        pass
    tmp = config.CACHE / "upscayl.new"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        wanted = ["resources/bin/upscayl-bin"] + [f"resources/models/{m}.*" for m in _appimage_models()]
        for pattern in wanted:
            subprocess.run([str(appimage), "--appimage-extract", pattern], cwd=tmp,
                           capture_output=True, timeout=120)
        got = tmp / "squashfs-root" / "resources"
        if not (got / "bin" / "upscayl-bin").is_file() or not all(
                (got / "models" / f"{m}.bin").is_file() for m in _appimage_models()):
            return None
        shutil.rmtree(home, ignore_errors=True)
        (tmp / "squashfs-root").rename(home)
        (home / "source.json").write_text(json.dumps(stamp))
        return tool
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _find_appimage():
    if system.WINDOWS:
        return None
    for appimage in _appimage_candidates():
        tool = _unpack_appimage(appimage)
        if tool:
            return tool
    return None


def _find_flatpak():
    if system.WINDOWS or not shutil.which("flatpak"):
        return None
    try:
        r = subprocess.run(["flatpak", "info", UPSCAYL_FLATPAK], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return {"cmd": ["flatpak", "run", "--command=/app/upscayl/resources/bin/upscayl-bin", UPSCAYL_FLATPAK],
            "models": "/app/upscayl/resources/models", "where": "Flatpak " + UPSCAYL_FLATPAK}


_found = {"at": 0.0, "value": None}


def find_upscayl(fresh=False):
    """{cmd, models, where} for the installed Upscayl, or None. A normal
    install first (no sandbox to start), then an AppImage, then the Flatpak. Asked at most
    once a minute — Settings reads it on every open. While it's missing,
    every few seconds: the tour's tools page asks again while someone
    installs it, and should say Found soon after."""
    wait = 60 if _found["value"] else 5
    if fresh or time.time() - _found["at"] > wait:
        _found["value"] = _find_native() or _find_appimage() or _find_flatpak()
        _found["at"] = time.time()
    return _found["value"]


def original_of(path):
    """Where the AniList original is kept beside its upscaled banner, so a
    model change can start again from it and switching off restores it."""
    return path.with_name(path.name[:-len(".banner.jpg")] + ".banner.orig.jpg")


_records_lock = threading.Lock()


def _records():
    try:
        return json.loads(system.read_bytes(config.DATA / "upscaled.json"))
    except (OSError, ValueError):
        return {}


def _save_records(rec):
    path = config.DATA / "upscaled.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=1, sort_keys=True), encoding="utf-8")
    system.replace(tmp, path)


def _dims(path):
    try:
        with open(path, "rb") as f:
            return image_dimensions(f.read(65536))
    except OSError:
        return None


def is_current(path):
    """This banner is the current model's upscale of its original (the
    record names the model and the file's size — a fresh download from
    AniList replaces the file and no longer matches)."""
    rec = _records().get(path.name)
    try:
        return bool(rec) and rec.get("model") == model_id() and rec.get("size") == path.stat().st_size
    except OSError:
        return False


def needs_upscale(path):
    """An AniList original, or an older model's upscale whose original was
    kept. An old upscale without its original is left alone."""
    dims = _dims(path)
    if not dims:
        return False
    if dims[0] < UPSCALED_WIDTH:
        return True
    return not is_current(path) and original_of(path).is_file()


def upscale_banner(path, tool=None):
    """Upscale one banner in place, keeping the original beside it. True
    when replaced, False when left alone; "blank" when Upscayl wrote a flat
    picture (a broken GPU run); ("fatal", message) when Upscayl cannot run
    on this machine (no Vulkan GPU, missing DLL, missing models)."""
    tool = tool or find_upscayl()
    if not tool:
        return False
    dims, orig = _dims(path), original_of(path)
    fresh = bool(dims) and dims[0] < UPSCALED_WIDTH
    src = path if fresh else orig
    if not src.is_file():
        return False
    out = path.with_suffix(".upscayl.jpg")
    name = style()
    model, tta = STYLES[name]
    try:
        cmd = [*tool["cmd"], "-i", str(src), "-o", str(out), "-m", tool["models"],
               "-n", model, "-f", "jpg", "-c", JPEG_QUALITY]
        if tta:
            cmd.append("-x")
        r = subprocess.run(cmd, capture_output=True, timeout=600, env=_run_env(), **system.quiet())
        if r.returncode == 0 and out.exists():
            res = out.read_bytes()
            if upscale_looks_sane(system.read_bytes(src), res):
                if fresh:
                    shutil.copyfile(path, orig)
                system.replace(out, path)
                with _records_lock:
                    rec = _records()
                    rec[path.name] = {"model": model_id(name), "size": len(res)}
                    _save_records(rec)
                _changed(path)
                return True
            if jpeg_looks_blank(res):
                util.log(f"upscale: {path.name} produced a blank picture")
                return "blank"
            util.log(f"upscale: {path.name} failed output sanity check")
        else:
            text = _output_text(r.stderr, r.stdout)
            detail = _error_detail(text)
            why = f"exit {r.returncode}" + (f": {detail}" if detail else "") if r.returncode != 0 else "no output file"
            util.log(f"upscale: {path.name} failed ({why})")
            err = fatal_error(r.returncode, r.stderr, r.stdout)
            if err:
                return ("fatal", err)
    except OSError as e:
        util.log(f"upscale: {path.name} failed to start ({e})")
        return ("fatal", "Upscayl couldn't be started. Reinstall Upscayl, then switch this off and on.")
    except Exception as e:
        util.log(f"upscale: {path.name} failed ({e})")
    finally:
        out.unlink(missing_ok=True)
    return False


def restore_originals():
    """Switching off: every upscaled banner goes back to its AniList
    original. An original left behind by a banner that was downloaded
    again since is stale and goes."""
    if not config.POSTERS.is_dir():
        return
    with _run_lock, _records_lock:
        rec = _records()
        for orig in config.POSTERS.glob("*.banner.orig.jpg"):
            banner = orig.with_name(orig.name[:-len(".banner.orig.jpg")] + ".banner.jpg")
            try:
                dims = _dims(banner)
                if (dims and dims[0] >= UPSCALED_WIDTH and banner.name in rec
                        and rec[banner.name].get("size") == banner.stat().st_size):
                    was = int(banner.stat().st_mtime)
                    system.replace(orig, banner)
                    # The original was saved in the second the upscale was
                    # written: a later date keeps their ?v= links apart, or a
                    # browser would keep showing the upscale (Decision 86).
                    t = max(time.time(), was + 1)
                    os.utime(banner, (t, t))
                    _changed(banner)
                else:
                    orig.unlink()
            except OSError:
                continue  # still upscaled: keep its record
            rec.pop(banner.name, None)
        _save_records(rec)
    from . import artsize  # artsize imports this module
    artsize.clear()


# The worker: one banner at a time (each run fills the GPU), paused while
# mpv plays so an episode never stutters. A blank result stops it — the GPU
# setup is broken and every further banner would come out blank too.
_lock = threading.Lock()
_queue = deque()
_queued = set()
_skipped = set()  # failed once this session: not retried until a restart
status = {"state": "idle", "done": 0, "left": 0, "error": None}
# Banners swapped since start (name -> its new ?v= stamp) and a counter the
# open page watches through /api/now, so it shows the new picture in place.
art = {"stamp": 0, "changed": {}}


def _changed(path):
    try:
        v = int(path.stat().st_mtime)
    except OSError:
        return
    # A restored original can carry the upscale's mtime to the second, and
    # the page only swaps a picture whose ?v= changed. Under _lock: the
    # worker writes while /api/now reads (never called with _lock held).
    with _lock:
        art["changed"][path.name] = max(v, int(time.time()), art["changed"].pop(path.name, 0) + 1)
        while len(art["changed"]) > 200:
            art["changed"].pop(next(iter(art["changed"])))
        art["stamp"] += 1


def art_payload():
    """For /api/now: None until a banner changed or one is being upscaled
    (the page then asks a little more often)."""
    with _lock:
        working = status["state"] == "working"
        if not (art["stamp"] or working):
            return None
        return {"stamp": art["stamp"], "changed": dict(art["changed"]), "working": working}
_worker = {"thread": None}
_run_lock = threading.Lock()  # one Upscayl run; switching off waits for it


def replaced(path):
    """AniList's new picture replaced this banner (TODO 179): an earlier
    failed try no longer stops it from being upscaled, and an open page
    swaps it in place."""
    path = Path(path)
    with _lock:
        _skipped.discard(path)
    _changed(path)


def queue_banner(path):
    """Upscale this banner later, if upscaling is on."""
    if not config.UPSCALE_BANNERS or status["state"] == "broken":
        return
    path = Path(path)
    with _lock:
        if path in _queued or path in _skipped:
            return
        _queued.add(path)
        _queue.append(path)
        status["left"] = len(_queue)
        if not (_worker["thread"] and _worker["thread"].is_alive()):
            _worker["thread"] = threading.Thread(target=_work, daemon=True)
            _worker["thread"].start()


def queue_all():
    """Every saved banner that is not upscaled yet."""
    if not config.UPSCALE_BANNERS or not config.POSTERS.is_dir():
        return
    for path in sorted(config.POSTERS.glob("*.banner.jpg")):
        if needs_upscale(path):
            queue_banner(path)


def turned_on():
    """Settings switched upscaling on: look for Upscayl again, clear an old
    stop, and work through the saved banners. Queued before it returns,
    so the switch's answer already says "working"."""
    find_upscayl(fresh=True)
    with _lock:
        _skipped.clear()
        status.update(state="idle", error=None)
    queue_all()


def style_changed():
    """Settings picked another look: every banner whose original was kept
    is redone from it."""
    with _lock:
        _skipped.clear()
    queue_all()


def _playing():
    from . import player
    with player._active_lock:
        return bool(player._active)


def _work():
    consecutive_fail = 0
    while True:
        with _lock:
            if not _queue or not config.UPSCALE_BANNERS:
                _queue.clear()
                _queued.clear()
                status.update(left=0, state="broken" if status["state"] == "broken" else "idle")
                # Gone under the lock queue_banner takes, as lengths._work:
                # a banner queued from here on starts a worker of its own.
                if _worker["thread"] is threading.current_thread():
                    _worker["thread"] = None
                return
            path = _queue[0]
            status["state"] = "working"
        while _playing() and config.UPSCALE_BANNERS:
            time.sleep(5)
        tool = find_upscayl()
        # Taken off the queue before the run lock goes: a new AniList
        # picture saved right after (metadata.save_art waits for this lock)
        # then queues the banner again instead of finding it still queued.
        with _run_lock:
            run = tool and config.UPSCALE_BANNERS and needs_upscale(path)
            result = upscale_banner(path, tool) if run else False
            fatal = result[1] if isinstance(result, tuple) and result[0] == "fatal" else None
            with _lock:
                _queue.popleft()
                _queued.discard(path)
                status["left"] = len(_queue)
                if result is True:
                    status["done"] += 1
                    consecutive_fail = 0
                else:
                    _skipped.add(path)
                    if run and not fatal and result != "blank":
                        consecutive_fail += 1
                        if consecutive_fail >= 3:
                            fatal = "Upscayl failed repeatedly. Check hub.log, then switch this off and on."
                if not tool or result == "blank" or fatal:
                    if result == "blank":
                        status.update(state="broken", error=None)
                    elif fatal:
                        status.update(state="broken", error=fatal)
                    _queue.clear()
                    _queued.clear()
                    status["left"] = 0


def payload():
    """For Settings: whether it's on, where Upscayl is, and how far the
    worker got. state: off / missing / idle / working / broken."""
    tool = find_upscayl()
    state = status["state"]
    if not config.UPSCALE_BANNERS:
        state = "off"
    elif not tool and state != "working":
        state = "missing"
    return {"on": config.UPSCALE_BANNERS, "found": tool["where"] if tool else None,
            "flatpak": bool(tool) and tool["cmd"][0] == "flatpak",
            "state": state, "done": status["done"], "left": status["left"],
            "error": status["error"] if state == "broken" else None,
            "style": style(), "styles": list(STYLES)}
