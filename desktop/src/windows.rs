/* The wrapper's Windows-only pieces (TODO 74): the leash, the singleton,
   the error box, the taskbar identity and the tray icon. */

use std::os::windows::io::AsRawHandle;
use std::process::Child;
use std::sync::atomic::{AtomicU32, Ordering};

use windows_sys::Win32::Foundation::{
    CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, HANDLE, HWND, LPARAM, LRESULT, POINT, RECT, WPARAM,
};
use windows_sys::Win32::Graphics::Gdi::{
    EnumDisplayDevicesW, DISPLAY_DEVICEW, DISPLAY_DEVICE_ACTIVE, DISPLAY_DEVICE_MIRRORING_DRIVER,
};
use windows_sys::Win32::Foundation::PROPERTYKEY;
use windows_sys::Win32::System::Com::{CoInitializeEx, COINIT_APARTMENTTHREADED};
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK,
};
use windows_sys::Win32::System::Registry::{
    RegCloseKey, RegCreateKeyExW, RegSetValueExW, HKEY, HKEY_CURRENT_USER, KEY_SET_VALUE, REG_OPTION_NON_VOLATILE, REG_SZ,
};
use windows_sys::Win32::System::SystemInformation::GetLocalTime;
use windows_sys::Win32::System::Threading::{CreateMutexW, OpenMutexW, SYNCHRONIZATION_SYNCHRONIZE};
use windows_sys::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress, LoadLibraryW};
use windows_sys::Win32::UI::HiDpi::GetDpiForSystem;
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{SendInput, INPUT};
use windows_sys::Win32::UI::Shell::PropertiesSystem::{
    SHGetPropertyStoreForWindow, SHGetPropertyStoreFromParsingName, GPS_READWRITE,
};
use windows_sys::Win32::UI::Shell::{
    SHGetFolderPathW, Shell_NotifyIconW, CSIDL_APPDATA, CSIDL_PROGRAMS, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NOTIFYICONDATAW,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    AllowSetForegroundWindow, GetForegroundWindow, GetWindowTextW, IsIconic, ShowWindow, ASFW_ANY, SW_MAXIMIZE, SW_RESTORE,
    AppendMenuW, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyMenu, DestroyWindow,
    DispatchMessageW, EnumWindows, FindWindowExW, GetCursorPos, GetMessageW, GetSystemMetrics, GetWindow,
    GetWindowThreadProcessId, IsWindow, IsWindowVisible, LoadIconW, LoadImageW, MessageBoxW, PostMessageW,
    PostQuitMessage, RegisterClassW, RegisterWindowMessageW, SetForegroundWindow, SystemParametersInfoW, TrackPopupMenu,
    TranslateMessage, GW_OWNER, HWND_MESSAGE, IDI_APPLICATION, IMAGE_ICON, MB_ICONERROR, MB_OK, MF_STRING, MSG, TPM_NONOTIFY,
    TPM_RETURNCMD, SM_CMONITORS, SM_CXSMICON, SM_CYSMICON, SPI_GETWORKAREA, WM_APP, WM_CLOSE, WM_DESTROY, WM_LBUTTONUP, WM_RBUTTONUP, WNDCLASSW,
};

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(Some(0)).collect()
}

/// PR_SET_PDEATHSIG's stand-in: a Job Object that kills what it holds when
/// its last handle closes — and the only handle is this process's, which
/// Windows closes however the wrapper ends (crash and Task Manager
/// included). It holds the hub and the app window. Their own children
/// break away silently: mpv / ani-cli sessions outlive the hub as they do
/// on Linux, and a browser the hub opens for a link is the user's, not
/// the app's.
pub struct Leash(HANDLE);

impl Leash {
    pub fn new() -> Option<Leash> {
        unsafe {
            let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if job.is_null() {
                return None;
            }
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags =
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK;
            let ok = SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const std::ffi::c_void,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if ok == 0 {
                CloseHandle(job);
                return None;
            }
            Some(Leash(job))
        }
    }

    /// Put a just-spawned child on the leash. Best effort: a child that
    /// can't be added still runs (kill_hub still ends it on a clean close).
    pub fn hold(&self, child: &Child) {
        unsafe {
            AssignProcessToJobObject(self.0, child.as_raw_handle() as HANDLE);
        }
    }
}

