"""Is the built zip sound? GitHub runs this after build.ps1 (TODO 148), and it
works by hand too: python desktop\\windows\\smoke.py
Reads the zip's raw entries, unpacks it into a folder with a space, and starts
the hub on the bundled Python. The app window itself isn't tested here."""

import json
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ZIP = REPO / "desktop" / "target" / "AnimeHub-windows-x64.zip"
NEEDED = ("AnimeHub.exe", "README.txt", "Add to Start menu.cmd", "python/python.exe", "python/vcruntime140.dll",
          "app/bundled/LICENSE-python.txt", "app/bundled/cacert.pem", "app/bundled/LICENSE-certifi.txt",
          "app/hub.py", "app/animehub/server.py", "app/web/index.html", "app/LICENSE",
          "app/mpv/skip-credits.lua", "app/mpv/player-soft.lua", "app/mpv/player-deck.lua", "app/mpv/player-menus.lua", "app/mpv/player-glass.glsl", "app/mpv/player-mouse.lua",
          "app/mpv/player-thumb.lua", "app/mpv/player-wait.lua", "app/mpv/sub-easyread.lua", "app/mpv/sub-restyle.lua", "app/mpv/quick-start.lua", "app/mpv/keep-ready.lua", "app/mpv/stream-guard.lua", "app/mpv/LICENSE-thumbfast.txt",
          "app/web/icons/LICENSE-lucide.txt", "app/web/vendor/LICENSE-hls.js.txt", "app/web/vendor/hls.min.js")
# Every bundled font and its license, as the repo has them (a new font is checked without editing this list).
NEEDED += tuple(f"app/{p.relative_to(REPO).as_posix()}" for p in sorted((REPO / "mpv" / "fonts").glob("*.ttf")))
NEEDED += tuple(f"app/{p.relative_to(REPO).as_posix()}" for p in sorted((REPO / "web" / "fonts").glob("OFL-*.txt")))
ICONS = 9


def raw_names(data):
    """Entry names as stored: zipfile turns "\\" into "/" when it reads them.
    Walks the central directory from where the end record says it starts (a
    "PK\\1\\2" inside compressed data would fool a scan from byte 0)."""
    end = data.rfind(b"PK\x05\x06")
    assert end >= 0, "no end of central directory record"
    count, dir_size, i = struct.unpack("<HII", data[end + 10:end + 20])
    assert 0xFFFFFFFF not in (dir_size, i) and count != 0xFFFF, "zip64 archive: not expected here"
    names = []
    for _ in range(count):
        assert data[i:i + 4] == b"PK\x01\x02", f"bad central directory entry at {i}"
        size, extra, comment = struct.unpack("<HHH", data[i + 28:i + 34])
        names.append(data[i + 46:i + 46 + size].decode())
        i += 46 + size + extra + comment
    return names


