/* Anime Hub desktop wrapper (Decision 26, chromium-engine variant).
   Spawns hub.py as a child (kernel-leashed via PR_SET_PDEATHSIG), waits for
   its port, then opens the UI in a dedicated-profile Chromium app-mode
   window — no tabs, no address bar, own window class. When that window
   closes, the hub is killed: close = quit — unless "keep running after
   closing" or "start at login" is on (Decision 51). Then this process stays,
   without a window, holding the hub on its leash, and a later launch only
   opens a window. Both switches off and no window left: the hub stops.
   `--background` is the same with no window from the start (the login entry).
   While it stays, a tray icon offers Open and Quit.

   Why not a Tauri/webkit2gtk window? Found live on NVIDIA + Wayland
   (RTX 4070 Ti SUPER, Hyprland, 2026-10-17): webkit2gtk's DMABUF renderer
   crashes GTK outright, and every fallback (DMABUF disabled, compositing
   disabled, X11/XWayland, Mesa EGL on the iGPU) renders the app at ~5 fps.
   Chromium provably renders this UI at full speed on the same machine, so
   the wrapper drives it directly. Tauri/webkit are gone from the build.

   A second launch while the app is open just asks Chromium for one more
   app window (the profile's own singleton does the handoff) and exits
   without touching the running hub. On Windows it brings the open window to
   the front instead, and a notification's `animehub:` link does the same
   (TODO 357).

   Windows (TODO 74, Decision 40): the same flow. A Job Object is the
   leash instead of PR_SET_PDEATHSIG, a named mutex the singleton instead
   of flock, %APPDATA% / %LOCALAPPDATA% the folders (as animehub/config.py),
   and the hub runs on the Python bundled beside the exe (python\). No
   console window: errors show in a message box. */
#![cfg_attr(windows, windows_subsystem = "windows")]

use std::fs;
use std::net::TcpStream;
use std::path::PathBuf;
use std::process::{Child, Command};
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::{Duration, Instant};

#[cfg(unix)]
use std::fs::File;
#[cfg(unix)]
use std::os::fd::AsRawFd;
#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;
#[cfg(unix)]
use std::path::Path;
#[cfg(unix)]
use std::os::unix::process::CommandExt;

#[cfg(unix)]
use libc::flock;

#[cfg(unix)]
mod tray;
#[cfg(windows)]
mod windows;

/// Set by the tray's Quit.
pub static QUIT: AtomicBool = AtomicBool::new(false);

/// The per-user data dir: XDG_DATA_HOME, else ~/.local/share (Windows:
/// %LOCALAPPDATA%, as animehub/config.py — an absolute XDG_DATA_HOME
/// still wins there).
fn data_base() -> PathBuf {
    let xdg = std::env::var("XDG_DATA_HOME").ok().map(PathBuf::from).filter(|p| p.is_absolute());
    #[cfg(windows)]
    let xdg = xdg.or_else(|| std::env::var("LOCALAPPDATA").ok().map(PathBuf::from));
    xdg.or_else(|| std::env::var("HOME").ok().map(|h| PathBuf::from(h).join(".local/share")))
        .unwrap_or_else(private_tmp)
}

/// No XDG_DATA_HOME and no HOME: a folder in /tmp that only this user owns
/// (anime-hub-<uid>, mode 0700), never a shared /tmp path another user
/// could create first and plant a lock or a profile in.
#[cfg(unix)]
fn private_tmp() -> PathBuf {
    use std::os::unix::fs::{DirBuilderExt, MetadataExt};
    let uid = unsafe { libc::getuid() };
    let dir = std::env::temp_dir().join(format!("anime-hub-{uid}"));
    let _ = fs::DirBuilder::new().mode(0o700).create(&dir);
    match fs::symlink_metadata(&dir) {
        Ok(m) if m.is_dir() && m.uid() == uid && m.mode() & 0o077 == 0 => dir,
        _ => fail(&format!(
            "neither XDG_DATA_HOME nor HOME is set, and {} is not a private folder of yours",
            dir.display()
        )),
    }
}

#[cfg(windows)]
fn private_tmp() -> PathBuf {
    std::env::temp_dir()
}

/// Last-resort hub.py location: `anime-hub/hub.py` under the user's data
/// dir (XDG_DATA_HOME, else ~/.local/share). Nothing user-specific is baked
/// into the binary.
fn default_hub_py() -> PathBuf {
    data_base().join("anime-hub").join("hub.py")
}

/// Mirror of animehub/config.py's APP_BROWSERS preference order;
/// desktop/install.sh warns with the same list when none is installed.
/// Helium names its app window like Chromium (WAYLAND_CLASS; checked on
/// Hyprland 2026-11-18, Helium 0.21).
#[cfg(unix)]
const CHROMIUM_FAMILY: [&str; 12] = [
    "chromium",
    "chromium-browser",
    "google-chrome-stable",
    "google-chrome",
    "brave",
    "brave-browser",
    "helium-browser",
    "microsoft-edge",
    "ungoogled-chromium",
    "thorium-browser",
    "vivaldi-stable",
    "vivaldi",
];

/// Windows: the same family by .exe name on PATH, then where each installs
/// (they are rarely on PATH there) — animehub/system.py's _WINDOWS_BROWSERS,
/// same order. Edge comes with Windows.
#[cfg(windows)]
const CHROMIUM_FAMILY: [&str; 6] = [
    "chromium.exe",
    "chrome.exe",
    "brave.exe",
    "msedge.exe",
    "thorium.exe",
    "vivaldi.exe",
];
#[cfg(windows)]
const WINDOWS_BROWSERS: [(&str, &str); 16] = [
    ("LOCALAPPDATA", r"Chromium\Application\chrome.exe"),
    ("PROGRAMFILES", r"Chromium\Application\chrome.exe"),
    ("PROGRAMFILES", r"Google\Chrome\Application\chrome.exe"),
    ("PROGRAMFILES(X86)", r"Google\Chrome\Application\chrome.exe"),
    ("LOCALAPPDATA", r"Google\Chrome\Application\chrome.exe"),
    ("PROGRAMFILES", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("LOCALAPPDATA", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("PROGRAMFILES", r"imput\Helium\Application\chrome.exe"),
    ("LOCALAPPDATA", r"imput\Helium\Application\chrome.exe"),
    ("PROGRAMFILES(X86)", r"Microsoft\Edge\Application\msedge.exe"),
    ("PROGRAMFILES", r"Microsoft\Edge\Application\msedge.exe"),
    ("LOCALAPPDATA", r"Thorium\Application\thorium.exe"),
    ("PROGRAMFILES", r"Thorium\Application\thorium.exe"),
    ("PROGRAMFILES", r"Thorium\thorium.exe"),
    ("LOCALAPPDATA", r"Vivaldi\Application\vivaldi.exe"),
    ("PROGRAMFILES", r"Vivaldi\Application\vivaldi.exe"),
];

fn exe_dir() -> Option<PathBuf> {
    std::env::current_exe().ok().and_then(|e| e.parent().map(|d| d.to_path_buf()))
}

/// Where hub.py lives, in order: ANIME_HUB_PY env (overrides/packaging) →
/// the hub.path file desktop/install.sh writes next to the config → walk
/// up from this executable (running straight from a repo checkout) → the
/// default. None = not found anywhere (caller fails loud instead of
/// opening a window at a dead port — found live on the laptop 2026-10-17:
/// the hardcoded default pointed at a path that only exists on the
/// desktop machine, so the hub never spawned and the window got
/// ERR_CONNECTION_REFUSED). Windows' zip keeps the hub in app\ beside the exe.
fn find_hub_py() -> Option<PathBuf> {
    if let Ok(p) = std::env::var("ANIME_HUB_PY") {
        let p = PathBuf::from(p);
        if p.exists() {
            return Some(p);
        }
    }
    if let Some(cfg) = config_path() {
        let pf = cfg.with_file_name("hub.path");
        if let Ok(s) = fs::read_to_string(pf) {
            let p = PathBuf::from(s.trim());
            if p.exists() {
                return Some(p);
            }
        }
    }
    #[cfg(windows)]
    if let Some(p) = exe_dir().map(|d| d.join("app").join("hub.py")).filter(|p| p.exists()) {
        return Some(p);
    }
    let mut dir = exe_dir();
    while let Some(d) = dir {
        let cand = d.join("hub.py");
        if cand.exists() {
            return Some(cand);
        }
        dir = d.parent().map(|p| p.to_path_buf());
    }
    let def = default_hub_py();
    if def.exists() {
        return Some(def);
    }
    None
}

fn config_path() -> Option<PathBuf> {
    if let Ok(p) = std::env::var("ANIME_HUB_CONFIG") {
        return Some(PathBuf::from(p));
    }
    let base = std::env::var("XDG_CONFIG_HOME").ok().map(PathBuf::from).filter(|p| p.is_absolute());
    #[cfg(windows)]
    let base = base.or_else(|| std::env::var("APPDATA").ok().map(PathBuf::from));
    let base = base.or_else(|| std::env::var("HOME").ok().map(|h| PathBuf::from(h).join(".config")))?;
    Some(base.join("anime-hub").join("config.json"))
}

fn config_json() -> Option<serde_json::Value> {
    config_path()
        .and_then(|p| std::fs::read_to_string(p).ok())
        // A Windows editor may start the file with a BOM (config.py reads utf-8-sig).
        .and_then(|s| serde_json::from_str::<serde_json::Value>(s.trim_start_matches('\u{feff}')).ok())
}

fn configured_port() -> u16 {
    config_json()
        .and_then(|v| v.get("port").and_then(|p| p.as_u64()))
        // As animehub/config.py: anything outside 1–65535 means the default.
        .and_then(|p| u16::try_from(p).ok())
        .filter(|p| *p != 0)
        .unwrap_or(8787)
}

/// Should the hub stay up without a window? (Decision 51.) "Start at login"
/// counts too: a server started for the phone must not die with the first window.
fn background_wanted() -> bool {
    config_json().is_some_and(|v| {
        ["keep_running", "start_at_login"].iter().any(|k| v.get(k).and_then(|b| b.as_bool()) == Some(true))
    })
}

/// Sanitize a `--route` hash fragment so only safe in-app routes pass through.
fn sanitize_route(raw: &str) -> Option<String> {
    let trimmed = raw.trim().trim_start_matches(['#', '/']);
    if trimmed.is_empty() || trimmed.len() > 80 {
        return None;
    }
    if trimmed.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'/')) {
        Some(trimmed.to_string())
    } else {
        None
    }
}

