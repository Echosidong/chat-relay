#!/usr/bin/env python3
"""Native Win32 ctypes backend for chat-relay on Windows 10/11 (zero third-party deps)."""

from __future__ import annotations

import ctypes
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

# Distinctive dwExtraInfo tag for SendInput events created by chat-relay itself.
# We ignore ONLY our own injected events (not all LLKHF_INJECTED events) so
# remote keyboard tools like Barrier / Synergy / RDP keep working seamlessly.
CHAT_RELAY_EXTRA_INFO = 0x43524C59  # 'CRLY'

# Win32 hook & message constants
HC_ACTION = 0
WH_KEYBOARD_LL = 13
LLKHF_INJECTED = 0x00000010

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_CLIPBOARDUPDATE = 0x031D
WM_APP = 0x8000

# Virtual-key codes
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_ESCAPE = 0x1B
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_A = 0x41
VK_C = 0x43
VK_V = 0x56
VK_X = 0x58

# Modifier bitmask (internal normalized representation)
MOD_SHIFT = 1 << 0
MOD_CTRL = 1 << 1
MOD_ALT = 1 << 2
MOD_WIN = 1 << 3

# SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2
KEYEVENTF_KEYUP = 0x0002

# Clipboard format constants
CF_BITMAP = 2
CF_METAFILEPICT = 3
CF_DIB = 8
CF_UNICODETEXT = 13
CF_ENHMETAFILE = 14
CF_HDROP = 15
CF_DIBV5 = 17

GMEM_MOVEABLE = 0x0002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ALREADY_EXISTS = 183

# Tray icon & popup menu constants
NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIM_SETVERSION = 0x00000004
NOTIFYICON_VERSION_4 = 4

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

NIIF_INFO = 0x00000001
NIIF_NOSOUND = 0x00000010

IDI_APPLICATION = 32512
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_CHECKED = 0x00000008
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

WS_OVERLAPPED = 0x00000000

MEDIA_STD_FORMATS = frozenset(
    {
        CF_BITMAP,
        CF_DIB,
        CF_HDROP,
        CF_DIBV5,
    }
)

MEDIA_NAMED_FORMATS = frozenset(
    {
        "png",
        "jfif",
        "gif",
        "image/png",
        "image/jpeg",
        "image/bmp",
        "image/webp",
        "filegroupdescriptor",
        "filegroupdescriptorw",
        "shell idlist array",
    }
)

MEDIA_NAME_PREFIXES = ("image/",)

CHAT_RICH_FORMAT_PREFIXES = (
    "wechat",
    "weixin",
    "qq_",
    "tencent",
)

# Cap clipboard text reads to 4 MiB UTF-16LE (~2 million chars) so copying huge
# files/logs elsewhere never balloons RAM or stalls the daemon.
MAX_CLIPBOARD_TEXT_BYTES = 4 * 1024 * 1024
MAX_RICH_INSPECT_BYTES = 256 * 1024

_RICH_MEDIA_MARKERS = (
    "<img",
    "<image",
    'type="1"',
    "type='1'",
    'filepath="',
    "filepath='",
    'file_path="',
    "file_path='",
    'imgpath="',
    "imgpath='",
    "data:image/",
    'src="file:',
    "src='file:",
)

_KEY_NAME_TO_VK: dict[str, int] = {
    "return": VK_RETURN,
    "enter": VK_RETURN,
    "esc": VK_ESCAPE,
    "escape": VK_ESCAPE,
    "space": 0x20,
    "tab": 0x09,
    "backspace": 0x08,
    "insert": 0x2D,
    "delete": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
}
for _ch in "abcdefghijklmnopqrstuvwxyz":
    _KEY_NAME_TO_VK[_ch] = ord(_ch.upper())
for _d in "0123456789":
    _KEY_NAME_TO_VK[_d] = ord(_d)
for _n in range(1, 13):
    _KEY_NAME_TO_VK[f"f{_n}"] = 0x6F + _n