def pe_imports(data):
    """DLL names imported by a PE/PE32+ binary (standard + delay-load)."""
    assert data[:2] == b"MZ" and len(data) >= 0x40, "not a Windows executable"
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    assert data[pe_off:pe_off + 4] == b"PE\0\0", "bad PE header"
    coff = pe_off + 4
    num_sec = struct.unpack_from("<H", data, coff + 2)[0]
    opt_size = struct.unpack_from("<H", data, coff + 16)[0]
    opt = coff + 20
    magic = struct.unpack_from("<H", data, opt)[0]
    assert magic in (0x10B, 0x20B), f"unexpected PE magic: {magic:#x}"
    dd_off = opt + (112 if magic == 0x20B else 96)
    num_dd = struct.unpack_from("<I", data, dd_off - 4)[0]
    sec_off = opt + opt_size
    sections = []
    for i in range(num_sec):
        vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", data, sec_off + i * 40 + 8)
        sections.append((vaddr, max(vsize, rsize), rsize, rptr))

    def rva_to_off(rva):
        for va, span, rsize, rp in sections:
            if va <= rva < va + span and rva - va < rsize:
                return rp + (rva - va)
        return None

    def read_cstr(rva):
        off = rva_to_off(rva)
        assert off is not None, f"unmapped import RVA {rva:#x}"
        return data[off:data.index(b"\0", off)].decode("ascii", "replace")

    dlls = []
    # Standard import directory (index 1, 20-byte descriptors, Name RVA at +12).
    if num_dd > 1:
        imp_rva = struct.unpack_from("<I", data, dd_off + 8)[0]
        off = rva_to_off(imp_rva) if imp_rva else None
        while off is not None:
            orig, _, _, name_rva, first = struct.unpack_from("<IIIII", data, off)
            if orig == 0 and name_rva == 0 and first == 0:
                break
            dlls.append(read_cstr(name_rva))
            off += 20
    # Delay-load import directory (index 13, 32-byte descriptors, szName RVA at +4).
    if num_dd > 13:
        dimp_rva = struct.unpack_from("<I", data, dd_off + 13 * 8)[0]
        off = rva_to_off(dimp_rva) if dimp_rva else None
        while off is not None:
            attrs, name_rva = struct.unpack_from("<II", data, off)
            if attrs == 0 and name_rva == 0:
                break
            if attrs & 1:  # RVA-based (standard on PE32+)
                dlls.append(read_cstr(name_rva))
            off += 32
    return dlls


def _is_vcpp_runtime(dll):
    low = dll.lower()
    return low.startswith(("vcruntime", "msvcp", "concrt"))


def check_runtime_deps(z):
    """A clean Windows 10/11 PC has no Visual C++ Redistributable installed:
    AnimeHub.exe must not need VCRUNTIME140.dll (statically linked CRT via
    desktop/.cargo/config.toml), and anything under python/ that needs one
    must find it bundled in python/ (TODO 325)."""
    exe_dlls = pe_imports(z.read("AnimeHub/AnimeHub.exe"))
    assert any(d.lower() == "kernel32.dll" for d in exe_dlls), f"could not read AnimeHub.exe imports: {exe_dlls}"
    bad = [d for d in exe_dlls if _is_vcpp_runtime(d)]
    assert not bad, f"AnimeHub.exe dynamically links VC++ runtime DLLs (needs +crt-static): {bad}"

    py_bundled = {n.rsplit("/", 1)[-1].lower() for n in z.namelist()
                  if n.startswith("AnimeHub/python/") and n.lower().endswith(".dll")}
    for name in z.namelist():
        if name.startswith("AnimeHub/python/") and name.lower().endswith((".exe", ".dll", ".pyd")):
            blob = z.read(name)
            if blob[:2] != b"MZ":
                continue
            missing = [d for d in pe_imports(blob) if _is_vcpp_runtime(d) and d.lower() not in py_bundled]
            assert not missing, f"{name} needs unbundled VC++ runtime DLLs: {missing}"


def check_python_folder(z):
    """python/ is python.org's zip and nothing else, but for the ._pth line:
    up to build 606 the updater refuses any other python/ (Decision 129)."""
    pin = re.search(r'\$PyVersion = "([\d.]+)"', (REPO / "desktop" / "windows" / "build.ps1").read_text(encoding="utf-8"))[1]
    with zipfile.ZipFile(ZIP.parent / "tools" / f"python-{pin}-embed-amd64.zip") as official:
        want = {i.filename: i.CRC for i in official.infolist() if not i.is_dir() and not i.filename.endswith("._pth")}
    top = "AnimeHub/python/"
    got = {i.filename[len(top):]: i.CRC for i in z.infolist()
           if i.filename.startswith(top) and not i.is_dir() and not i.filename.endswith("._pth")}
    odd = sorted(n for n in want.keys() | got.keys() if want.get(n) != got.get(n))
    assert not odd, f"python/ is not python.org's own: {odd}"