/// What an `animehub:` link asks for (Windows, TODO 357).
#[cfg(any(windows, test))]
#[derive(Debug, PartialEq)]
enum Link {
    /// Show the app, at this place in it.
    Open(Option<String>),
    /// Run the notification button behind this one-time token; the place is
    /// for when that fails.
    Act(String, Option<String>),
}

/// `animehub:open/<route>` and `animehub:act/<token>/<route>`. Any web page can
/// send one, so nothing of the text is used but a route `sanitize_route` lets
/// through and a token of 48 hex digits, which only the hub can make valid.
/// Everything else just shows the app.
#[cfg(any(windows, test))]
fn parse_link(raw: &str) -> Link {
    const SCHEME: &str = "animehub:";
    let rest = match raw.get(..SCHEME.len()) {
        Some(scheme) if scheme.eq_ignore_ascii_case(SCHEME) => &raw[SCHEME.len()..],
        _ => return Link::Open(None),
    };
    match rest.trim_matches('/').split_once('/') {
        Some(("open", route)) => Link::Open(sanitize_route(route)),
        Some(("act", rest)) => {
            let (token, route) = rest.split_once('/').unwrap_or((rest, ""));
            if token.len() == 48 && token.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
                Link::Act(token.to_string(), sanitize_route(route))
            } else {
                Link::Open(None)
            }
        }
        _ => Link::Open(None),
    }
}

/// The arguments that are ours, and the link when Windows started us for one.
/// The registered command ends in `--link "%1"`: what comes after `--link` is
/// from outside, so it never counts as an option, and more than one argument
/// there means a quote got through: then it is no link either.
fn split_args(args: &[String]) -> (&[String], Option<&str>) {
    match args.iter().position(|a| a == "--link") {
        Some(at) => (&args[..at], Some(if args.len() == at + 2 { &args[at + 1] } else { "" })),
        None => (args, None),
    }
}

/// The command Windows runs for an `animehub:` link. A config file of its own
/// goes along: the port is in it, and a click knows nothing of our environment.
#[cfg(any(windows, test))]
fn link_command(exe: &str, config: Option<&str>) -> String {
    match config {
        Some(config) => format!("\"{exe}\" --config \"{config}\" --link \"%1\""),
        None => format!("\"{exe}\" --link \"%1\""),
    }
}

/// Makes `animehub:` links open this program, and tells the hub (it only uses
/// them in notifications while the registered command is still this one).
#[cfg(windows)]
fn register_links(port: u16) {
    let Some(exe) = std::env::current_exe().ok().map(|p| p.display().to_string()) else {
        return;
    };
    let own = std::env::var_os("ANIME_HUB_CONFIG").is_some()
        || std::env::var_os("XDG_CONFIG_HOME").is_some_and(|p| std::path::Path::new(&p).is_absolute());
    let config = config_path().filter(|_| own).and_then(|p| std::path::absolute(p).ok()).map(|p| p.display().to_string());
    let command = link_command(&exe, config.as_deref());
    if windows::register_links(&exe, &command) {
        std::env::set_var("ANIME_HUB_LINKS", command);
    } else {
        std::env::remove_var("ANIME_HUB_LINKS");
        trace(port, "could not register animehub: links");
    }
}

/// Reads `--background`, `--route HASH` and `--config PATH`.
fn read_args() -> (bool, Option<String>) {
    let args: Vec<String> = std::env::args().collect();
    let (args, _) = split_args(&args);
    if let Some(cfg) = args.iter().position(|a| a == "--config").and_then(|i| args.get(i + 1)) {
        std::env::set_var("ANIME_HUB_CONFIG", expand_home(cfg));
    }
    let route = args
        .iter()
        .position(|a| a == "--route")
        .and_then(|i| args.get(i + 1))
        .and_then(|r| sanitize_route(r));
    (args.iter().any(|a| a == "--background"), route)
}

/// A leading `~` or `~/` is the home folder, as animehub/config.py's
/// expanduser: the port must come from the same file the hub reads.
fn expand_home(path: &str) -> PathBuf {
    #[cfg(unix)]
    let (home, seps): (_, &[char]) = (std::env::var_os("HOME"), &['/']);
    #[cfg(windows)]
    let (home, seps): (_, &[char]) = (std::env::var_os("USERPROFILE"), &['/', '\\']);
    if let (Some(rest), Some(home)) = (path.strip_prefix('~'), home.filter(|h| !h.is_empty())) {
        if rest.is_empty() {
            return PathBuf::from(home);
        }
        if rest.starts_with(seps) {
            return PathBuf::from(home).join(rest.trim_start_matches(seps));
        }
    }
    PathBuf::from(path)
}

/// What a login entry should run: the AppImage when this is one (the path
/// inside it changes every start), else this program.
fn launcher() -> Option<PathBuf> {
    std::env::var_os("APPIMAGE").map(PathBuf::from).or_else(|| std::env::current_exe().ok())
}

/// With no window of this process left: hold the hub while it's wanted, and
/// stop it when neither switch is on and no other launch shows a window.
fn in_background(hub: &mut Option<Child>, mut window_open: impl FnMut() -> bool) {
    let mut icon = None;
    loop {
        let (wanted, open) = (background_wanted(), window_open());
        if QUIT.load(Ordering::Relaxed) || (!wanted && !open) {
            kill_hub(hub); // close = quit
            return;
        }
        if !hub.as_mut().is_some_and(|child| matches!(child.try_wait(), Ok(None))) {
            return;
        }
        if wanted && icon.is_none() {
            #[cfg(unix)]
            let shown = tray::show();
            #[cfg(windows)]
            let shown = windows::show_tray();
            icon = shown;
        } else if !wanted {
            icon = None; // switched off while a window still holds the hub
        }
        thread::sleep(Duration::from_millis(500));
    }
}