fn mutex_name(port: u16) -> Vec<u16> {
    wide(&format!("Local\\AnimeHubDesktop-{port}"))
}

/// True for the first wrapper of this Windows session on this port (another
/// port is another app — see wrapper_profile). The first one never closes
/// its mutex handle, so the mutex lives exactly as long as that process
/// (like flock). A later launch closes its own handle at once, so the
/// mutex says only whether the first one still runs (owner_alive).
pub fn first_instance(port: u16) -> bool {
    unsafe {
        let name = mutex_name(port);
        let handle = CreateMutexW(std::ptr::null(), 0, name.as_ptr());
        if handle.is_null() {
            return false;
        }
        let first = GetLastError() != ERROR_ALREADY_EXISTS;
        if !first {
            CloseHandle(handle);
        }
        first
    }
}

/// Does the first wrapper on this port (the one that owns the hub) still
/// run? Its mutex exists exactly as long as it does.
pub fn owner_alive(port: u16) -> bool {
    unsafe {
        let name = mutex_name(port);
        let handle = OpenMutexW(SYNCHRONIZATION_SYNCHRONIZE, 0, name.as_ptr());
        if handle.is_null() {
            return false;
        }
        CloseHandle(handle);
        true
    }
}

/// Asks every top-level window of process `pid` to close (WM_CLOSE, as the
/// close button does). False when it has none.
pub fn close_windows_of(pid: u32) -> bool {
    struct Search {
        pid: u32,
        found: bool,
    }
    unsafe extern "system" fn each(window: HWND, lparam: LPARAM) -> windows_sys::core::BOOL {
        let search = &mut *(lparam as *mut Search);
        let mut owner = 0u32;
        GetWindowThreadProcessId(window, &mut owner);
        if owner == search.pid {
            PostMessageW(window, WM_CLOSE, 0, 0);
            search.found = true;
        }
        1
    }
    let mut search = Search { pid, found: false };
    unsafe { EnumWindows(Some(each), &mut search as *mut Search as LPARAM) };
    search.found
}

/* The taskbar identity. The window belongs to the browser, so Windows took it
   for the browser's: a second icon beside a pinned Anime Hub, and "Pin to
   taskbar" on the open window pinned the browser. The window and the
   shortcuts carry one id now, and the window says how to start it again. */

/// The same id the toasts use (animehub/notify.py, WINDOWS_APP_ID).
const APP_ID: &str = "AnimeHub";

const fn app_key(pid: u32) -> PROPERTYKEY {
    PROPERTYKEY {
        fmtid: windows_sys::core::GUID::from_u128(0x9f4c2855_9f79_4b39_a8d0_e1d42de1d5f3),
        pid,
    }
}
const RELAUNCH_COMMAND: PROPERTYKEY = app_key(2);
const RELAUNCH_ICON: PROPERTYKEY = app_key(3);
const RELAUNCH_NAME: PROPERTYKEY = app_key(4);
const ID: PROPERTYKEY = app_key(5);

/// PROPVARIANT, as far as a text needs it.
#[repr(C)]
struct TextValue {
    kind: u16,
    reserved: [u16; 3],
    text: *const u16,
    rest: usize,
}
const VT_LPWSTR: u16 = 31;

/// IPropertyStore's function table (propsys.h): windows-sys has no COM interfaces.
#[repr(C)]
struct StoreVtbl {
    query_interface: usize,
    add_ref: usize,
    release: unsafe extern "system" fn(*mut Store) -> u32,
    get_count: usize,
    get_at: usize,
    get_value: usize,
    set_value: unsafe extern "system" fn(*mut Store, *const PROPERTYKEY, *const TextValue) -> i32,
    commit: unsafe extern "system" fn(*mut Store) -> i32,
}
#[repr(C)]
struct Store {
    vtbl: *const StoreVtbl,
}
const IID_PROPERTY_STORE: windows_sys::core::GUID =
    windows_sys::core::GUID::from_u128(0x886d8eeb_8cf2_4446_8d02_cdba1dbdcf99);

