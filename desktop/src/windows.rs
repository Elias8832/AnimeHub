/* The wrapper's Windows-only pieces (TODO 74): the leash, the singleton
   and the error box. */

use std::os::windows::io::AsRawHandle;
use std::process::Child;
use std::sync::atomic::{AtomicU32, Ordering};

use windows_sys::Win32::Foundation::{
    CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, HANDLE, HWND, LPARAM, LRESULT, POINT, WPARAM,
};
use windows_sys::Win32::Graphics::Gdi::{
    EnumDisplayDevicesW, DISPLAY_DEVICEW, DISPLAY_DEVICE_ACTIVE, DISPLAY_DEVICE_MIRRORING_DRIVER,
};
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK,
};
use windows_sys::Win32::System::SystemInformation::GetLocalTime;
use windows_sys::Win32::System::Threading::{CreateMutexW, OpenMutexW, SYNCHRONIZATION_SYNCHRONIZE};
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NOTIFYICONDATAW,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyMenu, DestroyWindow,
    DispatchMessageW, EnumWindows, GetCursorPos, GetMessageW, GetWindowThreadProcessId, LoadIconW, MessageBoxW, PostMessageW,
    PostQuitMessage, RegisterClassW, RegisterWindowMessageW, SetForegroundWindow, TrackPopupMenu,
    TranslateMessage, IDI_APPLICATION, MB_ICONERROR, MB_OK, MF_STRING, MSG, TPM_NONOTIFY,
    TPM_RETURNCMD, WM_APP, WM_CLOSE, WM_DESTROY, WM_LBUTTONUP, WM_RBUTTONUP, WNDCLASSW,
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
        data.hIcon = LoadIconW(GetModuleHandleW(std::ptr::null()), 1 as *const u16);
        if data.hIcon.is_null() {
            data.hIcon = LoadIconW(std::ptr::null_mut(), IDI_APPLICATION);
        }
        for (slot, unit) in data.szTip.iter_mut().zip("Anime Hub server is running".encode_utf16()) {
            *slot = unit;
        }
        Shell_NotifyIconW(NIM_ADD, &data);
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