/// A later launch's window has nothing left to show once the hub is gone
/// for good (the tray's Quit): wait for it to close, or close it. Only
/// after the hub answered once, so a slow or failed start keeps the window
/// and its message — and only once the launch that owns the hub has ended
/// (`owner_alive`): a port that goes quiet under a live owner is the hub
/// restarting (POST /api/update-restart), and the open page reloads itself.
fn wait_for_window(win: &mut Child, port: u16, owner_alive: impl Fn() -> bool) {
    let (mut seen, mut gone) = (false, 0);
    while matches!(win.try_wait(), Ok(None)) {
        if TcpStream::connect(("127.0.0.1", port)).is_ok() {
            (seen, gone) = (true, 0);
        } else if seen && !owner_alive() {
            gone += 1;
            if gone >= 2 {
                close_window(win);
                break;
            }
        } else {
            gone = 0;
        }
        thread::sleep(Duration::from_secs(1));
    }
    let _ = win.wait();
}

/// Is the launch that owns this port's hub still running? It holds the
/// wrapper lock (flock) as long as it lives; a probe that gets the lock
/// drops it again at once.
#[cfg(unix)]
fn owner_alive(dir: &std::path::Path, port: u16) -> bool {
    let Ok(file) = File::open(dir.join(per_port("wrapper", "lock", port))) else {
        return false;
    };
    unsafe { flock(file.as_raw_fd(), libc::LOCK_SH | libc::LOCK_NB) != 0 }
}

/// Asks the browser to end, so it doesn't report a crash next time.
#[cfg(unix)]
fn close_window(win: &mut Child) {
    unsafe { libc::kill(win.id() as i32, libc::SIGTERM) };
}

/// Windows: asks the browser's windows to close (WM_CLOSE, as the close
/// button), and ends it only if it is still there after 5 s.
#[cfg(windows)]
fn close_window(win: &mut Child) {
    if windows::close_windows_of(win.id()) {
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            if !matches!(win.try_wait(), Ok(None)) {
                return;
            }
            thread::sleep(Duration::from_millis(200));
        }
    }
    let _ = win.kill();
}

/// The tray's Open: a launch like any other, so it opens the window the
/// usual way. It lives as long as its window, not as long as this process.
pub fn open_window() {
    let Some(mut child) = launcher().and_then(|path| Command::new(path).spawn().ok()) else {
        return;
    };
    #[cfg(windows)]
    windows::may_come_to_front(child.id()); // the click was ours, the window is its
    thread::spawn(move || child.wait());
}

/// The browser for the app window, as a full path: the first of
/// CHROMIUM_FAMILY on PATH that is not a snap, else the first snap (N1-1:
/// Ubuntu's chromium / chromium-browser is the snap, and a deb Chrome or
/// Brave beside it is the safer pick).
#[cfg(unix)]
fn chromium_exe() -> Option<String> {
    let path = std::env::var("PATH").unwrap_or_default();
    let found = CHROMIUM_FAMILY.iter().flat_map(|name| executables_on_path(name, &path));
    pick_browser(found, |p| snap_name(p).is_some()).map(|p| p.display().to_string())
}

/// Every executable file called `name` in PATH's folders, in PATH order. An
/// empty PATH entry is not a folder to look in, and only an executable file
/// counts (a folder or a plain file named "chromium" doesn't).
#[cfg(unix)]
fn executables_on_path(name: &str, path: &str) -> Vec<PathBuf> {
    path.split(':')
        .filter(|dir| !dir.is_empty())
        .map(|dir| PathBuf::from(dir).join(name))
        .filter(|p| fs::metadata(p).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0))
        .collect()
}

/// The first browser that is not a snap, else the first one.
#[cfg(unix)]
fn pick_browser(found: impl IntoIterator<Item = PathBuf>, is_snap: impl Fn(&Path) -> bool) -> Option<PathBuf> {
    let found: Vec<PathBuf> = found.into_iter().collect();
    found.iter().find(|p| !is_snap(p)).or(found.first()).cloned()
}

/// The snap a browser runs from, if it is one: `/snap/bin/<name>` (a
/// symlink to /usr/bin/snap, so canonicalizing alone loses it), a symlink
/// chain through it, a path under `/snap/<name>/`, or a small script that
/// starts `/snap/bin/<name>` — Ubuntu's chromium-browser deb is just that.
#[cfg(unix)]
fn snap_name(exe: &Path) -> Option<String> {
    let mut p = exe.to_path_buf();
    for _ in 0..16 {
        if let Some(name) = snap_of(&p) {
            return Some(name);
        }
        let Ok(target) = fs::read_link(&p) else { break };
        p = p.parent().unwrap_or(Path::new("/")).join(target);
    }
    if let Some(name) = fs::canonicalize(exe).ok().and_then(|c| snap_of(&c)) {
        return Some(name);
    }
    use std::io::Read;
    let mut head = Vec::new();
    let _ = fs::File::open(&p).and_then(|f| f.take(16 * 1024).read_to_end(&mut head));
    if !head.starts_with(b"#!") {
        return None;
    }
    let text = String::from_utf8_lossy(&head);
    let at = text.find("/snap/bin/")?;
    let name: String = text[at..].chars().take_while(|c| !c.is_whitespace() && !"\"';&|)".contains(*c)).collect();
    snap_of(Path::new(&name))
}

/// `/snap/bin/<app>` or `/snap/<name>/…` → the snap's name. An app alias
/// such as `/snap/bin/chromium.chromedriver` belongs to snap `chromium`.
#[cfg(unix)]
fn snap_of(path: &Path) -> Option<String> {
    let mut parts = path.strip_prefix("/snap").ok()?.components();
    let first = parts.next()?.as_os_str().to_str()?;
    let name = if first == "bin" { parts.next()?.as_os_str().to_str()? } else { first };
    let name = name.split('.').next()?;
    let valid = !name.is_empty() && name.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-');
    valid.then(|| name.to_string())
}

/// A snap browser's profile: snap confinement keeps it out of hidden
/// folders in $HOME such as ~/.local/share, but ~/snap/<name>/common is
/// always its own to write. None without an absolute HOME.
#[cfg(unix)]
fn snap_profile(snap: &str, home: Option<std::ffi::OsString>, port: u16) -> Option<PathBuf> {
    let home = PathBuf::from(home?);
    home.is_absolute().then(|| {
        home.join("snap").join(snap).join("common").join("anime-hub-wrapper").join(per_port("chrome-profile", "", port))
    })
}

/// The --user-data-dir for this browser: wrapper_profile, except for a
/// snap browser (snap_profile). hub.log and the window lock stay beside
/// wrapper_profile either way.
fn window_profile(exe: &str, port: u16) -> PathBuf {
    #[cfg(unix)]
    if let Some(p) = snap_name(Path::new(exe)).and_then(|s| snap_profile(&s, std::env::var_os("HOME"), port)) {
        return p;
    }
    let _ = exe;
    wrapper_profile(port)
}

/// A program on PATH (Windows: by its full name, e.g. "msedge.exe").
#[cfg(windows)]
fn on_path(name: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    std::env::split_paths(&path).map(|d| d.join(name)).find(|p| p.is_file())
}

#[cfg(windows)]
fn chromium_exe() -> Option<String> {
    CHROMIUM_FAMILY
        .iter()
        .find_map(|name| on_path(name))
        .or_else(|| {
            WINDOWS_BROWSERS.iter().find_map(|(var, rel)| {
                let p = PathBuf::from(std::env::var_os(var)?).join(rel);
                p.is_file().then_some(p)
            })
        })
        .map(|p| p.display().to_string())
}

/// The app window's browser profile, one per port: two Anime Hubs (another
/// config, another port) sharing one profile handed the second app's window
/// to the first app's browser, at a port nobody served (found on Windows,
/// TODO 74; Linux the same since). The default port keeps the old name, so
/// its browser data (zoom, the page's storage) stays where it was. The
/// Wayland class doesn't depend on this folder (see WAYLAND_CLASS).
fn wrapper_profile(port: u16) -> PathBuf {
    data_base().join("anime-hub-wrapper").join(per_port("chrome-profile", "", port))
}

/// A file or folder of one port's app: `name.ext` for the default port (the
/// old name), `name-<port>.ext` for any other, as hub.log / hub-<port>.log.
fn per_port(name: &str, ext: &str, port: u16) -> String {
    let dot = if ext.is_empty() { String::new() } else { format!(".{ext}") };
    if port == 8787 { format!("{name}{dot}") } else { format!("{name}-{port}{dot}") }
}

