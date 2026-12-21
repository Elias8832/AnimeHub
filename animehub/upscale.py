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
import uuid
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


# Vulkan / ncnn errors upscayl-bin prints when a tile fails mid-run while
# still writing a partial-black output and exiting 0 (e.g. VRAM contention).
_VULKAN_ERROR = re.compile(
    rb"(?:vk(?:QueueSubmit|WaitForFences|AllocateMemory|AllocateCommandBuffers|"
    rb"AllocateDescriptorSets|BeginCommandBuffer|EndCommandBuffer|"
    rb"CreateBuffer|CreateImage|CreateImageView|CreateComputePipelines|"
    rb"CreateShaderModule|CreateDevice|CreateInstance|FlushMappedMemoryRanges|"
    rb"InvalidateMappedMemoryRanges|ResetCommandBuffer|ResetFences)\s+failed[^\r\n]*|"
    rb"FATAL ERROR![^\r\n]*|"
    rb"compile[_ ]spir-?v[_ ]module failed[^\r\n]*|"
    rb"create_shader_module failed[^\r\n]*)",
    re.IGNORECASE,
)

# Downsampled luma grid for catching partial-black / corrupted tiles that
# slip past jpeg_looks_blank()'s whole-file ratio (half-black Bocchi banner:
# 1.15x whole-file ratio, 50% blackened cells vs 0.00% across 196 healthy banners).
GRID_W, GRID_H = 40, 10


def vulkan_error(stderr, stdout=b""):
    """First Vulkan/ncnn failure line in upscayl-bin's output, or None."""
    for blob in (stderr or b"", stdout or b""):
        if isinstance(blob, str):
            blob = blob.encode("utf-8", "replace")
        m = _VULKAN_ERROR.search(blob)
        if m:
            return m.group(0).decode("utf-8", "replace").strip()
    return None


def _luma_grid(path):
    """40×10 grayscale average of `path` via mpv (same rawvideo seam as
    alpics._opaque, works on Linux and Windows), or None if mpv isn't
    available or can't decode the picture."""
    exe = system.find_program("mpv")
    if not exe:
        return None
    path = Path(path)
    raw = path.with_name(f".{uuid.uuid4().hex[:12]}.luma")
    cmd = [exe, "--no-config", "--load-scripts=no", "--really-quiet", "--msg-level=all=no", "--audio=no",
           "--frames=1", "--of=rawvideo", "--ovc=rawvideo",
           f"--vf=lavfi=[format=rgb24,scale={GRID_W}:{GRID_H}:flags=area,format=gray]",
           f"--o={raw}", str(path)]
    try:
        subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, **system.quiet())
        data = raw.read_bytes()
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        raw.unlink(missing_ok=True)
    return data if len(data) == GRID_W * GRID_H else None


def grids_match(src_grid, out_grid):
    """True when the upscaled banner's brightness map still matches its
    source (catches failed/blacked-out tile rows without tripping on banners
    whose original artwork already has black borders)."""
    n = len(src_grid)
    if not n or len(out_grid) != n:
        return False
    blackened = sum(1 for a, b in zip(src_grid, out_grid) if a >= 24 and b <= 4) / n
    if blackened >= 0.02:
        return False
    corrupt = sum(1 for a, b in zip(src_grid, out_grid) if abs(a - b) >= 60) / n
    if corrupt >= 0.03:
        return False
    mean_diff = sum(abs(a - b) for a, b in zip(src_grid, out_grid)) / n
    return mean_diff <= 25


def picture_matches(src_path, out_path):
    """Verify the upscaled file visually matches its source via _luma_grid.
    Skips gracefully when mpv is absent or the source itself isn't decodable;
    rejects an unreadable output when the source decoded cleanly."""
    src_grid = _luma_grid(src_path)
    if src_grid is None:
        return True
    out_grid = _luma_grid(out_path)
    if out_grid is None:
        return False
    return grids_match(src_grid, out_grid)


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
            if jpeg_looks_blank(res):
                util.log(f"upscale: {path.name} produced a blank picture")
                return "blank"
            err = vulkan_error(r.stderr, r.stdout)
            if err:
                util.log(f"upscale: rejected {path.name} ({err})")
                fatal = fatal_error(r.returncode, r.stderr, r.stdout)
                return ("fatal", fatal) if fatal else False
            if upscale_looks_sane(system.read_bytes(src), res) and picture_matches(src, out):
                if fresh:
                    shutil.copyfile(path, orig)
                system.replace(out, path)
                with _records_lock:
                    rec = _records()
                    rec[path.name] = {"model": model_id(name), "size": len(res)}
                    _save_records(rec)
                _changed(path)
                return True
            util.log(f"upscale: rejected damaged output for {path.name}")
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


def restore_originals(gen=None):
    """Switching off: every upscaled banner goes back to its AniList
    original. An original left behind by a banner that was downloaded
    again since is stale and goes. If upscaling is turned back on while
    this waits or runs (`gen != _gen`), it stops cleanly and queues any
    already-restored banners."""
    if not config.POSTERS.is_dir():
        return
    aborted = False
    with _run_lock, _records_lock:
        if gen is not None and _gen != gen:
            return
        rec = _records()
        for orig in config.POSTERS.glob("*.banner.orig.jpg"):
            if gen is not None and _gen != gen:
                aborted = True
                break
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
    if aborted and config.UPSCALE_BANNERS:
        queue_all()


# The worker: one banner at a time (each run fills the GPU), paused while
# mpv plays so an episode never stutters. A blank result stops it — the GPU
# setup is broken and every further banner would come out blank too.
_lock = threading.Lock()
_queue = deque()
_queued = set()
_skipped = set()  # failed once this session: not retried until a restart
_fetching = set()  # an opened show's banner on its way from AniList
_current = None  # the banner the worker is on (no longer in _queue)
_viewed = None  # (path, url) of the show opened last: a full pass starts with it
status = {"state": "idle", "done": 0, "left": 0, "error": None}