/// Writes `texts` through the store `open` gives, and lets go of it.
unsafe fn write_texts(
    open: impl FnOnce(*mut *mut std::ffi::c_void) -> i32,
    texts: &[(PROPERTYKEY, &str)],
) -> bool {
    let mut raw = std::ptr::null_mut();
    if open(&mut raw) < 0 || raw.is_null() {
        return false;
    }
    let store = raw as *mut Store;
    let table = &*(*store).vtbl;
    let mut ok = true;
    for (key, text) in texts {
        let text = wide(text);
        let value = TextValue { kind: VT_LPWSTR, reserved: [0; 3], text: text.as_ptr(), rest: 0 };
        ok &= (table.set_value)(store, key, &value) >= 0;
    }
    ok &= (table.commit)(store) >= 0;
    (table.release)(store);
    ok
}

/// Gives the app's windows and shortcuts their identity; `tick` is called
/// from the wrapper's waiting loops.
pub struct Identity {
    profile: Vec<u16>,
    exe: String,
    done: Vec<isize>,
    links_until: std::time::Instant,
}

impl Identity {
    pub fn new(profile: &std::path::Path) -> Identity {
        unsafe { CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32) };
        Identity {
            profile: wide(&profile.display().to_string()),
            exe: std::env::current_exe().map(|p| p.display().to_string()).unwrap_or_default(),
            done: Vec::new(),
            // The hub adds the Start menu shortcut in its first seconds.
            links_until: std::time::Instant::now() + std::time::Duration::from_secs(20),
        }
    }

    pub fn tick(&mut self) {
        if self.exe.is_empty() {
            return;
        }
        self.done.retain(|w| unsafe { IsWindow(*w as HWND) } != 0);
        for window in browser_windows(&self.profile) {
            if !self.done.contains(&window) {
                self.done.push(window);
                self.mark(window as HWND);
            }
        }
        if std::time::Instant::now() >= self.links_until {
            self.links_until += std::time::Duration::from_secs(u32::MAX as u64); // once per run
            mark_links();
        }
    }

    fn mark(&self, window: HWND) -> bool {
        let command = format!("\"{}\"", self.exe);
        let icon = format!("{},0", self.exe);
        unsafe {
            write_texts(
                |store| SHGetPropertyStoreForWindow(window, &IID_PROPERTY_STORE, store),
                &[(RELAUNCH_COMMAND, &command), (RELAUNCH_NAME, "Anime Hub"), (RELAUNCH_ICON, &icon), (ID, APP_ID)],
            )
        }
    }
}

/// The open windows of the browser on our profile (as a wide string), the
/// front one first. Chromium keeps a hidden window named after the profile
/// folder, for its own later launches to find: the process behind it is the one.
fn browser_windows(profile: &[u16]) -> Vec<isize> {
    struct Search {
        pid: u32,
        found: Vec<isize>,
    }
    unsafe extern "system" fn each(window: HWND, lparam: LPARAM) -> windows_sys::core::BOOL {
        let search = &mut *(lparam as *mut Search);
        let mut owner = 0u32;
        GetWindowThreadProcessId(window, &mut owner);
        if owner == search.pid && IsWindowVisible(window) != 0 && GetWindow(window, GW_OWNER).is_null() {
            search.found.push(window as isize);
        }
        1
    }
    let mut search = Search { pid: 0, found: Vec::new() };
    unsafe {
        let class = wide("Chrome_MessageWindow");
        let hidden = FindWindowExW(HWND_MESSAGE, std::ptr::null_mut(), class.as_ptr(), profile.as_ptr());
        if hidden.is_null() {
            return search.found;
        }
        GetWindowThreadProcessId(hidden, &mut search.pid);
        EnumWindows(Some(each), &mut search as *mut Search as LPARAM);
    }
    search.found
}

/* A second launch shows the open window (TODO 357). It used to open another
   one exactly on top of the first. */

/// The app's open window. The same browser can also show a page of the web
/// (a login), and a page that failed to load; the app's title ends in its name.
pub fn app_window(profile: &std::path::Path) -> Option<isize> {
    browser_windows(&wide(&profile.display().to_string())).into_iter().find(|window| {
        let mut title = [0u16; 512];
        let len = unsafe { GetWindowTextW(*window as HWND, title.as_mut_ptr(), title.len() as i32) };
        String::from_utf16_lossy(&title[..len.max(0) as usize]).ends_with("Anime Hub")
    })
}