/// Spawn hub.py with --no-browser (the wrapper owns the window) and with
/// PR_SET_PDEATHSIG: the kernel kills the child the instant this process
/// dies — clean close, crash, SIGKILL, anything — so an orphaned hub
/// silently holding the port can never happen (found live: a wrapper exit
/// that skipped the graceful path left the hub serving).
#[cfg(unix)]
fn spawn_hub(hub_py: &PathBuf) -> Option<Child> {
    let result = unsafe {
        let mut cmd = Command::new("python3");
        cmd.arg(hub_py).arg("--no-browser");
        if let Some(path) = launcher() {
            cmd.env("ANIME_HUB_WRAPPER", path);
        }
        // The port was read from ANIME_HUB_CONFIG's file (configured_port):
        // the hub must read the same file, or the window waits on another port.
        if let Ok(cfg) = std::env::var("ANIME_HUB_CONFIG") {
            cmd.arg("--config").arg(cfg);
        }
        leashed(&mut cmd).spawn()
    };
    result.ok()
}

/// PR_SET_PDEATHSIG on a command: the child gets SIGKILL when this process
/// dies. A wrapper that died between fork and prctl is caught too: the
/// child then already has another parent, and ends at once.
#[cfg(unix)]
unsafe fn leashed(cmd: &mut Command) -> &mut Command {
    let parent = libc::getpid();
    cmd.pre_exec(move || {
        libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL, 0, 0, 0);
        if libc::getppid() != parent {
            libc::_exit(1);
        }
        Ok(())
    })
}

/// Windows: the Python to run the hub with — $ANIME_HUB_PYTHON, the one
/// bundled beside the exe (python\python.exe, Decision 40), else
/// python.exe on PATH for a repo checkout (never the Microsoft Store's
/// stub in WindowsApps, which only opens the Store).
#[cfg(windows)]
fn python_exe() -> Option<PathBuf> {
    std::env::var_os("ANIME_HUB_PYTHON")
        .map(PathBuf::from)
        .filter(|p| p.is_file())
        .or_else(|| exe_dir().map(|d| d.join("python").join("python.exe")).filter(|p| p.is_file()))
        .or_else(|| on_path("python.exe").filter(|p| !p.to_string_lossy().to_lowercase().contains("windowsapps")))
}

/// Windows: where the hub's output goes — anime-hub-wrapper\hub.log, one per
/// port like the profile (hub-<port>.log). Each start appends under a
/// header, so a failed first start isn't lost to the next one.
#[cfg(windows)]
fn hub_log(port: u16) -> PathBuf {
    wrapper_profile(port).with_file_name(per_port("hub", "log", port))
}

/// Windows: the hub runs without a console window; what it prints goes to
/// hub_log. UTF-8 mode, so text
/// files and the log never fall back to the ANSI code page. The Job Object
/// (windows::Leash) is the PR_SET_PDEATHSIG here.
#[cfg(windows)]
fn spawn_hub(python: &PathBuf, hub_py: &PathBuf, port: u16, leash: &windows::Leash) -> Option<Child> {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let path = hub_log(port);
    if fs::metadata(&path).is_ok_and(|m| m.len() > 256 * 1024) {
        let _ = fs::remove_file(&path);
    }
    let log = fs::OpenOptions::new().create(true).append(true).open(&path).ok();
    if let Some(mut f) = log.as_ref() {
        use std::io::Write;
        let _ = writeln!(f, "=== {} start (wrapper {})", windows::now(), std::process::id());
    }
    let mut cmd = Command::new(python);
    cmd.arg(hub_py).arg("--no-browser");
    if let Some(path) = launcher() {
        cmd.env("ANIME_HUB_WRAPPER", path);
    }
    if let Ok(cfg) = std::env::var("ANIME_HUB_CONFIG") {
        cmd.arg("--config").arg(cfg);
    }
    if let Some(log) = log {
        if let Ok(err) = log.try_clone() {
            cmd.stdout(log).stderr(err);
        }
    }
    let child = cmd
        .env("PYTHONUTF8", "1")
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .creation_flags(CREATE_NO_WINDOW)
        .spawn()
        .ok()?;
    leash.hold(&child);
    Some(child)
}

/// spawn_hub, or a fatal error: no window is opened at a port nobody serves.
#[cfg(unix)]
fn start_hub(hub_py: &PathBuf) -> Child {
    spawn_hub(hub_py).unwrap_or_else(|| {
        fail(&format!("could not start the hub (python3 {}). Is Python 3 installed?", hub_py.display()))
    })
}

/// Wait until an Anime Hub answers on the port (hub_answers: a port another
/// program holds accepts connections too). `own` is the hub this launch
/// started: if it ends first and no other Anime Hub answers (one started by
/// hand is used), that is a fatal error at once instead of a window at a
/// dead port. After `secs` the window opens anyway while our own hub still
/// runs (a slow start) or nothing listens — but never at another program.
#[cfg(unix)]
fn wait_for_port(port: u16, mut own: Option<&mut Child>, secs: u64) {
    let deadline = Instant::now() + Duration::from_secs(secs);
    loop {
        if hub_answers(port) {
            return;
        }
        let ended = own.as_mut().and_then(|c| c.try_wait().ok().flatten());
        if let Some(status) = ended {
            if hub_answers(port) {
                return;
            }
            fail(&format!(
                "the hub stopped while starting ({status}). Is port {port} taken by another program? \
                 Run the hub in a terminal to see why: python3 <path-to>/hub.py"
            ));
        }
        if Instant::now() >= deadline {
            let ours_starting = own.as_mut().is_some_and(|c| matches!(c.try_wait(), Ok(None)));
            if !ours_starting && TcpStream::connect(("127.0.0.1", port)).is_ok() {
                fail(&format!(
                    "port {port} is taken by another program, not Anime Hub. \
                     Close it, or set another \"port\" in Anime Hub's config.json."
                ));
            }
            return; // open anyway — the UI's own "Can't reach the hub" recovery takes over
        }
        thread::sleep(Duration::from_millis(150));
    }
}

/// Windows: a Chromium-family browser runs on this profile — it holds
/// <profile>\lockfile open without sharing, and deletes it when it ends.
#[cfg(windows)]
fn profile_in_use(profile: &std::path::Path) -> bool {
    let lock = profile.join("lockfile");
    lock.exists() && fs::OpenOptions::new().write(true).open(&lock).is_err()
}

/// Does an Anime Hub answer on this port? (Not just anything: a port taken
/// by another program accepts connections too.)
fn hub_answers(port: u16) -> bool {
    use std::io::{Read, Write};
    let addr = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut s) = TcpStream::connect_timeout(&addr, Duration::from_millis(300)) else {
        return false;
    };
    let _ = s.set_read_timeout(Some(Duration::from_secs(2)));
    let req = format!("GET /api/now HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n\r\n");
    let mut reply = Vec::new();
    s.write_all(req.as_bytes()).is_ok()
        && s.take(65536).read_to_end(&mut reply).is_ok()
        && String::from_utf8_lossy(&reply).contains("\"playing\"")
}