def check_entries(z, data):
    names = raw_names(data)
    assert names and all("\\" not in n for n in names), "backslashes in the zip's paths"
    assert all(n.startswith("AnimeHub/") for n in names), "not one AnimeHub folder"
    missing = [n for n in NEEDED if "AnimeHub/" + n not in names]
    assert not missing, f"missing: {missing}"
    junk = [n for n in names if "__pycache__" in n or "/tests/" in n or "Work/" in n]
    assert not junk, f"doesn't belong in the zip: {junk[:5]}"
    assert z.read("AnimeHub/AnimeHub.exe").count(b"\x89PNG\r\n\x1a\n") >= ICONS, "the exe lost its icon"
    exe = z.read("AnimeHub/AnimeHub.exe")
    assert b"PerMonitorV2" in exe, "AnimeHub.exe has no manifest: its menus blur on scaled screens"
    assert "VS_VERSION_INFO".encode("utf-16le") in exe, "AnimeHub.exe has no name for Task Manager"
    check_runtime_deps(z)
    check_python_folder(z)
    code = [n for n in names if n.endswith((".py", ".js", ".lua"))]
    provider = [n for n in code if "/app/" in n and re.search(rb"allanime|hianime", z.read(n))]
    assert not provider, f"provider code: {provider}"  # Decision 1
    print(f"entries ok: {len(names)}, no backslashes, exe has its icon, no VC++ runtime DLL needed, no provider code")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
        return r.read()


def check_running(z, base):
    z.extractall(base)
    app = base / "AnimeHub"
    python = app / "python" / "python.exe"
    # The modules the hub can't work without; an embeddable Python leaves some out.
    subprocess.run([python, "-c", "import ctypes, sqlite3, ssl, zlib"], check=True)
    # Clean Windows installs ship ~15 cached root CAs: verify the bundled Mozilla
    # CA file loads on top of the Windows store inside the packaged Python (TODO 326).
    subprocess.run([python, "-c",
                    "import ssl; from animehub import system; "
                    "assert system.install_ca_bundle(), 'CA bundle not loaded'; "
                    "n = ssl.create_default_context().cert_store_stats()['x509_ca']; "
                    "assert n >= 100, f'expected >=100 CAs, got {n}'"], check=True)
    show = base / "Anime 日本語" / "Show"
    show.mkdir(parents=True)
    (show / "Show - 01.mkv").touch()
    port = free_port()
    config = base / "config.json"
    config.write_text(json.dumps({"library_root": str(show.parent), "port": port, "window": "none",
                                  "data_dir": str(base / "data")}), encoding="utf-8")
    # A file, as the wrapper does: Python printing "→" to one crashed the hub once.
    with open(base / "hub.log", "wb") as log:
        hub = subprocess.Popen([python, app / "app" / "hub.py", "--no-browser", "--config", config], stdout=log, stderr=log)
    try:
        for _ in range(60):
            assert hub.poll() is None, "the hub stopped:\n" + (base / "hub.log").read_text(encoding="utf-8", errors="replace")
            try:
                page = get(port, "/")
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise AssertionError("the hub never answered")
        assert b"app.js" in page, "no app page"
        s = json.loads(get(port, "/api/settings"))
        assert s["port"] == port and s["stream"]["can_get"] is False, s
        shows = [x["title"] for x in json.loads(get(port, "/api/library"))["shows"]]
        assert shows == ["Show"], shows
        print("bundled Python ok: hub answers, a Japanese folder name scans")
    finally:
        hub.kill()
        hub.wait()


def main():
    data = ZIP.read_bytes()
    print(f"{ZIP.name}: {len(data) / 1e6:.1f} MB")
    with zipfile.ZipFile(ZIP) as z:
        assert z.testzip() is None, "damaged zip"
        check_entries(z, data)
        base = Path(tempfile.mkdtemp(prefix="anime hub zip "))
        try:
            check_running(z, base)
        finally:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