def parse_win_hotkey(spec: str) -> tuple[int, int]:
    """Parse hotkey string like 'ctrl+shift+return' into (mod_mask, vk_code)."""
    mod_map = {
        "ctrl": MOD_CTRL,
        "control": MOD_CTRL,
        "shift": MOD_SHIFT,
        "alt": MOD_ALT,
        "menu": MOD_ALT,
        "win": MOD_WIN,
        "super": MOD_WIN,
    }
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"Empty hotkey specification: {spec!r}")

    mods = 0
    for token in parts[:-1]:
        if token not in mod_map:
            raise ValueError(f"Unknown modifier {token!r} in hotkey {spec!r}")
        mods |= mod_map[token]

    key_token = parts[-1]
    if key_token not in _KEY_NAME_TO_VK:
        raise ValueError(f"Unknown virtual key {key_token!r} in hotkey {spec!r}")
    return mods, _KEY_NAME_TO_VK[key_token]


def is_media_clipboard_formats(
    std_formats: Iterable[int],
    named_formats: Iterable[str],
) -> bool:
    """Return True if Windows clipboard formats unambiguously carry images or files.

    HTML Format, Rich Text Format, metafiles (CF_METAFILEPICT / CF_ENHMETAFILE from
    Word/WPS), and chat-client rich-edit wrappers (WeChat/QQ pure text copies) are NOT
    blindly treated as media here so text copied from browsers, editors, Word/WPS,
    WeChat, or QQ splits cleanly on Ctrl+V. Embedded media inside WeChat/QQ rich
    formats is checked separately via ``rich_payload_has_media``.
    """
    for fmt in std_formats:
        if fmt in MEDIA_STD_FORMATS:
            return True
    for raw_name in named_formats:
        name = raw_name.strip().lower()
        if not name:
            continue
        if name in MEDIA_NAMED_FORMATS or name.startswith(MEDIA_NAME_PREFIXES):
            return True
    return False


def is_chat_rich_format_name(raw_name: str) -> bool:
    """Return True if a registered clipboard format belongs to WeChat/QQ rich text."""
    name = raw_name.strip().lower()
    return bool(name) and name.startswith(CHAT_RICH_FORMAT_PREFIXES)


def rich_payload_has_media(raw: bytes) -> bool:
    """Return True if a WeChat/QQ rich-edit clipboard payload embeds images or files."""
    if not raw:
        return False
    # QQ_Unicode_RichEdit_Format and similar formats are often UTF-16LE XML.
    sample = raw[:MAX_RICH_INSPECT_BYTES]
    candidates: list[str] = []
    if len(sample) >= 2:
        odd_zeros = sum(1 for i in range(1, min(len(sample), 256), 2) if sample[i] == 0)
        if odd_zeros >= min(len(sample), 256) // 6:
            even_len = len(sample) & ~1
            candidates.append(sample[:even_len].decode("utf-16-le", errors="ignore").lower())
    candidates.append(sample.decode("utf-8", errors="ignore").lower())
    for text in candidates:
        if any(marker in text for marker in _RICH_MEDIA_MARKERS):
            return True
    return False


def normalize_for_win_clipboard(text: str) -> str:
    """Convert LF line endings to CRLF for broad Win32/RichEdit/Qt/Electron compatibility."""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")


@dataclass(frozen=True)
class ClipboardSnapshot:
    text: str | None
    has_media: bool
    seq: int


# ---------------------------------------------------------------------------
# 64-bit safe Win32 ctypes structures (defined cleanly across platforms)
# ---------------------------------------------------------------------------

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t
HWND = ctypes.c_void_p
HMENU = ctypes.c_void_p
HINSTANCE = ctypes.c_void_p
HICON = ctypes.c_void_p
HCURSOR = ctypes.c_void_p
HBRUSH = ctypes.c_void_p
HHOOK = ctypes.c_void_p
HGLOBAL = ctypes.c_void_p
HANDLE = ctypes.c_void_p
ATOM = ctypes.c_uint16
DWORD = ctypes.c_uint32
WORD = ctypes.c_uint16
UINT = ctypes.c_uint32
LONG = ctypes.c_int32
BOOL = ctypes.c_int32


class POINT(ctypes.Structure):
    _fields_ = [("x", LONG), ("y", LONG)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", HWND),
        ("message", UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", DWORD),
        ("pt", POINT),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", DWORD),
        ("scanCode", DWORD),
        ("flags", DWORD),
        ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", LONG),
        ("dy", LONG),
        ("mouseData", DWORD),
        ("dwFlags", DWORD),
        ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", WORD),
        ("wScan", WORD),
        ("dwFlags", DWORD),
        ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", DWORD),
        ("wParamL", WORD),
        ("wParamH", WORD),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", DWORD),
        ("u", INPUT_UNION),
    ]


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", DWORD),
        ("Data2", WORD),
        ("Data3", WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", DWORD),
        ("hWnd", HWND),
        ("uID", UINT),
        ("uFlags", UINT),
        ("uCallbackMessage", UINT),
        ("hIcon", HICON),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", DWORD),
        ("dwStateMask", DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uVersion", UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", HICON),
    ]


if sys.platform == "win32":
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)
    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)