/// Posts JSON to the hub: whether it said yes, or None when no answer came.
#[cfg(any(windows, test))]
fn post_hub(port: u16, path: &str, body: &serde_json::Value) -> Option<bool> {
    use std::io::{Read, Write};
    let addr = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    let mut s = TcpStream::connect_timeout(&addr, Duration::from_secs(2)).ok()?;
    let _ = s.set_read_timeout(Some(Duration::from_secs(30))); // a play click may look things up first
    let body = body.to_string();
    let req = format!(
        "POST {path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    s.write_all(req.as_bytes()).ok()?;
    let mut head = [0u8; 12]; // "HTTP/1.0 200"
    s.read_exact(&mut head).ok()?;
    let _ = s.take(65536).read_to_end(&mut Vec::new()); // the hub gets to finish its answer
    Some(head.ends_with(b" 200"))
}

/// How long a later launch looks for the open window before it opens one:
/// long enough for a window that is on its way (the app is starting, or its
/// browser is), and not at all when the app runs without one.
#[cfg(any(windows, test))]
fn window_patience(app_starting: bool, browser_runs: bool) -> Duration {
    Duration::from_secs(if app_starting { 5 } else if browser_runs { 3 } else { 0 })
}

/// Shows the window that is already open, at `route`. False when there is none.
#[cfg(windows)]
fn show_open_window(port: u16, app_starting: bool, route: Option<&str>) -> bool {
    let profile = wrapper_profile(port);
    let start = Instant::now();
    let window = loop {
        if let Some(window) = windows::app_window(&profile) {
            break window;
        }
        if start.elapsed() >= window_patience(app_starting, profile_in_use(&profile)) {
            return false;
        }
        thread::sleep(Duration::from_millis(100));
    };
    if let Some(route) = route {
        // The page asks the hub what is new when it gets the focus, so this goes first.
        let told = post_hub(port, "/api/notify/open", &serde_json::json!({ "route": route }));
        trace(port, &format!("open window told to go to {route}: {}", told == Some(true)));
    }
    let front = windows::bring_to_front(window);
    trace(port, &format!("open window {}", if front { "brought to the front" } else { "found, but Windows kept it back" }));
    true
}

/// Windows: wait until an Anime Hub answers on the port. `own` is the hub
/// this launch started: if it ends first (and no other Anime Hub answers —
/// one started by hand is used, as on Linux), a message box shows the end
/// of its log. Nothing answering within `secs` gets a message box too: a
/// window is never opened at a port where no Anime Hub answers, since that
/// error page doesn't recover by itself (found on Windows, TODO 74).
#[cfg(windows)]
fn wait_for_hub(port: u16, mut own: Option<&mut Child>, secs: u64) {
    let start = Instant::now();
    loop {
        if hub_answers(port) {
            trace(port, &format!("hub answers after {:.1} s", start.elapsed().as_secs_f32()));
            return;
        }
        let ended = own.as_mut().is_some_and(|c| c.try_wait().ok().flatten().is_some());
        if ended && !hub_answers(port) {
            trace(port, &format!("hub ended after {:.1} s without answering", start.elapsed().as_secs_f32()));
            fail(&format!("Anime Hub's server stopped while starting.\n\n{}", log_tail(port)));
        }
        if start.elapsed() > Duration::from_secs(secs) {
            trace(port, &format!("no answer within {secs} s"));
            fail(&format!("Anime Hub's server did not answer within {secs} seconds.\n\n{}", log_tail(port)));
        }
        thread::sleep(Duration::from_millis(200));
    }
}

/// Windows: the last lines of the hub's log and where the whole log is.
#[cfg(windows)]
fn log_tail(port: u16) -> String {
    let log = fs::read_to_string(hub_log(port)).unwrap_or_default();
    let lines: Vec<&str> = log.lines().collect();
    let tail = lines[lines.len().saturating_sub(8)..].join("\n");
    format!("{tail}\n\nFull log: {}", hub_log(port).display())
}

/// Windows: one line in anime-hub-wrapper\wrapper.log — when and why this
/// launch did what it did (start-up problems happen on other people's PCs).
#[cfg(windows)]
fn trace(port: u16, msg: &str) {
    use std::io::Write;
    let path = wrapper_profile(port).with_file_name("wrapper.log");
    if fs::metadata(&path).is_ok_and(|m| m.len() > 256 * 1024) {
        let _ = fs::remove_file(&path);
    }
    if let Ok(mut f) = fs::OpenOptions::new().create(true).append(true).open(path) {
        let _ = writeln!(f, "{} [{}] port {port}: {msg}", windows::now(), std::process::id());
    }
}

/// Stop the hub child gracefully (PDEATHSIG is the crash backstop): on
/// Linux SIGTERM first, so it can finish what it writes, and SIGKILL only
/// if it is still there after 1.5 s.
fn kill_hub(hub: &mut Option<Child>) {
    if let Some(mut child) = hub.take() {
        #[cfg(unix)]
        if matches!(child.try_wait(), Ok(None)) {
            unsafe { libc::kill(child.id() as i32, libc::SIGTERM) };
            let deadline = Instant::now() + Duration::from_millis(1500);
            while Instant::now() < deadline && matches!(child.try_wait(), Ok(None)) {
                thread::sleep(Duration::from_millis(50));
            }
        }
        let _ = child.kill();
        let _ = child.wait();
    }
}

/// The window's class on native Wayland: chromium ignores --class there
/// and names an app window chrome-<host>__-<profile> (tested 2026-10-22,
/// Chromium 155). <profile> is the profile folder inside --user-data-dir
/// ("Default"), not that dir's own name (chrome-profile, seen live): every
/// port's window has this class. The host has no port in it either.
/// desktop/install.sh writes the same into StartupWMClass.
#[cfg(unix)]
pub const WAYLAND_CLASS: &str = "chrome-127.0.0.1__-Default";

/// Native Wayland when the session has it (TODO 61: XWayland scrolled
/// choppily on NVIDIA + a 240 Hz screen; Wayland is smooth), else X11.
#[cfg(unix)]
fn ozone_platform() -> &'static str {
    if std::env::var_os("WAYLAND_DISPLAY").is_some() { "wayland" } else { "x11" }
}

fn app_window_cmd(exe: &str, port: u16, route: Option<&str>) -> Command {
    let mut cmd = Command::new(exe);
    let url = match route.and_then(sanitize_route) {
        Some(r) => format!("http://127.0.0.1:{port}/?shell=1#{r}"),
        None => format!("http://127.0.0.1:{port}/?shell=1"),
    };
    cmd.arg(format!("--app={url}"))
        .arg(format!("--user-data-dir={}", window_profile(exe, port).display()))
        .arg("--new-window")
        .arg("--no-first-run")
        .arg("--no-default-browser-check");
    #[cfg(unix)]
    cmd.arg("--window-size=1440,900");
    #[cfg(windows)]
    {
        let profile = window_profile(exe, port);
        let saved = remembered_place(&profile);
        let ((x, y, w, h), _) = place_for(saved, windows::work_area(), windows::one_screen());
        cmd.arg(format!("--window-size={w},{h}"));
        if !profile_in_use(&profile) {
            cmd.arg(format!("--window-position={x},{y}")); // a second window: Chromium shifts it off the first
        }
    }
    cmd
}

/// x, y, width, height, in Chromium's units: the screen's pixels after scaling.
#[cfg(any(windows, test))]
type Place = (i32, i32, i32, i32);

/// Where the app's window was last and whether it was maximized. Chromium
/// writes that down for an --app window too, but opens it at a size of its own.
#[cfg(any(windows, test))]
fn remembered_place(profile: &std::path::Path) -> Option<(Place, bool)> {
    let text = fs::read_to_string(profile.join("Default").join("Preferences")).ok()?;
    saved_place(&serde_json::from_str(&text).ok()?)
}

/// The app's name in there is "127.0.0.1_/", and every dot opens a level.
#[cfg(any(windows, test))]
fn saved_place(prefs: &serde_json::Value) -> Option<(Place, bool)> {
    let place = prefs.pointer("/browser/app_window_placement/127/0/0/1_~1")?;
    let at = |key: &str| place.get(key).and_then(serde_json::Value::as_i64).and_then(|v| i32::try_from(v).ok());
    let (x, y) = (at("left")?, at("top")?);
    let (w, h) = (at("right")?.checked_sub(x)?, at("bottom")?.checked_sub(y)?);
    let maximized = place.get("maximized").and_then(serde_json::Value::as_bool).unwrap_or(false);
    (w >= 300 && h >= 200).then_some(((x, y, w, h), maximized))
}

/// The place to open at: the last one, unless it hangs off the screen (up to
/// v0.6 the window always opened at 1440 x 900, which a scaled screen can't
/// hold: the close button was out of reach). With more than one screen the
/// last one is taken as it is: it may be on another than the main one.
#[cfg(any(windows, test))]
fn place_for(saved: Option<(Place, bool)>, screen: Place, one_screen: bool) -> (Place, bool) {
    const FRAME: i32 = 10; // a window's invisible frame reaches a few pixels past the edge
    let fits = |(x, y, w, h): Place| {
        x >= screen.0 - FRAME
            && y >= screen.1 - FRAME
            && x + w <= screen.0 + screen.2 + FRAME
            && y + h <= screen.1 + screen.3 + FRAME
    };
    match saved {
        Some((place, maximized)) if !one_screen || fits(place) => (place, maximized),
        Some((_, maximized)) => (first_place(screen), maximized),
        None => (first_place(screen), false),
    }
}