/// Maximizes the first window the browser shows on our profile. Its size
/// before stays the one it goes back to.
pub fn maximize_new_window(profile: &std::path::Path, patience: std::time::Duration) {
    let (profile, start) = (wide(&profile.display().to_string()), std::time::Instant::now());
    while start.elapsed() < patience {
        if let Some(window) = browser_windows(&profile).first() {
            unsafe { ShowWindow(*window as HWND, SW_MAXIMIZE) };
            return;
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
}

/// Puts a window in front, out of the taskbar when it is minimised (to the
/// size it had, maximized too). True when it is in front.
pub fn bring_to_front(window: isize) -> bool {
    let window = window as HWND;
    unsafe {
        if IsIconic(window) != 0 {
            ShowWindow(window, SW_RESTORE);
        }
        // Started by the user's click, this process may do it. Where Windows
        // doesn't see that, an input event that does nothing counts as one
        // (as system.bring_to_front in the hub).
        for nudge in [false, true] {
            if nudge {
                let nothing: INPUT = std::mem::zeroed();
                SendInput(1, &nothing, std::mem::size_of::<INPUT>() as i32);
            }
            SetForegroundWindow(window);
            for _ in 0..10 {
                if GetForegroundWindow() == window {
                    return true;
                }
                std::thread::sleep(std::time::Duration::from_millis(20));
            }
        }
        false
    }
}

/// The process we just started may bring a window to the front in our place.
pub fn may_come_to_front(pid: u32) {
    unsafe { AllowSetForegroundWindow(pid) };
}

/// So may every process, until the user clicks or types again.
pub fn let_others_to_front() {
    may_come_to_front(ASFW_ANY);
}

/// Registers `animehub:` for this user: `command` runs for a link.
pub fn register_links(exe: &str, command: &str) -> bool {
    let root = "Software\\Classes\\animehub";
    set_text(root, "", "URL:Anime Hub")
        && set_text(root, "URL Protocol", "")
        && set_text(&format!("{root}\\DefaultIcon"), "", &format!("{exe},0"))
        && set_text(&format!("{root}\\shell\\open\\command"), "", command)
}

/// One text in the user's registry; "" is a key's own value.
fn set_text(key: &str, name: &str, text: &str) -> bool {
    let (key, name, text) = (wide(key), wide(name), wide(text));
    unsafe {
        let mut open: HKEY = std::ptr::null_mut();
        if RegCreateKeyExW(
            HKEY_CURRENT_USER, key.as_ptr(), 0, std::ptr::null(), REG_OPTION_NON_VOLATILE, KEY_SET_VALUE,
            std::ptr::null(), &mut open, std::ptr::null_mut(),
        ) != 0
        {
            return false;
        }
        let set = RegSetValueExW(open, name.as_ptr(), 0, REG_SZ, text.as_ptr() as *const u8, (text.len() * 2) as u32);
        RegCloseKey(open);
        set == 0
    }
}

/// The shortcut in the Start menu and the one a pin makes from it.
fn mark_links() {
    for (folder, rest) in [
        (CSIDL_PROGRAMS, "Anime Hub.lnk"),
        (CSIDL_APPDATA, "Microsoft\\Internet Explorer\\Quick Launch\\User Pinned\\TaskBar\\Anime Hub.lnk"),
    ] {
        let mut path = [0u16; 260];
        unsafe {
            if SHGetFolderPathW(std::ptr::null_mut(), folder as i32, std::ptr::null_mut(), 0, path.as_mut_ptr()) < 0 {
                continue;
            }
        }
        let len = path.iter().position(|c| *c == 0).unwrap_or(0);
        let link = std::path::Path::new(&String::from_utf16_lossy(&path[..len])).join(rest);
        if !link.is_file() {
            continue;
        }
        let name = wide(&link.display().to_string());
        unsafe {
            write_texts(
                |store| {
                    SHGetPropertyStoreFromParsingName(
                        name.as_ptr(), std::ptr::null_mut(), GPS_READWRITE, &IID_PROPERTY_STORE, store,
                    )
                },
                &[(ID, APP_ID)],
            );
        }
    }
}

/// Local wall-clock time for the logs: "2026-10-25 22:05:26.123".
pub fn now() -> String {
    let mut t: windows_sys::Win32::Foundation::SYSTEMTIME = unsafe { std::mem::zeroed() };
    unsafe { GetLocalTime(&mut t) };
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}.{:03}",
        t.wYear, t.wMonth, t.wDay, t.wHour, t.wMinute, t.wSecond, t.wMilliseconds
    )
}