else:
    WNDPROC = ctypes.CFUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)
    HOOKPROC = ctypes.CFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", UINT),
        ("style", UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", HINSTANCE),
        ("hIcon", HICON),
        ("hCursor", HCURSOR),
        ("hbrBackground", HBRUSH),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", HICON),
    ]


class Win32Backend:
    """Encapsulates all Win32 DLL bindings for hooks, clipboard, input, windows, and tray."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32Backend can only run on Windows")

        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self._bind_symbols()

        self._hinstance = self.kernel32.GetModuleHandleW(None)
        self._hook_handle: int = 0
        self._hook_cb_ref = None
        self._wndproc_ref = None
        self._mutex_handle: int = 0
        self._tray_added: bool = False
        self._tray_hwnd: int = 0
        self._tray_uid: int = 1
        self._tray_icon_handle: int = 0
        self._owns_tray_icon: bool = False
        self._cf_can_include_history: int = int(
            self.user32.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
        )
        self._cf_can_upload_cloud: int = int(
            self.user32.RegisterClipboardFormatW("CanUploadClipboardContent")
        )
        self._cf_exclude_monitor: int = int(
            self.user32.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
        )

    def _bind_symbols(self) -> None:
        u = self.user32
        k = self.kernel32
        s = self.shell32

        k.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        k.GetModuleHandleW.restype = HINSTANCE
        k.CreateMutexW.argtypes = [ctypes.c_void_p, BOOL, ctypes.c_wchar_p]
        k.CreateMutexW.restype = HANDLE
        k.CloseHandle.argtypes = [HANDLE]
        k.CloseHandle.restype = BOOL
        k.OpenProcess.argtypes = [DWORD, BOOL, DWORD]
        k.OpenProcess.restype = HANDLE
        k.QueryFullProcessImageNameW.argtypes = [
            HANDLE,
            DWORD,
            ctypes.c_wchar_p,
            ctypes.POINTER(DWORD),
        ]
        k.QueryFullProcessImageNameW.restype = BOOL
        k.GlobalAlloc.argtypes = [UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = HGLOBAL
        k.GlobalLock.argtypes = [HGLOBAL]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [HGLOBAL]
        k.GlobalUnlock.restype = BOOL
        k.GlobalFree.argtypes = [HGLOBAL]
        k.GlobalFree.restype = HGLOBAL
        k.GlobalSize.argtypes = [HGLOBAL]
        k.GlobalSize.restype = ctypes.c_size_t
        k.GetCurrentProcess.argtypes = []
        k.GetCurrentProcess.restype = HANDLE
        k.SetProcessWorkingSetSize.argtypes = [HANDLE, ctypes.c_size_t, ctypes.c_size_t]
        k.SetProcessWorkingSetSize.restype = BOOL

        u.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        u.RegisterClassExW.restype = ATOM
        u.UnregisterClassW.argtypes = [ctypes.c_wchar_p, HINSTANCE]
        u.UnregisterClassW.restype = BOOL
        u.CreateWindowExW.argtypes = [
            DWORD,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            HWND,
            HMENU,
            HINSTANCE,
            ctypes.c_void_p,
        ]
        u.CreateWindowExW.restype = HWND
        u.DestroyWindow.argtypes = [HWND]
        u.DestroyWindow.restype = BOOL
        u.DefWindowProcW.argtypes = [HWND, UINT, WPARAM, LPARAM]
        u.DefWindowProcW.restype = LRESULT
        u.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
        u.PostMessageW.restype = BOOL
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.PostQuitMessage.restype = None
        u.GetMessageW.argtypes = [ctypes.POINTER(MSG), HWND, UINT, UINT]
        u.GetMessageW.restype = BOOL
        u.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
        u.TranslateMessage.restype = BOOL
        u.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
        u.DispatchMessageW.restype = LRESULT
        u.SetTimer.argtypes = [HWND, ctypes.c_size_t, UINT, ctypes.c_void_p]
        u.SetTimer.restype = ctypes.c_size_t
        u.KillTimer.argtypes = [HWND, ctypes.c_size_t]
        u.KillTimer.restype = BOOL
        u.RegisterWindowMessageW.argtypes = [ctypes.c_wchar_p]
        u.RegisterWindowMessageW.restype = UINT

        u.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, HINSTANCE, DWORD]
        u.SetWindowsHookExW.restype = HHOOK
        u.UnhookWindowsHookEx.argtypes = [HHOOK]
        u.UnhookWindowsHookEx.restype = BOOL
        u.CallNextHookEx.argtypes = [HHOOK, ctypes.c_int, WPARAM, LPARAM]
        u.CallNextHookEx.restype = LRESULT

        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = HWND
        u.SetForegroundWindow.argtypes = [HWND]
        u.SetForegroundWindow.restype = BOOL
        u.IsWindow.argtypes = [HWND]
        u.IsWindow.restype = BOOL
        u.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(DWORD)]
        u.GetWindowThreadProcessId.restype = DWORD
        u.GetClassNameW.argtypes = [HWND, ctypes.c_wchar_p, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int

        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        u.MapVirtualKeyW.argtypes = [UINT, UINT]
        u.MapVirtualKeyW.restype = UINT
        u.SendInput.argtypes = [UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        u.SendInput.restype = UINT

        u.RegisterClipboardFormatW.argtypes = [ctypes.c_wchar_p]
        u.RegisterClipboardFormatW.restype = UINT

        u.AddClipboardFormatListener.argtypes = [HWND]
        u.AddClipboardFormatListener.restype = BOOL
        u.RemoveClipboardFormatListener.argtypes = [HWND]
        u.RemoveClipboardFormatListener.restype = BOOL
        u.GetClipboardSequenceNumber.argtypes = []
        u.GetClipboardSequenceNumber.restype = DWORD
        u.OpenClipboard.argtypes = [HWND]
        u.OpenClipboard.restype = BOOL
        u.CloseClipboard.argtypes = []
        u.CloseClipboard.restype = BOOL
        u.EmptyClipboard.argtypes = []
        u.EmptyClipboard.restype = BOOL
        u.EnumClipboardFormats.argtypes = [UINT]
        u.EnumClipboardFormats.restype = UINT
        u.GetClipboardFormatNameW.argtypes = [UINT, ctypes.c_wchar_p, ctypes.c_int]
        u.GetClipboardFormatNameW.restype = ctypes.c_int
        u.IsClipboardFormatAvailable.argtypes = [UINT]
        u.IsClipboardFormatAvailable.restype = BOOL
        u.GetClipboardData.argtypes = [UINT]
        u.GetClipboardData.restype = HANDLE
        u.SetClipboardData.argtypes = [UINT, HANDLE]
        u.SetClipboardData.restype = HANDLE

        u.LoadIconW.argtypes = [HINSTANCE, ctypes.c_void_p]
        u.LoadIconW.restype = HICON
        u.LoadImageW.argtypes = [HINSTANCE, ctypes.c_wchar_p, UINT, ctypes.c_int, ctypes.c_int, UINT]
        u.LoadImageW.restype = HANDLE
        u.DestroyIcon.argtypes = [HICON]
        u.DestroyIcon.restype = BOOL
        u.CreatePopupMenu.argtypes = []
        u.CreatePopupMenu.restype = HMENU
        u.AppendMenuW.argtypes = [HMENU, UINT, ctypes.c_size_t, ctypes.c_wchar_p]
        u.AppendMenuW.restype = BOOL
        u.TrackPopupMenu.argtypes = [
            HMENU,
            UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            HWND,
            ctypes.c_void_p,
        ]
        u.TrackPopupMenu.restype = BOOL
        u.DestroyMenu.argtypes = [HMENU]
        u.DestroyMenu.restype = BOOL
        u.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        u.GetCursorPos.restype = BOOL

        s.Shell_NotifyIconW.argtypes = [DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        s.Shell_NotifyIconW.restype = BOOL

    # ------------------------------------------------------------------
    # Single-instance mutex
    # ------------------------------------------------------------------

    def acquire_mutex(self, name: str) -> bool:
        handle = self.kernel32.CreateMutexW(None, False, name)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateMutexW failed")
        already = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
        if already:
            self.kernel32.CloseHandle(handle)
            return False
        self._mutex_handle = int(handle)
        return True

    def release_mutex(self) -> None:
        if self._mutex_handle:
            self.kernel32.CloseHandle(self._mutex_handle)
            self._mutex_handle = 0

    # ------------------------------------------------------------------
    # Hidden message window, timers & keyboard hook
    # ------------------------------------------------------------------

    def create_message_window(
        self,
        class_name: str,
        window_title: str,
        wndproc_py: Callable[[int, int, int, int], int],
    ) -> int:
        self._wndproc_ref = WNDPROC(wndproc_py)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = self._hinstance
        wc.lpszClassName = class_name

        atom = self.user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            # 1410 = ERROR_CLASS_ALREADY_EXISTS
            if err != 1410:
                raise OSError(err, "RegisterClassExW failed")

        hwnd = self.user32.CreateWindowExW(
            0,
            class_name,
            window_title,
            WS_OVERLAPPED,
            0,
            0,
            0,
            0,
            None,
            None,
            self._hinstance,
            None,
        )
        if not hwnd:
            raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")
        return int(hwnd)

    def def_window_proc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        return int(self.user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def destroy_window(self, hwnd: int, class_name: str | None = None) -> None:
        if hwnd:
            self.user32.DestroyWindow(hwnd)
        if class_name:
            self.user32.UnregisterClassW(class_name, self._hinstance)

    def register_window_message(self, name: str) -> int:
        return int(self.user32.RegisterWindowMessageW(name))

    def post_message(self, hwnd: int, msg: int, wparam: int = 0, lparam: int = 0) -> bool:
        return bool(self.user32.PostMessageW(hwnd, msg, wparam, lparam))

    def post_quit(self, code: int = 0) -> None:
        self.user32.PostQuitMessage(code)

    def set_timer(self, hwnd: int, timer_id: int, delay_ms: int) -> int:
        return int(self.user32.SetTimer(hwnd, timer_id, max(1, int(delay_ms)), None))

    def kill_timer(self, hwnd: int, timer_id: int) -> None:
        self.user32.KillTimer(hwnd, timer_id)

    def install_keyboard_hook(self, callback: Callable[[int, int, int], int]) -> int:
        self._hook_cb_ref = HOOKPROC(callback)
        handle = self.user32.SetWindowsHookExW(
            WH_KEYBOARD_LL,
            self._hook_cb_ref,
            self._hinstance,
            0,
        )
        if not handle:
            raise OSError(ctypes.get_last_error(), "SetWindowsHookExW failed")
        self._hook_handle = int(handle)
        return self._hook_handle

    def uninstall_keyboard_hook(self) -> None:
        if self._hook_handle:
            self.user32.UnhookWindowsHookEx(self._hook_handle)
            self._hook_handle = 0
        self._hook_cb_ref = None

    def call_next_hook(self, ncode: int, wparam: int, lparam: int) -> int:
        return int(self.user32.CallNextHookEx(self._hook_handle, ncode, wparam, lparam))

    def run_message_loop(self) -> None:
        msg = MSG()
        while True:
            rc = self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if rc <= 0:
                break
            self.user32.TranslateMessage(ctypes.byref(msg))
            self.user32.DispatchMessageW(ctypes.byref(msg))

    # ------------------------------------------------------------------
    # Foreground window & process inspection
    # ------------------------------------------------------------------

    def get_foreground_window(self) -> int:
        hwnd = self.user32.GetForegroundWindow()
        return int(hwnd or 0)

    def is_window(self, hwnd: int) -> bool:
        return bool(hwnd and self.user32.IsWindow(hwnd))

    def get_window_info(self, hwnd: int) -> tuple[str, str]:
        """Return (process_basename_lower, window_class_name) for hwnd."""
        if not hwnd:
            return ("", "")

        cls_buf = ctypes.create_unicode_buffer(256)
        cls_len = self.user32.GetClassNameW(hwnd, cls_buf, 256)
        win_class = cls_buf.value[:cls_len] if cls_len > 0 else ""

        pid = DWORD(0)
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        if pid.value:
            hproc = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if hproc:
                try:
                    path_buf = ctypes.create_unicode_buffer(1024)
                    size = DWORD(1024)
                    if self.kernel32.QueryFullProcessImageNameW(
                        hproc, 0, path_buf, ctypes.byref(size)
                    ):
                        proc_name = Path(path_buf.value[: size.value]).name.lower()
                finally:
                    self.kernel32.CloseHandle(hproc)

        return (proc_name, win_class)

    # ------------------------------------------------------------------
    # Modifier / key state & SendInput
    # ------------------------------------------------------------------

    def is_vk_down(self, vk: int) -> bool:
        return bool(self.user32.GetAsyncKeyState(vk) & 0x8000)

    def is_any_vk_down(self, vks: Iterable[int]) -> bool:
        return any(self.is_vk_down(vk) for vk in vks)

    def query_modifiers(self) -> int:
        mods = 0
        if self.is_any_vk_down((VK_SHIFT, VK_LSHIFT, VK_RSHIFT)):
            mods |= MOD_SHIFT
        if self.is_any_vk_down((VK_CONTROL, VK_LCONTROL, VK_RCONTROL)):
            mods |= MOD_CTRL
        if self.is_any_vk_down((VK_MENU, VK_LMENU, VK_RMENU)):
            mods |= MOD_ALT
        if self.is_any_vk_down((VK_LWIN, VK_RWIN)):
            mods |= MOD_WIN
        return mods

    def send_key_combo(self, mods_mask: int, vk: int) -> bool:
        """Synthesize a tagged key combo via SendInput without disturbing held modifiers."""
        events: list[tuple[int, int]] = []
        pressed_mods: list[int] = []

        if (mods_mask & MOD_CTRL) and not self.is_any_vk_down((VK_CONTROL, VK_LCONTROL, VK_RCONTROL)):
            events.append((VK_LCONTROL, 0))
            pressed_mods.append(VK_LCONTROL)
        if (mods_mask & MOD_SHIFT) and not self.is_any_vk_down((VK_SHIFT, VK_LSHIFT, VK_RSHIFT)):
            events.append((VK_LSHIFT, 0))
            pressed_mods.append(VK_LSHIFT)
        if (mods_mask & MOD_ALT) and not self.is_any_vk_down((VK_MENU, VK_LMENU, VK_RMENU)):
            events.append((VK_LMENU, 0))
            pressed_mods.append(VK_LMENU)

        events.append((vk, 0))
        events.append((vk, KEYEVENTF_KEYUP))

        for mod_vk in reversed(pressed_mods):
            events.append((mod_vk, KEYEVENTF_KEYUP))

        arr = (INPUT * len(events))()
        for idx, (ev_vk, flags) in enumerate(events):
            scan = int(self.user32.MapVirtualKeyW(ev_vk, 0)) & 0xFFFF
            arr[idx].type = INPUT_KEYBOARD
            arr[idx].u.ki = KEYBDINPUT(
                wVk=ev_vk,
                wScan=scan,
                dwFlags=flags,
                time=0,
                dwExtraInfo=CHAT_RELAY_EXTRA_INFO,
            )

        sent = self.user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
        return int(sent) == len(events)

    def trim_working_set(self) -> None:
        """Hint Windows to reclaim freed pages after large relay buffers are released."""
        try:
            proc = self.kernel32.GetCurrentProcess()
            if proc:
                max_size_t = ctypes.c_size_t(-1).value
                self.kernel32.SetProcessWorkingSetSize(proc, max_size_t, max_size_t)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Clipboard listener & thread-safe read/write
    # ------------------------------------------------------------------

    def add_clipboard_listener(self, hwnd: int) -> bool:
        return bool(self.user32.AddClipboardFormatListener(hwnd))

    def remove_clipboard_listener(self, hwnd: int) -> None:
        if hwnd:
            self.user32.RemoveClipboardFormatListener(hwnd)

    def get_clipboard_seq(self) -> int:
        return int(self.user32.GetClipboardSequenceNumber())

    def _open_clipboard_retry(self, hwnd: int, retries: int = 8, delay_sec: float = 0.008) -> bool:
        for attempt in range(max(1, retries)):
            if self.user32.OpenClipboard(hwnd):
                return True
            if attempt + 1 < retries and delay_sec > 0:
                time.sleep(delay_sec)
        return False

    def read_clipboard_snapshot(
        self,
        hwnd: int,
        *,
        retries: int = 12,
        max_text_bytes: int = MAX_CLIPBOARD_TEXT_BYTES,
    ) -> ClipboardSnapshot | None:
        """Inspect clipboard formats and read CF_UNICODETEXT safely with size bounds."""
        if not self._open_clipboard_retry(hwnd, retries=retries, delay_sec=0.008 if retries > 1 else 0.0):
            return None
        try:
            seq = self.get_clipboard_seq()
            std_formats: list[int] = []
            named_formats: list[str] = []
            chat_rich_fmt_ids: list[int] = []
            fmt = 0
            name_buf = ctypes.create_unicode_buffer(128)
            while True:
                fmt = int(self.user32.EnumClipboardFormats(fmt))
                if fmt == 0:
                    break
                std_formats.append(fmt)
                if fmt >= 0xC000:
                    nlen = self.user32.GetClipboardFormatNameW(fmt, name_buf, 128)
                    if nlen > 0:
                        fname = name_buf.value[:nlen]
                        named_formats.append(fname)
                        if is_chat_rich_format_name(fname):
                            chat_rich_fmt_ids.append(fmt)

            if is_media_clipboard_formats(std_formats, named_formats):
                return ClipboardSnapshot(text=None, has_media=True, seq=seq)

            if not self.user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return ClipboardSnapshot(text=None, has_media=False, seq=seq)

            # For WeChat/QQ rich-edit clipboard entries that also provide CF_UNICODETEXT,
            # only treat as media if the rich payload actually embeds images/attachments.
            for rich_fmt in chat_rich_fmt_ids:
                hrich = self.user32.GetClipboardData(rich_fmt)
                if not hrich:
                    continue
                rich_size = int(self.kernel32.GlobalSize(hrich))
                if rich_size <= 0:
                    continue
                read_len = min(rich_size, MAX_RICH_INSPECT_BYTES)
                rptr = self.kernel32.GlobalLock(hrich)
                if not rptr:
                    continue
                try:
                    raw = ctypes.string_at(rptr, read_len)
                finally:
                    self.kernel32.GlobalUnlock(hrich)
                if rich_payload_has_media(raw):
                    return ClipboardSnapshot(text=None, has_media=True, seq=seq)

            hdata = self.user32.GetClipboardData(CF_UNICODETEXT)
            if not hdata:
                return ClipboardSnapshot(text=None, has_media=False, seq=seq)

            byte_size = int(self.kernel32.GlobalSize(hdata))
            if byte_size <= 0:
                return ClipboardSnapshot(text=None, has_media=False, seq=seq)
            if max_text_bytes > 0 and byte_size > max_text_bytes:
                # Refuse to ingest multi-megabyte clipboard payloads into memory.
                return ClipboardSnapshot(text=None, has_media=False, seq=seq)

            ptr = self.kernel32.GlobalLock(hdata)
            if not ptr:
                return ClipboardSnapshot(text=None, has_media=False, seq=seq)
            try:
                max_wchars = byte_size // 2
                raw_text = ctypes.wstring_at(ptr, max_wchars)
                nul_idx = raw_text.find("\x00")
                text = raw_text[:nul_idx] if nul_idx != -1 else raw_text
            finally:
                self.kernel32.GlobalUnlock(hdata)

            return ClipboardSnapshot(text=text, has_media=False, seq=seq)
        finally:
            self.user32.CloseClipboard()

    def _set_clipboard_dword_flag(self, fmt: int, value: int = 0) -> None:
        """Attach a 4-byte DWORD metadata format while clipboard is open (best-effort)."""
        if not fmt:
            return
        hmem = int(self.kernel32.GlobalAlloc(GMEM_MOVEABLE, 4) or 0)
        if not hmem:
            return
        transferred = False
        try:
            ptr = self.kernel32.GlobalLock(hmem)
            if not ptr:
                return
            try:
                raw = ctypes.c_uint32(value)
                ctypes.memmove(ptr, ctypes.byref(raw), 4)
            finally:
                self.kernel32.GlobalUnlock(hmem)
            if self.user32.SetClipboardData(fmt, hmem):
                transferred = True
        finally:
            if not transferred:
                self.kernel32.GlobalFree(hmem)

    def set_clipboard_text(
        self,
        hwnd: int,
        text: str,
        *,
        normalize_crlf: bool = False,
        exclude_history: bool = True,
        retries: int = 12,
    ) -> int | None:
        """Write UTF-16LE text to Windows clipboard and return new clipboard sequence number."""
        payload = normalize_for_win_clipboard(text) if normalize_crlf else text
        encoded = payload.encode("utf-16-le") + b"\x00\x00"

        if not self._open_clipboard_retry(hwnd, retries=retries):
            return None
        hglobal = 0
        transferred = False
        try:
            if not self.user32.EmptyClipboard():
                return None
            hglobal = int(self.kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded)) or 0)
            if not hglobal:
                return None
            ptr = self.kernel32.GlobalLock(hglobal)
            if not ptr:
                return None
            try:
                ctypes.memmove(ptr, encoded, len(encoded))
            finally:
                self.kernel32.GlobalUnlock(hglobal)

            if not self.user32.SetClipboardData(CF_UNICODETEXT, hglobal):
                return None
            transferred = True
            if exclude_history:
                self._set_clipboard_dword_flag(self._cf_can_include_history, 0)
                self._set_clipboard_dword_flag(self._cf_can_upload_cloud, 0)
        finally:
            if hglobal and not transferred:
                self.kernel32.GlobalFree(hglobal)
            self.user32.CloseClipboard()
        # Query sequence number AFTER CloseClipboard(), because Windows synthesizes
        # compatibility formats (CF_TEXT/CF_OEMTEXT/CF_LOCALE) during CloseClipboard()
        # and increments GetClipboardSequenceNumber() there.
        return self.get_clipboard_seq() if transferred else None

    # ------------------------------------------------------------------
    # System tray icon, balloon toast & context menu
    # ------------------------------------------------------------------

    def _load_tray_icon(self, icon_path: Path | None = None) -> int:
        if icon_path is not None and icon_path.is_file():
            handle = self.user32.LoadImageW(
                None,
                str(icon_path),
                IMAGE_ICON,
                0,
                0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
            if handle:
                self._owns_tray_icon = True
                return int(handle)
        self._owns_tray_icon = False
        return int(self.user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION)) or 0)

    def add_tray_icon(
        self,
        hwnd: int,
        callback_msg: int,
        tooltip: str,
        icon_path: Path | None = None,
    ) -> bool:
        self._tray_hwnd = hwnd
        if not self._tray_icon_handle:
            self._tray_icon_handle = self._load_tray_icon(icon_path)

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = self._tray_uid
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = callback_msg
        nid.hIcon = self._tray_icon_handle
        nid.szTip = tooltip[:127]

        ok = bool(self.shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
        if ok:
            self._tray_added = True
        return ok

    def update_tray_tooltip(self, tooltip: str) -> None:
        if not self._tray_added or not self._tray_hwnd:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._tray_hwnd
        nid.uID = self._tray_uid
        nid.uFlags = NIF_TIP
        nid.szTip = tooltip[:127]
        self.shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def show_tray_balloon(self, title: str, body: str) -> None:
        if not self._tray_added or not self._tray_hwnd:
            return
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._tray_hwnd
        nid.uID = self._tray_uid
        nid.uFlags = NIF_INFO
        nid.szInfoTitle = title[:63]
        nid.szInfo = body[:255]
        nid.dwInfoFlags = NIIF_INFO | NIIF_NOSOUND
        self.shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def remove_tray_icon(self) -> None:
        if self._tray_added and self._tray_hwnd:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = self._tray_hwnd
            nid.uID = self._tray_uid
            self.shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            self._tray_added = False
        if self._tray_icon_handle:
            if self._owns_tray_icon:
                self.user32.DestroyIcon(self._tray_icon_handle)
            self._tray_icon_handle = 0
            self._owns_tray_icon = False

    def show_popup_menu(self, hwnd: int, items: list[tuple[int, str, int]]) -> int:
        """Display a native popup menu at cursor position; returns selected command ID or 0."""
        hmenu = self.user32.CreatePopupMenu()
        if not hmenu:
            return 0
        try:
            for item_id, label, flags in items:
                self.user32.AppendMenuW(hmenu, flags, item_id, label if not (flags & MF_SEPARATOR) else None)
            pt = POINT()
            self.user32.GetCursorPos(ctypes.byref(pt))
            self.user32.SetForegroundWindow(hwnd)
            cmd = int(
                self.user32.TrackPopupMenu(
                    hmenu,
                    TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                    pt.x,
                    pt.y,
                    0,
                    hwnd,
                    None,
                )
            )
            self.user32.PostMessageW(hwnd, WM_NULL, 0, 0)
            return cmd
        finally:
            self.user32.DestroyMenu(hmenu)