/// x, y, width and height of the first window: 1440 x 900 in the middle of
/// the screen, smaller where that doesn't fit.
#[cfg(any(windows, test))]
fn first_place((left, top, width, height): Place) -> Place {
    let (w, h) = ((width * 94 / 100).min(1440), (height * 94 / 100).min(900));
    (left + (width - w) / 2, top + (height - h) / 2, w, h)
}

#[cfg(unix)]
fn app_window(exe: &str, port: u16, route: Option<&str>) -> Child {
    let mut cmd = app_window_cmd(exe, port, route);
    // X11: WM_CLASS "AnimeHub". Wayland ignores it (WAYLAND_CLASS).
    cmd.arg("--class=AnimeHub").arg(format!("--ozone-platform={}", ozone_platform()));
    // Same kernel leash as the hub: when the wrapper dies, the window must
    // die with it — a leftover app window otherwise hands off to the
    // profile singleton on the next launch and confuses everything (found live).
    let result = unsafe { leashed(&mut cmd).spawn() };
    result.unwrap_or_else(|e| fail(&format!("could not open its window ({exe}): {e}")))
}

/// Pure software / no-3D-GPU display adapters (e.g. a Windows VM without GPU
/// passthrough). Chromium/Edge falls back to WARP/SwiftShader 3D emulation on
/// these, which is ~3–4× slower than its native 2D software compositor.
#[cfg(any(windows, test))]
fn is_software_adapter(name: &str) -> bool {
    let low = name.to_ascii_lowercase();
    [
        "microsoft basic display",
        "microsoft basic render",
        "microsoft hyper-v video",
        "microsoft remote display",
        "standard vga",
        "red hat qxl",
        "qemu",
    ]
    .iter()
    .any(|pat| low.contains(pat))
}

#[cfg(any(windows, test))]
fn only_software_adapters<S: AsRef<str>>(adapters: &[S]) -> bool {
    !adapters.is_empty() && adapters.iter().all(|a| is_software_adapter(a.as_ref()))
}

/// Windows: the same window on the same leash as the hub.
#[cfg(windows)]
fn app_window(exe: &str, port: u16, route: Option<&str>, leash: &windows::Leash) -> Child {
    let mut cmd = app_window_cmd(exe, port, route);
    // Chromium takes --start-maximized only without a size and a place, and then
    // forgets the screen and the size to go back to. So it opens at its place
    // and is maximized from here (TODO 357).
    let profile = window_profile(exe, port);
    let maximize = !profile_in_use(&profile) && matches!(remembered_place(&profile), Some((_, true)));
    let adapters = windows::active_display_adapters();
    if only_software_adapters(&adapters) {
        trace(
            port,
            &format!("software display adapter ({}); using 2D software rendering", adapters.join(", ")),
        );
        cmd.arg("--disable-gpu").arg("--disable-gpu-compositing");
    }
    match cmd.spawn() {
        Ok(child) => {
            leash.hold(&child);
            if maximize {
                thread::spawn(move || windows::maximize_new_window(&profile, Duration::from_secs(20)));
            }
            child
        }
        Err(e) => fail(&format!("Anime Hub could not open its window ({exe}): {e}")),
    }
}

/// A fatal start-up error: printed on Linux, a message box on Windows
/// (there is no console to print to).
fn fail(msg: &str) -> ! {
    // Started from the app menu there is no terminal to read stderr, so the
    // click looked like nothing happened: say it on screen too.
    #[cfg(unix)]
    {
        eprintln!("anime-hub: {msg}");
        let _ = Command::new("notify-send").args(["Anime Hub", msg]).status();
    }
    #[cfg(windows)]
    windows::error_box(msg);
    std::process::exit(1);
}

/// A later launch holds this (shared) while its window is open, so the
/// launch that owns the hub can see that a window still needs it. One per
/// port, like the profile: another port's window is another app's.
#[cfg(unix)]
fn hold_window_lock(dir: &std::path::Path, port: u16) -> Option<File> {
    let file = File::create(dir.join(per_port("window", "lock", port))).ok()?;
    (unsafe { flock(file.as_raw_fd(), libc::LOCK_SH) } == 0).then_some(file)
}

