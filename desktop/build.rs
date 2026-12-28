/* Windows (TODO 74): give the .exe the app icon, its name for Task Manager and
   Explorer, and a manifest (sharp menus on scaled screens). They go into a
   .res file written here (no .rc: windres would need a C preprocessor);
   the GNU toolchain turns it into an object with binutils' windres, MSVC's
   linker takes the .res as it is. Without windres the build still works —
   the exe just has no icon. Nothing happens for other targets. */

use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::Command;

// The small ones are drawn on their own pixel grid: Windows shows 16 (title
// bar, tray), 24 (taskbar) and 48 (desktop), and more on scaled screens.
const ICONS: [(&str, u8); 9] = [
    ("icons/windows/16x16.png", 16),
    ("icons/windows/20x20.png", 20),
    ("icons/windows/24x24.png", 24),
    ("icons/windows/32x32.png", 32),
    ("icons/windows/40x40.png", 40),
    ("icons/windows/48x48.png", 48),
    ("icons/windows/64x64.png", 64),
    ("icons/128x128.png", 128),
    ("icons/256x256.png", 0),
];

const MANIFEST: &str = r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <dependency><dependentAssembly><assemblyIdentity type="win32" name="Microsoft.Windows.Common-Controls" version="6.0.0.0" processorArchitecture="*" publicKeyToken="6595b64144ccf1df" language="*"/></dependentAssembly></dependency>
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3"><security><requestedPrivileges><requestedExecutionLevel level="asInvoker" uiAccess="false"/></requestedPrivileges></security></trustInfo>
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1"><application><supportedOS Id="{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}"/></application></compatibility>
  <application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings>
    <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true/pm</dpiAware>
    <dpiAwareness xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">PerMonitorV2, PerMonitor</dpiAwareness>
    <longPathAware xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">true</longPathAware>
  </windowsSettings></application>
</assembly>
"#;

fn main() {
    for (png, _) in ICONS {
        println!("cargo:rerun-if-changed={png}");
    }
    if env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }
    let out = PathBuf::from(env::var("OUT_DIR").unwrap());
    let res = out.join("anime-hub.res");
    fs::write(&res, resources()).unwrap();
    if env::var("CARGO_CFG_TARGET_ENV").as_deref() == Ok("msvc") {
        println!("cargo:rustc-link-arg-bins={}", res.display());
        return;
    }
    let obj = out.join("anime-hub-res.o");
    let target = if env::var("CARGO_CFG_TARGET_ARCH").as_deref() == Ok("x86") { "pe-i386" } else { "pe-x86-64" };
    let ok = Command::new(env::var("WINDRES").unwrap_or_else(|_| "windres".into()))
        .args(["-J", "res", "-O", "coff", "--target", target, "-i"])
        .arg(&res)
        .arg("-o")
        .arg(&obj)
        .status()
        .is_ok_and(|s| s.success());
    if ok {
        println!("cargo:rustc-link-arg-bins={}", obj.display());
    } else {
        println!("cargo:warning=windres not found (binutils) — the exe gets no icon");
    }
}

/// A .res with one RT_ICON per PNG (Vista+ reads PNG icons), the
/// RT_GROUP_ICON that lists them (id 1: Explorer shows the first group), the
/// manifest and the version block.
fn resources() -> Vec<u8> {
    let mut res = Vec::new();
    entry(&mut res, 0, 0, 0, &[]); // a .res starts with an empty entry
    let mut group = vec![0, 0, 1, 0];
    group.extend((ICONS.len() as u16).to_le_bytes());
    for (i, (png, size)) in ICONS.iter().enumerate() {
        let data = fs::read(png).unwrap();
        let id = i as u16 + 1;
        group.extend([*size, *size, 0, 0]); // width, height (0 = 256), colours, reserved
        group.extend(1u16.to_le_bytes()); // planes
        group.extend(32u16.to_le_bytes()); // bits per pixel
        group.extend((data.len() as u32).to_le_bytes());
        group.extend(id.to_le_bytes());
        entry(&mut res, 3, id, 0x1010, &data); // RT_ICON, moveable | discardable
    }
    entry(&mut res, 14, 1, 0x1030, &group); // RT_GROUP_ICON, + pure
    entry(&mut res, 16, 1, 0x0030, &version_info()); // RT_VERSION
    entry(&mut res, 24, 1, 0x0030, MANIFEST.as_bytes()); // RT_MANIFEST, 1 = an exe's own
    res
}

/// VS_VERSIONINFO: "Anime Hub" instead of the file name in Task Manager,
/// Explorer and the taskbar. No version numbers: app\ updates without the exe.
fn version_info() -> Vec<u8> {
    let mut fixed = vec![0u8; 52]; // VS_FIXEDFILEINFO
    fixed[..4].copy_from_slice(&0xFEEF_04BDu32.to_le_bytes());
    fixed[4..8].copy_from_slice(&0x0001_0000u32.to_le_bytes());
    fixed[32..36].copy_from_slice(&0x0004_0004u32.to_le_bytes()); // Windows NT, 32/64-bit
    fixed[36..40].copy_from_slice(&1u32.to_le_bytes()); // an application
    let strings: Vec<Vec<u8>> = [
        ("FileDescription", "Anime Hub"),
        ("InternalName", "AnimeHub"),
        ("OriginalFilename", "AnimeHub.exe"),
        ("ProductName", "Anime Hub"),
    ]
    .iter()
    .map(|(key, value)| {
        let text: Vec<u8> = value.encode_utf16().chain(Some(0)).flat_map(u16::to_le_bytes).collect();
        block(key, 1, (text.len() / 2) as u16, &text, &[])
    })
    .collect();
    let table = block("040904b0", 1, 0, &[], &strings); // en-US, UTF-16
    let translation = block("Translation", 0, 4, &[0x09, 0x04, 0xb0, 0x04], &[]);
    block("VS_VERSION_INFO", 0, 52, &fixed, &[
        block("StringFileInfo", 1, 0, &[], &[table]),
        block("VarFileInfo", 1, 0, &[], &[translation]),
    ])
}

/// One node of VS_VERSIONINFO: length, value length, type, key, value and
/// children, each on a 4-byte boundary.
fn block(key: &str, kind: u16, value_len: u16, value: &[u8], children: &[Vec<u8>]) -> Vec<u8> {
    let mut b = vec![0, 0];
    b.extend(value_len.to_le_bytes());
    b.extend(kind.to_le_bytes());
    b.extend(key.encode_utf16().chain(Some(0)).flat_map(u16::to_le_bytes));
    for part in std::iter::once(value).chain(children.iter().map(Vec::as_slice)) {
        b.resize(b.len().next_multiple_of(4), 0);
        b.extend(part);
    }
    let len = (b.len() as u16).to_le_bytes();
    b[..2].copy_from_slice(&len);
    b
}

fn entry(res: &mut Vec<u8>, kind: u16, name: u16, flags: u16, data: &[u8]) {
    res.extend((data.len() as u32).to_le_bytes());
    res.extend(32u32.to_le_bytes()); // header size
    res.extend([0xff, 0xff]);
    res.extend(kind.to_le_bytes());
    res.extend([0xff, 0xff]);
    res.extend(name.to_le_bytes());
    res.extend(0u32.to_le_bytes()); // data version
    res.extend(flags.to_le_bytes());
    res.extend((if kind == 0 { 0u16 } else { 0x0409 }).to_le_bytes()); // language: en-US
    res.extend(0u32.to_le_bytes()); // version
    res.extend(0u32.to_le_bytes()); // characteristics
    res.extend(data);
    while res.len() % 4 != 0 {
        res.push(0);
    }
}