pub fn error_box(msg: &str) {
    let (text, title) = (wide(msg), wide("Anime Hub"));
    unsafe {
        MessageBoxW(std::ptr::null_mut(), text.as_ptr(), title.as_ptr(), MB_OK | MB_ICONERROR);
    }
}

/// The main screen without the taskbar: left, top, width, height, in the
/// scaled units Chromium counts in (a 1920 px wide screen at 125 % has 1536).
pub fn work_area() -> (i32, i32, i32, i32) {
    let mut r: RECT = unsafe { std::mem::zeroed() };
    let (ok, dpi) = unsafe { (SystemParametersInfoW(SPI_GETWORKAREA, 0, &mut r as *mut RECT as _, 0), GetDpiForSystem()) };
    if ok == 0 || dpi == 0 {
        return (0, 0, 1280, 680); // fits nearly everywhere
    }
    let scaled = |px: i32| px * 96 / dpi as i32;
    (scaled(r.left), scaled(r.top), scaled(r.right - r.left), scaled(r.bottom - r.top))
}

pub fn one_screen() -> bool {
    unsafe { GetSystemMetrics(SM_CMONITORS) <= 1 }
}

/// Active non-mirroring display adapter names reported by Windows GDI.
pub fn active_display_adapters() -> Vec<String> {
    let mut out = Vec::new();
    let mut idx = 0u32;
    loop {
        let mut dev: DISPLAY_DEVICEW = unsafe { std::mem::zeroed() };
        dev.cb = std::mem::size_of::<DISPLAY_DEVICEW>() as u32;
        let ok = unsafe { EnumDisplayDevicesW(std::ptr::null(), idx, &mut dev, 0) };
        if ok == 0 {
            break;
        }
        idx += 1;
        let active = (dev.StateFlags & DISPLAY_DEVICE_ACTIVE) != 0;
        let mirror = (dev.StateFlags & DISPLAY_DEVICE_MIRRORING_DRIVER) != 0;
        if active && !mirror {
            let len = dev.DeviceString.iter().position(|&c| c == 0).unwrap_or(dev.DeviceString.len());
            let name = String::from_utf16_lossy(&dev.DeviceString[..len]).trim().to_string();
            if !name.is_empty() {
                out.push(name);
            }
        }
    }
    out
}

/* The tray icon (Decision 51): a hidden window on its own thread, which gets
   the icon's clicks. */
const WM_TRAY: u32 = WM_APP + 1;
const OPEN: usize = 1;
const QUIT: usize = 2;
static TASKBAR_CREATED: AtomicU32 = AtomicU32::new(0);

fn icon_data(window: HWND) -> NOTIFYICONDATAW {
    let mut data: NOTIFYICONDATAW = unsafe { std::mem::zeroed() };
    data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
    data.hWnd = window;
    data.uID = 1;
    data
}

fn add_icon(window: HWND) {
    let mut data = icon_data(window);
    data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP;
    data.uCallbackMessage = WM_TRAY;
    unsafe {
        // Id 1: build.rs's icon group. An exe built without windres has none.
        // At the tray's own size, which LoadIconW would shrink from 32.
        let (w, h) = (GetSystemMetrics(SM_CXSMICON), GetSystemMetrics(SM_CYSMICON));
        data.hIcon = LoadImageW(GetModuleHandleW(std::ptr::null()), 1 as *const u16, IMAGE_ICON, w, h, 0) as _;
        if data.hIcon.is_null() {
            data.hIcon = LoadIconW(std::ptr::null_mut(), IDI_APPLICATION);
        }
        for (slot, unit) in data.szTip.iter_mut().zip("Anime Hub server is running".encode_utf16()) {
            *slot = unit;
        }
        Shell_NotifyIconW(NIM_ADD, &data);
    }
}