#[cfg(unix)]
fn window_lock_held(dir: &std::path::Path, port: u16) -> bool {
    File::create(dir.join(per_port("window", "lock", port)))
        .is_ok_and(|f| unsafe { flock(f.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0)
}

#[cfg(unix)]
fn main() {
    let (background, route) = read_args();
    let port = configured_port();
    let exe = match chromium_exe() {
        Some(e) => e,
        None if background => String::new(), // no window to open
        None => fail(&format!(
            "no Chromium-family browser found (tried {}). \
             Install chromium, or start the hub directly: python3 <path-to>/hub.py",
            CHROMIUM_FAMILY.join(", ")
        )),
    };
    let hub_py = match find_hub_py() {
        Some(p) => p,
        None => fail(&format!(
            "hub.py not found (looked via $ANIME_HUB_PY, \
             hub.path next to the config, up from this executable, and {}). \
             Install the app or set ANIME_HUB_PY.",
            default_hub_py().display()
        )),
    };

    // Singleton lock (flock releases automatically on process death). A
    // second launch while the app is open must NOT wait on its own
    // chromium process: with a shared profile that process hands the window
    // to the running instance and exits immediately — treating that as
    // "window closed" would kill the hub under a live app window.
    let dir = wrapper_profile(port).parent().unwrap().to_path_buf();
    if let Err(e) = fs::create_dir_all(&dir) {
        fail(&format!("could not create its folder {}: {e}", dir.display()));
    }
    // One per port (TODO 74, as Windows' mutex): a launch on another port is
    // another app and starts its own hub; the same port's second launch only
    // asks for a window.
    let lock_path = dir.join(per_port("wrapper", "lock", port));
    let lock = File::create(&lock_path)
        .unwrap_or_else(|e| fail(&format!("could not create its lock file {}: {e}", lock_path.display())));
    let first = unsafe { flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0;

    if background {
        // Already running: nothing to do. No window, whatever happens.
        if first {
            let mut hub = Some(start_hub(&hub_py));
            in_background(&mut hub, || window_lock_held(&dir, port));
        }
    } else if first {
        let mut hub = Some(start_hub(&hub_py));
        wait_for_port(port, hub.as_mut(), 15);
        let mut win = app_window(&exe, port, route.as_deref());
        let _ = win.wait();
        in_background(&mut hub, || window_lock_held(&dir, port));
    } else {
        // The first launch may still be starting its hub (a login entry).
        wait_for_port(port, None, 15);
        let _held = hold_window_lock(&dir, port);
        // This chromium hands the window to the running instance's profile
        // singleton and exits. Wait for that: returning now would fire its
        // PR_SET_PDEATHSIG and kill it before the handoff.
        let mut win = app_window(&exe, port, route.as_deref());
        wait_for_window(&mut win, port, || owner_alive(&dir, port));
    }
}

#[cfg(windows)]
fn main() {
    let (background, mut route) = read_args();
    let mut token = None;
    let args: Vec<String> = std::env::args().collect();
    match split_args(&args).1.map(parse_link) {
        Some(Link::Open(place)) => route = place,
        Some(Link::Act(act, place)) => (token, route) = (Some(act), place),
        None => {}
    }
    let port = configured_port();
    let exe = chromium_exe().unwrap_or_else(|| {
        if background {
            return String::new(); // no window to open
        }
        fail("No Chromium-family browser found (Edge, Chrome, Brave or Chromium). \
              Microsoft Edge comes with Windows — reinstall it, or install Chrome.")
    });
    let leash = windows::Leash::new()
        .unwrap_or_else(|| fail("Anime Hub could not set up its process group (Job Object)."));

    // Singleton per port (the mutex lives until this process exits, like the
    // flock): a second launch only shows the running app's window — it needs
    // no hub or Python.
    let dir = wrapper_profile(port).parent().unwrap().to_path_buf();
    let _ = fs::create_dir_all(&dir);
    let first = windows::first_instance(port);
    trace(port, &format!("launch {} ({})", if first { "first" } else { "second" },
                         std::env::current_exe().map(|e| e.display().to_string()).unwrap_or_default()));
    if first {
        let hub_py = find_hub_py().unwrap_or_else(|| {
            fail(&format!(
                "hub.py was not found (looked in app\\ beside this program, $ANIME_HUB_PY, \
                 hub.path next to the config, and {}). Unpack the whole Anime Hub folder again.",
                default_hub_py().display()
            ))
        });
        let python = python_exe().unwrap_or_else(|| {
            fail("Python was not found (python\\python.exe beside this program). \
                  Unpack the whole Anime Hub folder again.")
        });
        register_links(port);
        // A button of an earlier run: its token went with that run's hub, so
        // the app just opens at the button's place.
        let mut hub = spawn_hub(&python, &hub_py, port, &leash);
        match hub.as_ref() {
            Some(child) => trace(port, &format!("hub started (pid {}, {})", child.id(), python.display())),
            None => fail(&format!("Anime Hub could not start its server ({}).", python.display())),
        }
        wait_for_hub(port, hub.as_mut(), 120);
        let profile = wrapper_profile(port);
        let mut identity = windows::Identity::new(&profile);
        if background {
            trace(port, "started without a window");
            in_background(&mut hub, || {
                identity.tick();
                profile_in_use(&profile)
            });
            trace(port, "stopping the hub");
            return;
        }
        let mut win = app_window(&exe, port, route.as_deref(), &leash);
        trace(port, &format!("window opened (pid {})", win.id()));
        let opened = Instant::now();
        let mut held = false; // a browser held the profile while ours ran
        while win.try_wait().ok().flatten().is_none() {
            held = held || profile_in_use(&profile);
            identity.tick();
            thread::sleep(Duration::from_millis(200));
        }
        trace(port, &format!("browser process ended after {:.1} s", opened.elapsed().as_secs_f32()));
        // The browser we started need not be the one showing the window: Edge
        // sometimes starts a fresh browser and quits within milliseconds (seen
        // on Elias's PC, never reproduced: the old wrapper took that for "window
        // closed" and stopped the hub under a window that then said "refused"),
        // and a launch right behind this one can get there first. So the hub
        // follows the profile: if no browser held it while ours ran, ours
        // handed off — give that up to 20 s to show up; then the hub lives as
        // long as any browser holds the profile.
        if !held {
            let handoff = Instant::now();
            while !profile_in_use(&profile) && handoff.elapsed() < Duration::from_secs(20) {
                thread::sleep(Duration::from_millis(200));
            }
            trace(port, &format!("profile in use: {} (waited {:.1} s)", profile_in_use(&profile),
                                 handoff.elapsed().as_secs_f32()));
        }
        while profile_in_use(&profile) {
            identity.tick();
            thread::sleep(Duration::from_millis(500));
        }
        trace(port, "window closed");
        in_background(&mut hub, || {
            identity.tick();
            profile_in_use(&profile)
        });
        trace(port, "stopping the hub");
    } else if !background {
        let starting = !hub_answers(port);
        if starting {
            wait_for_hub(port, None, 120); // the first launch may still be starting its hub
        }
        if let Some(token) = token {
            // The click was ours: what the hub starts for it (the player, or
            // this program at a show's page) may come to the front.
            windows::let_others_to_front();
            let done = post_hub(port, "/api/notify/action", &serde_json::json!({ "token": token }));
            trace(port, &format!("notification button: {done:?}"));
            if done != Some(false) {
                return;
            }
        }
        if show_open_window(port, starting, route.as_deref()) {
            return;
        }
        // None is open: the app runs in the background. This launch opens one.
        let mut win = app_window(&exe, port, route.as_deref(), &leash);
        trace(port, &format!("window asked for (pid {})", win.id()));
        wait_for_window(&mut win, port, || windows::owner_alive(port));
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    /// A fresh folder of this test's own under the system temp dir.
    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("anime-hub-test-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn the_first_window_fits_the_screen() {
        assert_eq!(first_place((0, 0, 1920, 1032)), (240, 66, 1440, 900));
        // 1080p at 150 %: 1280 x 680 is left.
        let (x, y, w, h) = first_place((0, 0, 1280, 680));
        assert!(w <= 1280 && h <= 680 && x > 0 && y > 0);
    }

    #[test]
    fn the_window_opens_where_it_was() {
        let prefs = |right: i32, maximized: bool| {
            serde_json::json!({"browser": {"app_window_placement": {"127": {"0": {"0": {"1_/": {
                "left": 100, "top": 10, "right": right, "bottom": 700, "maximized": maximized,
                "work_area_left": 0, "work_area_top": 0, "work_area_right": 1536, "work_area_bottom": 816}}}}}}})
        };
        let screen = (0, 0, 1536, 816);
        let last = saved_place(&prefs(1400, false));
        assert_eq!(last, Some(((100, 10, 1300, 690), false)));
        assert_eq!(place_for(last, screen, true), ((100, 10, 1300, 690), false));
        assert!(place_for(saved_place(&prefs(1400, true)), screen, true).1);
        // Off the only screen: the first size, still maximized if it was.
        let off = saved_place(&prefs(1572, true));
        assert_eq!(place_for(off, screen, true), (first_place(screen), true));
        assert_eq!(place_for(off, screen, false), ((100, 10, 1472, 690), true)); // a second screen
        assert_eq!(place_for(None, screen, true), (first_place(screen), false));
        assert_eq!(saved_place(&serde_json::json!({"browser": {}})), None);
        assert_eq!(remembered_place(Path::new("/nonexistent")), None);
    }

    fn write_exe(path: &Path, body: &str) {
        fs::write(path, body).unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
    }

    #[test]
    fn snap_paths_name_their_snap() {
        assert_eq!(snap_of(Path::new("/snap/bin/chromium")).as_deref(), Some("chromium"));
        assert_eq!(snap_of(Path::new("/snap/bin/chromium.chromedriver")).as_deref(), Some("chromium"));
        assert_eq!(snap_of(Path::new("/snap/brave/512/opt/brave.com/brave/brave")).as_deref(), Some("brave"));
        assert_eq!(snap_of(Path::new("/usr/bin/chromium")), None);
        assert_eq!(snap_of(Path::new("/snapshots/bin/chromium")), None);
        assert_eq!(snap_of(Path::new("/snap")), None);
    }

    #[test]
    fn a_symlink_or_a_launcher_script_into_snap_is_a_snap() {
        let dir = scratch("snapdetect");
        // /snap/bin/<app> links to /usr/bin/snap: the link itself says it.
        let link = dir.join("chromium");
        symlink("/snap/bin/chromium", &link).unwrap();
        assert_eq!(snap_name(&link).as_deref(), Some("chromium"));
        // Ubuntu's chromium-browser deb: a shell script that execs the snap.
        let script = dir.join("chromium-browser");
        write_exe(&script, "#!/bin/sh\nif ! [ -x /snap/bin/chromium ]; then exit 1; fi\nexec /snap/bin/chromium \"$@\"\n");
        assert_eq!(snap_name(&script).as_deref(), Some("chromium"));
        // A native browser (a script with no /snap/bin in it, or a binary) is not.
        let native = dir.join("google-chrome");
        write_exe(&native, "#!/bin/sh\nexec /opt/google/chrome/chrome \"$@\"\n");
        assert_eq!(snap_name(&native), None);
        let binary = dir.join("brave");
        write_exe(&binary, "\x7fELF /snap/bin/brave");
        assert_eq!(snap_name(&binary), None);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_native_browser_wins_over_an_earlier_snap() {
        let snap = |p: &Path| p.starts_with("/snap");
        let found = vec![PathBuf::from("/snap/bin/chromium"), PathBuf::from("/usr/bin/google-chrome-stable")];
        assert_eq!(pick_browser(found, snap), Some(PathBuf::from("/usr/bin/google-chrome-stable")));
        // Order still counts among native ones, and a snap is used when it is all there is.
        let found = vec![PathBuf::from("/usr/bin/chromium"), PathBuf::from("/usr/bin/brave")];
        assert_eq!(pick_browser(found, snap), Some(PathBuf::from("/usr/bin/chromium")));
        let found = vec![PathBuf::from("/snap/bin/chromium"), PathBuf::from("/snap/bin/brave")];
        assert_eq!(pick_browser(found, snap), Some(PathBuf::from("/snap/bin/chromium")));
        assert_eq!(pick_browser(Vec::new(), snap), None);
    }

    #[test]
    fn path_search_finds_every_executable_in_order() {
        let dir = scratch("pathsearch");
        let (a, b, c) = (dir.join("a"), dir.join("b"), dir.join("c"));
        for d in [&a, &b, &c] {
            fs::create_dir_all(d).unwrap();
        }
        write_exe(&a.join("chromium"), "#!/bin/sh\n");
        fs::write(b.join("chromium"), "not executable").unwrap();
        write_exe(&c.join("chromium"), "#!/bin/sh\n");
        let path = format!("{}::{}:{}", a.display(), b.display(), c.display());
        assert_eq!(executables_on_path("chromium", &path), vec![a.join("chromium"), c.join("chromium")]);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_snap_profile_lives_in_the_snaps_common_folder() {
        let home = Some(std::ffi::OsString::from("/home/u"));
        assert_eq!(
            snap_profile("chromium", home.clone(), 8787),
            Some(PathBuf::from("/home/u/snap/chromium/common/anime-hub-wrapper/chrome-profile"))
        );
        assert_eq!(
            snap_profile("brave", home, 8790),
            Some(PathBuf::from("/home/u/snap/brave/common/anime-hub-wrapper/chrome-profile-8790"))
        );
        assert_eq!(snap_profile("chromium", None, 8787), None);
        assert_eq!(snap_profile("chromium", Some("".into()), 8787), None);
        assert_eq!(snap_profile("chromium", Some("relative".into()), 8787), None);
    }

    #[test]
    fn a_native_browser_keeps_the_old_profile() {
        assert_eq!(window_profile("/usr/bin/true", 8787), wrapper_profile(8787));
    }

    #[test]
    fn sanitize_route_allows_only_safe_in_app_hashes() {
        assert_eq!(sanitize_route("franchise/12345").as_deref(), Some("franchise/12345"));
        assert_eq!(sanitize_route("#settings/notify").as_deref(), Some("settings/notify"));
        assert_eq!(sanitize_route("/week").as_deref(), Some("week"));
        assert_eq!(sanitize_route(""), None);
        assert_eq!(sanitize_route("http://evil.com"), None);
        assert_eq!(sanitize_route("franchise/1?foo=bar"), None);
        let cmd = app_window_cmd("/usr/bin/true", 8787, Some("franchise/42"));
        let args: Vec<_> = cmd.get_args().map(|a| a.to_string_lossy().into_owned()).collect();
        assert!(args.iter().any(|a| a == "--app=http://127.0.0.1:8787/?shell=1#franchise/42"));
    }

    #[test]
    fn a_link_only_carries_a_safe_route_or_a_token() {
        let token = "0123456789abcdef".repeat(3);
        let open = |route: &str| Link::Open(Some(route.into()));
        assert_eq!(parse_link("animehub:open/franchise/42"), open("franchise/42"));
        assert_eq!(parse_link("AnimeHub://open/settings/notify/"), open("settings/notify"));
        assert_eq!(parse_link(&format!("animehub:act/{token}/week")), Link::Act(token.clone(), Some("week".into())));
        assert_eq!(parse_link(&format!("animehub:act/{token}")), Link::Act(token.clone(), None));
        assert_eq!(parse_link(&format!("animehub:act/{token}/a\" --config x")), Link::Act(token.clone(), None));
        // Whatever else comes: the app, and nothing of the text.
        for hostile in [
            "", "animehub:", "animehub:open", "animehub:open/", "animéhub:open/week", "http://evil.example/open/week",
            "animehub:open/http://evil.example", "animehub:open/week?x=1", "animehub:open/week&calc", "animehub:open/%2e%2e",
            "animehub:open/week\" --config \\\\evil\\c.json", "animehub:open/--background --user-data-dir=x",
            "animehub:open/week\n--app=x", "animehub:open/..\\..\\x", "animehub:play/42", "animehub:act/", "animehub:act/123/week",
            &format!("animehub:act/{}/week", "z".repeat(48)), &format!("animehub:act/{}/week", "A".repeat(48)),
            &format!("animehub:open/{}", "a".repeat(81)),
        ] {
            assert_eq!(parse_link(hostile), Link::Open(None), "{hostile}");
        }
    }

    #[test]
    fn a_link_never_adds_options() {
        let split = |args: &[&str]| {
            let args: Vec<String> = args.iter().map(|a| a.to_string()).collect();
            let (own, link) = split_args(&args);
            (own.len(), link.map(str::to_string))
        };
        assert_eq!(split(&["x", "--background"]), (2, None));
        assert_eq!(split(&["x", "--config", "c", "--link", "animehub:open/week"]), (3, Some("animehub:open/week".into())));
        assert_eq!(split(&["x", "--link", "--background"]), (1, Some("--background".into())));
        // A quote that got through splits the text: no option, and no link.
        assert_eq!(split(&["x", "--link", "animehub:", "--config", "evil"]), (1, Some(String::new())));
        assert_eq!(split(&["x", "--link"]), (1, Some(String::new())));
        assert_eq!(link_command(r"C:\A B\AnimeHub.exe", None), r#""C:\A B\AnimeHub.exe" --link "%1""#);
        assert_eq!(
            link_command(r"C:\AnimeHub.exe", Some(r"C:\my data\config.json")),
            r#""C:\AnimeHub.exe" --config "C:\my data\config.json" --link "%1""#
        );
    }

    #[test]
    fn a_later_launch_waits_only_for_a_window_that_can_come() {
        assert_eq!(window_patience(false, false), Duration::ZERO); // the tray's Open: at once
        assert!(window_patience(false, true) >= Duration::from_secs(2));
        assert!(window_patience(true, false) >= window_patience(false, true));
    }

    #[test]
    fn the_hubs_answer_to_a_post_is_read() {
        use std::io::{Read, Write};
        let ask = |answer: &'static str| {
            let hub = std::net::TcpListener::bind(("127.0.0.1", 0)).unwrap();
            let port = hub.local_addr().unwrap().port();
            let served = thread::spawn(move || {
                let (mut s, _) = hub.accept().unwrap();
                let mut got = Vec::new();
                while !got.ends_with(b"}") {
                    let mut part = [0u8; 256];
                    let n = s.read(&mut part).unwrap();
                    got.extend_from_slice(&part[..n]);
                }
                s.write_all(answer.as_bytes()).unwrap();
                String::from_utf8(got).unwrap()
            });
            let said = post_hub(port, "/api/notify/open", &serde_json::json!({ "route": "week" }));
            (said, served.join().unwrap())
        };
        let (said, request) = ask("HTTP/1.0 200 OK\r\n\r\n{}");
        assert_eq!(said, Some(true));
        assert!(request.starts_with("POST /api/notify/open HTTP/1.0\r\n") && request.ends_with("\r\n\r\n{\"route\":\"week\"}"));
        assert!(request.contains("Content-Length: 16\r\n"));
        assert_eq!(ask("HTTP/1.0 400 Bad Request\r\n\r\n{}").0, Some(false));
        assert_eq!(ask("").0, None);
    }

    #[test]
    fn software_display_adapter_detection_only_matches_pure_software_gpus() {
        assert!(only_software_adapters(&["Microsoft Basic Display Adapter"]));
        assert!(only_software_adapters(&["Red Hat QXL controller"]));
        assert!(only_software_adapters(&["Microsoft Hyper-V Video", "Microsoft Remote Display Adapter"]));
        assert!(only_software_adapters(&["QEMU Standard PC"]));
        assert!(!only_software_adapters(&["NVIDIA GeForce RTX 4070 Ti SUPER"]));
        assert!(!only_software_adapters(&["AMD Radeon 610M Graphics"]));
        assert!(!only_software_adapters(&["Intel(R) UHD Graphics 620"]));
        assert!(!only_software_adapters(&["VMware SVGA 3D"]));
        assert!(!only_software_adapters(&["Microsoft Basic Display Adapter", "NVIDIA GeForce RTX 4070"]));
        assert!(!only_software_adapters::<&str>(&[]));
    }
}