def _left():
    return len(_queue) + (1 if _current is not None else 0)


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
_gen = 0  # bumped on off/on toggles so a superseded restore_originals() stops


def replaced(path):
    """AniList's new picture replaced this banner (TODO 179): an earlier
    failed try no longer stops it from being upscaled, and an open page
    swaps it in place."""
    path = Path(path)
    with _lock:
        _skipped.discard(path)
    _changed(path)


def _start():
    """Queue changed: say so and make sure a worker runs (holding _lock)."""
    status.update(left=_left(), state="working")
    if not (_worker["thread"] and _worker["thread"].is_alive()):
        _worker["thread"] = threading.Thread(target=_work, daemon=True)
        _worker["thread"].start()


def queue_banner(path):
    """Upscale this banner later, if upscaling is on."""
    if not config.UPSCALE_BANNERS or status["state"] == "broken":
        return
    path = Path(path)
    with _lock:
        if path == _current or path in _queued or path in _skipped:
            return
        _queued.add(path)
        _queue.append(path)
        _start()


def prioritize(path, url=None):
    """A show was opened: its banner is next in line. A show with no folder
    and no linked release has its banner only on AniList (`url`): that one
    is saved first, in the background."""
    global _viewed
    path = Path(path)
    _viewed = (path, url)
    if not config.UPSCALE_BANNERS or status["state"] == "broken":
        return
    if not path.is_file():
        if url:
            _fetch(path, url)
        return
    if not needs_upscale(path):
        return
    with _lock:
        if path == _current or path in _skipped:
            return
        if path in _queued:
            _queue.remove(path)
        _queued.add(path)
        _queue.appendleft(path)
        _start()


def _fetch(path, url):
    """Save an opened show's AniList banner, then put it next in line —
    unless another show was opened meanwhile, which goes first then."""
    with _lock:
        if path in _fetching:
            return
        _fetching.add(path)

    def run():
        try:
            from . import metadata  # metadata imports this module
            # Asked here, not in prioritize: looking for Upscayl can take a
            # moment, and the page is waiting on that call.
            if find_upscayl() and metadata.save_art(url, path) and _viewed and _viewed[0] == path:
                prioritize(path)
        finally:
            with _lock:
                _fetching.discard(path)

    threading.Thread(target=run, daemon=True).start()


def queue_all():
    """Every saved banner that is not upscaled yet, the show opened last first."""
    if not config.UPSCALE_BANNERS or not config.POSTERS.is_dir():
        return
    if _viewed:
        prioritize(*_viewed)
    for path in sorted(config.POSTERS.glob("*.banner.jpg")):
        if needs_upscale(path):
            queue_banner(path)


def turned_on():
    """Settings switched upscaling on: look for Upscayl again, clear an old
    stop, and work through the saved banners. Queued before it returns,
    so the switch's answer already says "working"."""
    global _gen
    find_upscayl(fresh=True)
    with _lock:
        _gen += 1
        _skipped.clear()
        status.update(state="working" if (_queue or _current is not None) else "idle", error=None)
    queue_all()


def turned_off():
    """Settings switched upscaling off: restore originals in the background,
    tagged with this toggle's generation so a quick toggle back on aborts it."""
    global _gen
    with _lock:
        _gen += 1
        gen = _gen
    threading.Thread(target=restore_originals, args=(gen,), daemon=True).start()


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
    global _current
    consecutive_fail = 0
    while True:
        with _lock:
            if not _queue or not config.UPSCALE_BANNERS:
                _queue.clear()
                _queued.clear()
                _current = None
                status.update(left=0, state="broken" if status["state"] == "broken" else "idle")
                # Gone under the lock queue_banner takes, as lengths._work:
                # a banner queued from here on starts a worker of its own.
                if _worker["thread"] is threading.current_thread():
                    _worker["thread"] = None
                return
            path = _queue.popleft()
            _queued.discard(path)
            _current = path
            status["state"] = "working"
        while _playing() and config.UPSCALE_BANNERS:
            time.sleep(5)
        tool = find_upscayl()
        # Taken off the queue before the run lock goes: a new AniList
        # picture saved right after (metadata.save_art waits for this lock)
        # then queues the banner again instead of finding it still queued.
        with _run_lock:
            run = tool and config.UPSCALE_BANNERS and needs_upscale(path)
            look = model_id()
            result = upscale_banner(path, tool) if run else False
            again = result is True and model_id() != look  # another look was picked meanwhile
            fatal = result[1] if isinstance(result, tuple) and result[0] == "fatal" else None
            with _lock:
                _current = None
                if result is True:
                    status["done"] += 1
                    consecutive_fail = 0
                    if again and path not in _queued:
                        _queued.add(path)
                        _queue.appendleft(path)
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
                status["left"] = _left()


def payload():
    """For Settings: whether it's on, where Upscayl is, and how far the
    worker got. state: off / missing / idle / working / broken."""
    tool = find_upscayl()
    with _lock:
        state = status["state"]
        done, left, error = status["done"], status["left"], status["error"]
    if not config.UPSCALE_BANNERS:
        state = "off"
    elif not tool and state != "working":
        state = "missing"
    return {"on": config.UPSCALE_BANNERS, "found": tool["where"] if tool else None,
            "flatpak": bool(tool) and tool["cmd"][0] == "flatpak",
            "state": state, "done": done, "left": left,
            "error": error if state == "broken" else None,
            "style": style(), "styles": list(STYLES)}
