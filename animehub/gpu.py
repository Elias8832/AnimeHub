"""Normal video starts through OpenGL where Vulkan is slow to start
(Decision 138): NVIDIA's own driver on Linux takes about half a second to set
Vulkan up, on every start. mpv/quick-start.lua makes the pick, before mpv
opens its window. An online stream tells mpv its format in time; a file
doesn't, so the hub looks at it (ffprobe, ~40 ms) while it gets the rest of
the start ready."""

import json
import os
import subprocess
from pathlib import Path

from . import system
from .config import QUICK_START_LUA

DRM = Path("/sys/class/drm")
LOOK_WAIT = 0.3  # a slow disk: rather a normal start than a late one
PLAIN = ("yuv420p", "yuvj420p", "nv12")
_looked = {}     # path -> ((size, mtime), 8-bit SDR?)


def helps():
    """Whether every screen in use hangs on NVIDIA's own driver. On a laptop
    whose screen hangs on the other chip, OpenGL would draw there instead."""
    if system.WINDOWS or system.ANDROID:
        return False
    found = False
    try:
        for out in DRM.glob("card*-*"):
            if (out / "status").read_text().strip() != "connected":
                continue
            if os.path.basename(os.path.realpath(DRM / out.name.split("-")[0] / "device" / "driver")) != "nvidia":
                return False
            found = True
    except OSError:
        return False
    return found


def look(path):
    """Start looking at a file: hand the result to plain()."""
    try:
        st = os.stat(path)
        key = (st.st_size, st.st_mtime_ns)
        hit = _looked.get(str(path))
        if hit and hit[0] == key:
            return hit[1]
        exe = system.find_program("ffprobe") if QUICK_START_LUA.exists() and helps() else None
        if not exe:
            return False
        proc = subprocess.Popen([exe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                                 "stream=pix_fmt,color_transfer", "-of", "json", str(path)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return str(path), key, proc
    except OSError:
        return False


def plain(looking):
    """What look() found: True only for 8-bit SDR video."""
    if isinstance(looking, bool):
        return looking
    path, key, proc = looking
    try:
        out, _ = proc.communicate(timeout=LOOK_WAIT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return False
    try:
        v = json.loads(out)["streams"][0]
    except (ValueError, KeyError, IndexError):
        return False
    ok = v.get("pix_fmt") in PLAIN and v.get("color_transfer") not in ("smpte2084", "arib-std-b67")
    _looked[path] = (key, ok)
    return ok


def args(path=str, plain_file=False):
    """mpv's flags for it, or none where it wouldn't help. `path`: see
    player.design_args."""
    script = path(QUICK_START_LUA) if QUICK_START_LUA.exists() and helps() else None
    if not script:
        return []
    return [f"--script={script}", *(["--script-opts-append=animehub-quick-plain=yes"] if plain_file else [])]
