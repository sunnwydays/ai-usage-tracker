"""Zero-dependency 64-bit Win32 system tray icon and icon asset generator."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path
import threading
from typing import Callable

from PIL import Image, ImageDraw

from config import ICON_PATH

LRESULT = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 1
WM_UPDATE_TIP = WM_USER + 2

WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

NIIF_INFO = 0x00000001
NIIF_ERROR = 0x00000003
NIIF_NOSOUND = 0x00000010

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

MF_STRING = 0x00000000
MF_CHECKED = 0x00000008
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100

HWND_BROADCAST = wintypes.HWND(0xFFFF)

CMD_TOGGLE = 1001
CMD_REFRESH = 1002
CMD_TOPMOST = 1003
CMD_STARTUP = 1004
CMD_OPEN_DATA = 1005
CMD_QUIT = 1006
CMD_ADVISOR = 1007
CMD_SOUND = 1008
CMD_OVERLAY_MODE = 1009
CMD_RESTART = 1010


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_ubyte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT

user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM

user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND

user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL

user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL

user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL

user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT

user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL

user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None

user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT

user32.LoadImageW.argtypes = [
    wintypes.HINSTANCE,
    wintypes.LPCWSTR,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.LoadImageW.restype = wintypes.HANDLE

user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL

user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU

user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ULONG_PTR, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL

user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.LPVOID,
]
user32.TrackPopupMenu.restype = wintypes.BOOL

user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL

user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL

user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL

shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


def ensure_tray_icon_file(icon_path: Path = ICON_PATH) -> Path:
    """Create a crisp multi-size dark icon with 3 usage bars if missing."""
    if icon_path.exists():
        return icon_path
    icon_path.parent.mkdir(parents=True, exist_ok=True)

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Dark rounded tile
    draw.rounded_rectangle((2, 2, size - 3, size - 3), radius=14, fill=(15, 17, 23, 255), outline=(54, 63, 82, 255), width=3)

    # Three usage bars: Claude coral, Codex emerald, Antigravity cyan-blue
    bars = [
        (14, 16, 50, 24, (232, 141, 103, 255)),
        (14, 28, 42, 36, (52, 211, 153, 255)),
        (14, 40, 48, 48, (96, 165, 250, 255)),
    ]
    for x0, y0, x1, y1, color in bars:
        draw.rounded_rectangle((x0, y0, 50, y1), radius=3, fill=(36, 42, 54, 255))
        draw.rounded_rectangle((x0, y0, x1, y1), radius=3, fill=color)

    img.save(str(icon_path), format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48)])
    return icon_path


def broadcast_show_overlay() -> None:
    """Ask any already-running instance to show its overlay (never hides it)."""
    msg_id = user32.RegisterWindowMessageW("AIUsageTrackerShowOverlay")
    if msg_id:
        user32.PostMessageW(HWND_BROADCAST, msg_id, 0, 0)


class Win32TrayIcon:
    """Native Windows taskbar notification icon running its own Win32 message loop."""

    def __init__(
        self,
        on_toggle: Callable[[], None],
        on_show: Callable[[], None],
        on_refresh: Callable[[], None],
        on_toggle_topmost: Callable[[], None],
        on_toggle_startup: Callable[[], None],
        on_open_data: Callable[[], None],
        on_quit: Callable[[], None],
        is_visible_cb: Callable[[], bool],
        is_topmost_cb: Callable[[], bool],
        is_startup_cb: Callable[[], bool],
        on_toggle_advisor: Callable[[], None] | None = None,
        is_advisor_cb: Callable[[], bool] | None = None,
        on_toggle_sound: Callable[[], None] | None = None,
        is_sound_cb: Callable[[], bool] | None = None,
        on_toggle_overlay_mode: Callable[[], None] | None = None,
        is_overlay_mode_cb: Callable[[], bool] | None = None,
        on_restart: Callable[[], None] | None = None,
        icon_path: Path = ICON_PATH,
    ) -> None:
        self.on_toggle = on_toggle
        self.on_show = on_show
        self.on_refresh = on_refresh
        self.on_toggle_topmost = on_toggle_topmost
        self.on_toggle_startup = on_toggle_startup
        self.on_open_data = on_open_data
        self.on_quit = on_quit
        self.on_restart = on_restart
        self.is_visible_cb = is_visible_cb
        self.is_topmost_cb = is_topmost_cb
        self.is_startup_cb = is_startup_cb
        self.on_toggle_advisor = on_toggle_advisor
        self.is_advisor_cb = is_advisor_cb
        self.on_toggle_sound = on_toggle_sound
        self.is_sound_cb = is_sound_cb
        self.on_toggle_overlay_mode = on_toggle_overlay_mode
        self.is_overlay_mode_cb = is_overlay_mode_cb
        self.icon_path = Path(icon_path)

        self._hwnd: wintypes.HWND | None = None
        self._hicon: wintypes.HICON | None = None
        self._tooltip = "AI Usage Tracker — click to toggle"
        self._tip_lock = threading.Lock()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._taskbar_created_msg = 0
        self._show_overlay_msg = 0
        self._wndproc_ref = None
        self._nid_added = False

    def start(self) -> None:
        """Start the Win32 tray message loop in a daemon thread."""
        ensure_tray_icon_file(self.icon_path)
        self._thread = threading.Thread(target=self._run_loop, name="Win32TrayThread", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def _add_tray_icon(self) -> None:
        if not self._hwnd:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        with self._tip_lock:
            nid.szTip = self._tooltip[:127]
        self._nid_added = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

    def _modify_tooltip(self) -> None:
        if not self._hwnd or not self._nid_added:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_TIP
        with self._tip_lock:
            nid.szTip = self._tooltip[:127]
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def notify(self, title: str, message: str, *, error: bool = False) -> bool:
        """Show a silent Windows notification; the caller plays any sound."""
        if not self._hwnd or not self._nid_added:
            return False
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_INFO
        nid.szInfoTitle = title[:63]
        nid.szInfo = (message or title)[:255]
        nid.dwInfoFlags = (NIIF_ERROR if error else NIIF_INFO) | NIIF_NOSOUND
        return bool(shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)))

    def _remove_tray_icon(self) -> None:
        if not self._hwnd or not self._nid_added:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        self._nid_added = False

    def update_tooltip(self, text: str) -> None:
        """Thread-safe update of the tray icon hover tooltip."""
        clean = (text or "AI Usage Tracker")[:127]
        with self._tip_lock:
            self._tooltip = clean
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_UPDATE_TIP, 0, 0)

    def stop(self) -> None:
        """Remove tray icon and exit the Win32 message loop."""
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)

    def _show_context_menu(self) -> None:
        if not self._hwnd:
            return
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            noun = "Overlay" if (self.is_overlay_mode_cb is None or self.is_overlay_mode_cb()) else "Window"
            vis_label = f"Hide {noun}" if self.is_visible_cb() else f"Show {noun}"
            user32.AppendMenuW(hmenu, MF_STRING, CMD_TOGGLE, vis_label)
            user32.AppendMenuW(hmenu, MF_STRING, CMD_REFRESH, "Refresh Now")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)

            if self.on_toggle_advisor is not None and self.is_advisor_cb is not None:
                adv_flags = MF_STRING | (MF_CHECKED if self.is_advisor_cb() else 0)
                user32.AppendMenuW(hmenu, adv_flags, CMD_ADVISOR, "Show Usage Advisor")

            if self.on_toggle_sound is not None and self.is_sound_cb is not None:
                snd_flags = MF_STRING | (MF_CHECKED if self.is_sound_cb() else 0)
                user32.AppendMenuW(hmenu, snd_flags, CMD_SOUND, "Completion Sound")

            if self.on_toggle_overlay_mode is not None and self.is_overlay_mode_cb is not None:
                ov_flags = MF_STRING | (MF_CHECKED if self.is_overlay_mode_cb() else 0)
                user32.AppendMenuW(hmenu, ov_flags, CMD_OVERLAY_MODE, "Overlay Mode")

            top_flags = MF_STRING | (MF_CHECKED if self.is_topmost_cb() else 0)
            user32.AppendMenuW(hmenu, top_flags, CMD_TOPMOST, "Always on Top")

            start_flags = MF_STRING | (MF_CHECKED if self.is_startup_cb() else 0)
            user32.AppendMenuW(hmenu, start_flags, CMD_STARTUP, "Start with Windows")

            user32.AppendMenuW(hmenu, MF_STRING, CMD_OPEN_DATA, "Open Data Folder")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            if self.on_restart is not None:
                user32.AppendMenuW(hmenu, MF_STRING, CMD_RESTART, "Restart")
            user32.AppendMenuW(hmenu, MF_STRING, CMD_QUIT, "Quit")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(self._hwnd)
            cmd = user32.TrackPopupMenu(
                hmenu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                self._hwnd,
                None,
            )
            user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)

            if cmd == CMD_TOGGLE:
                self.on_toggle()
            elif cmd == CMD_REFRESH:
                self.on_refresh()
            elif cmd == CMD_ADVISOR and self.on_toggle_advisor is not None:
                self.on_toggle_advisor()
            elif cmd == CMD_SOUND and self.on_toggle_sound is not None:
                self.on_toggle_sound()
            elif cmd == CMD_OVERLAY_MODE and self.on_toggle_overlay_mode is not None:
                self.on_toggle_overlay_mode()
            elif cmd == CMD_TOPMOST:
                self.on_toggle_topmost()
            elif cmd == CMD_STARTUP:
                self.on_toggle_startup()
            elif cmd == CMD_OPEN_DATA:
                self.on_open_data()
            elif cmd == CMD_RESTART and self.on_restart is not None:
                self.on_restart()
            elif cmd == CMD_QUIT:
                self.on_quit()
        finally:
            user32.DestroyMenu(hmenu)

    def _run_loop(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        self._taskbar_created_msg = user32.RegisterWindowMessageW("TaskbarCreated")
        self._show_overlay_msg = user32.RegisterWindowMessageW("AIUsageTrackerShowOverlay")

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == self._taskbar_created_msg and self._taskbar_created_msg != 0:
                self._add_tray_icon()
                return 0
            if msg == self._show_overlay_msg and self._show_overlay_msg != 0:
                self.on_show()
                return 0
            if msg == WM_TRAYICON:
                event = lparam & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self.on_toggle()
                elif event == WM_RBUTTONUP:
                    self._show_context_menu()
                return 0
            if msg == WM_UPDATE_TIP:
                self._modify_tooltip()
                return 0
            if msg == WM_CLOSE:
                self._remove_tray_icon()
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                self._remove_tray_icon()
                if self._hicon:
                    user32.DestroyIcon(self._hicon)
                    self._hicon = None
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(wndproc)
        class_name = "AIUsageTrackerTrayWindow"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = ctypes.cast(self._wndproc_ref, ctypes.c_void_p).value
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        user32.RegisterClassExW(ctypes.byref(wc))

        self._hicon = user32.LoadImageW(
            None,
            str(self.icon_path),
            IMAGE_ICON,
            0,
            0,
            LR_LOADFROMFILE | LR_DEFAULTSIZE,
        )

        self._hwnd = user32.CreateWindowExW(
            0,
            class_name,
            "AIUsageTrackerTray",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            hinst,
            None,
        )

        self._add_tray_icon()
        self._ready.set()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