/// Let the tray's menu follow Windows' dark mode, as Explorer's own do.
/// uxtheme has it by number only (135, since Windows 10 1903); where it is
/// missing, the menu stays light.
fn allow_dark_menus() {
    unsafe {
        let theme = LoadLibraryW(wide("uxtheme.dll").as_ptr());
        if theme.is_null() || !has_dark_menus() {
            return;
        }
        if let Some(set_mode) = GetProcAddress(theme, 135 as *const u8) {
            let set_mode: unsafe extern "system" fn(i32) -> i32 = std::mem::transmute(set_mode);
            set_mode(1); // AllowDark
        }
    }
}

/// Number 135 was another function before 1903 (build 18362).
fn has_dark_menus() -> bool {
    unsafe {
        let ntdll = GetModuleHandleW(wide("ntdll.dll").as_ptr());
        let Some(ask) = GetProcAddress(ntdll, c"RtlGetNtVersionNumbers".as_ptr() as *const u8) else {
            return false;
        };
        let ask: unsafe extern "system" fn(*mut u32, *mut u32, *mut u32) = std::mem::transmute(ask);
        let (mut major, mut minor, mut build) = (0, 0, 0);
        ask(&mut major, &mut minor, &mut build);
        major >= 10 && build & 0xFFFF >= 18362
    }
}

fn show_menu(window: HWND) {
    unsafe {
        let menu = CreatePopupMenu();
        AppendMenuW(menu, MF_STRING, OPEN, wide("Open Anime Hub").as_ptr());
        AppendMenuW(menu, MF_STRING, QUIT, wide("Quit").as_ptr());
        let mut at: POINT = std::mem::zeroed();
        GetCursorPos(&mut at);
        // Without this the menu stays open when you click elsewhere.
        SetForegroundWindow(window);
        let picked = TrackPopupMenu(menu, TPM_RETURNCMD | TPM_NONOTIFY, at.x, at.y, 0, window, std::ptr::null());
        DestroyMenu(menu);
        match picked as usize {
            OPEN => crate::open_window(),
            QUIT => crate::QUIT.store(true, Ordering::Relaxed),
            _ => {}
        }
    }
}

unsafe extern "system" fn tray_proc(window: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match msg {
        WM_TRAY => match lparam as u32 {
            WM_LBUTTONUP => crate::open_window(),
            WM_RBUTTONUP => show_menu(window),
            _ => {}
        },
        WM_CLOSE => {
            Shell_NotifyIconW(NIM_DELETE, &icon_data(window));
            DestroyWindow(window);
        }
        WM_DESTROY => PostQuitMessage(0),
        // Explorer started after us, or restarted: the icon has to be added again.
        _ if msg != 0 && msg == TASKBAR_CREATED.load(Ordering::Relaxed) => add_icon(window),
        _ => return DefWindowProcW(window, msg, wparam, lparam),
    }
    0
}

pub struct Tray {
    window: isize,
    thread: Option<std::thread::JoinHandle<()>>,
}

pub fn show_tray() -> Option<Tray> {
    let (send, receive) = std::sync::mpsc::channel();
    allow_dark_menus();
    let thread = std::thread::spawn(move || unsafe {
        let name = wide("AnimeHubTray");
        TASKBAR_CREATED.store(RegisterWindowMessageW(wide("TaskbarCreated").as_ptr()), Ordering::Relaxed);
        let mut class: WNDCLASSW = std::mem::zeroed();
        class.lpfnWndProc = Some(tray_proc);
        class.hInstance = GetModuleHandleW(std::ptr::null());
        class.lpszClassName = name.as_ptr();
        RegisterClassW(&class);
        let window = CreateWindowExW(0, name.as_ptr(), name.as_ptr(), 0, 0, 0, 0, 0,
                                     std::ptr::null_mut(), std::ptr::null_mut(), class.hInstance, std::ptr::null());
        let _ = send.send(window as isize);
        if window.is_null() {
            return;
        }
        add_icon(window);
        let mut msg: MSG = std::mem::zeroed();
        while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    });
    let window = receive.recv().ok().filter(|w| *w != 0)?;
    Some(Tray { window, thread: Some(thread) })
}

impl Drop for Tray {
    fn drop(&mut self) {
        unsafe { PostMessageW(self.window as HWND, WM_CLOSE, 0, 0) };
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}
