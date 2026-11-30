#!/usr/bin/env python3
"""Low-level X11 / XI2 / XTest ctypes backend for chat-relay."""

from __future__ import annotations

import ctypes
import ctypes.util
from dataclasses import dataclass
from typing import Iterable

KeyPress = 2
KeyRelease = 3
DestroyNotify = 17
PropertyNotify = 28
MappingNotify = 34
GenericEvent = 35

StructureNotifyMask = 1 << 17
PropertyChangeMask = 1 << 22

GrabModeSync = 0
GrabModeAsync = 1
# <X11/X.h> XAllowEvents modes: AsyncKeyboard=3, ReplayKeyboard=5
AsyncKeyboard = 3
ReplayKeyboard = 5
CurrentTime = 0
AnyPropertyType = 0
XA_WINDOW = 33

ShiftMask = 1 << 0
LockMask = 1 << 1
ControlMask = 1 << 2
Mod1Mask = 1 << 3
Mod2Mask = 1 << 4
Mod4Mask = 1 << 6

LOCK_MOD_VARIANTS = (0, LockMask, Mod2Mask, LockMask | Mod2Mask)
CHECKED_MOD_MASK = ShiftMask | ControlMask | Mod1Mask | Mod4Mask

XI_ALL_MASTER_DEVICES = 1
XI_RAW_KEY_PRESS = 13
XI_RAW_KEY_RELEASE = 14
XI_KEY_REPEAT = 1 << 16

BAD_WINDOW = 3
BAD_MATCH = 8
BAD_DRAWABLE = 9
BAD_ACCESS = 10


class XKeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("x_root", ctypes.c_int),
        ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint),
        ("keycode", ctypes.c_uint),
        ("same_screen", ctypes.c_int),
    ]


class XPropertyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("atom", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("state", ctypes.c_int),
    ]


class XMappingEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("request", ctypes.c_int),
        ("first_keycode", ctypes.c_int),
        ("count", ctypes.c_int),
    ]


class XDestroyWindowEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("event", ctypes.c_ulong),
        ("window", ctypes.c_ulong),
    ]


class XGenericEventCookie(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("extension", ctypes.c_int),
        ("evtype", ctypes.c_int),
        ("cookie", ctypes.c_uint),
        ("data", ctypes.c_void_p),
    ]


class XIRawEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("extension", ctypes.c_int),
        ("evtype", ctypes.c_int),
        ("time", ctypes.c_ulong),
        ("deviceid", ctypes.c_int),
        ("sourceid", ctypes.c_int),
        ("detail", ctypes.c_int),
        ("flags", ctypes.c_int),
    ]


class XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xkey", XKeyEvent),
        ("xdestroywindow", XDestroyWindowEvent),
        ("xproperty", XPropertyEvent),
        ("xmapping", XMappingEvent),
        ("xcookie", XGenericEventCookie),
        ("pad", ctypes.c_long * 24),
    ]


class XModifierKeymap(ctypes.Structure):
    _fields_ = [
        ("max_keypermod", ctypes.c_int),
        ("modifiermap", ctypes.POINTER(ctypes.c_ubyte)),
    ]


class XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


class XClassHint(ctypes.Structure):
    _fields_ = [
        ("res_name", ctypes.c_void_p),
        ("res_class", ctypes.c_void_p),
    ]


class XIEventMask(ctypes.Structure):
    _fields_ = [
        ("deviceid", ctypes.c_int),
        ("mask_len", ctypes.c_int),
        ("mask", ctypes.POINTER(ctypes.c_ubyte)),
    ]


@dataclass(frozen=True)
class ActiveWindowChangedEvent:
    window_id: int


@dataclass(frozen=True)
class GrabbedKeyPressEvent:
    window_id: int
    keycode: int
    state: int
    time: int


@dataclass(frozen=True)
class RawKeyPressEvent:
    keycode: int
    mods: int
    time: int


@dataclass(frozen=True)
class KeymapChangedEvent:
    pass


@dataclass(frozen=True)
class WindowDestroyedEvent:
    window_id: int


XERROR_HANDLER_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(XErrorEvent))


class X11Backend:
    """Thin, defensive ctypes bridge to X11, XInput2, and XTest."""

    def __init__(self) -> None:
        x11_path = ctypes.util.find_library("X11") or "libX11.so.6"
        xi_path = ctypes.util.find_library("Xi") or "libXi.so.6"
        xtst_path = ctypes.util.find_library("Xtst") or "libXtst.so.6"

        self.xlib = ctypes.CDLL(x11_path)
        self.xi = ctypes.CDLL(xi_path)
        self.xtst = ctypes.CDLL(xtst_path)
        self._bind_symbols()

        self._last_error_code = 0
        self._error_cb = XERROR_HANDLER_TYPE(self._on_x_error)
        self.xlib.XSetErrorHandler(self._error_cb)

        self.display = self.xlib.XOpenDisplay(None)
        if not self.display:
            raise RuntimeError("Cannot open X11 display (DISPLAY not set or unavailable)")

        self.root = self.xlib.XDefaultRootWindow(self.display)
        self.atom_active_window = self.xlib.XInternAtom(self.display, b"_NET_ACTIVE_WINDOW", 0)
        self.atom_clipboard = self.xlib.XInternAtom(self.display, b"CLIPBOARD", 0)

        self.xlib.XSelectInput(self.display, self.root, PropertyChangeMask)
        self._mod_keycode_map: dict[int, int] = {}
        self._pressed_mod_keycodes: set[int] = set()
        self._setup_xi2()
        self.refresh_modifier_map()
        self.xlib.XFlush(self.display)

    def _on_x_error(self, _display: int, err_ptr: ctypes.POINTER(XErrorEvent)) -> int:
        if err_ptr:
            self._last_error_code = int(err_ptr.contents.error_code)
        return 0

    def consume_error(self) -> int:
        code = self._last_error_code
        self._last_error_code = 0
        return code

    def _bind_symbols(self) -> None:
        x = self.xlib
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x.XCloseDisplay.restype = ctypes.c_int
        x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x.XDefaultRootWindow.restype = ctypes.c_ulong
        x.XConnectionNumber.argtypes = [ctypes.c_void_p]
        x.XConnectionNumber.restype = ctypes.c_int
        x.XPending.argtypes = [ctypes.c_void_p]
        x.XPending.restype = ctypes.c_int
        x.XEventsQueued.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XEventsQueued.restype = ctypes.c_int
        x.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.POINTER(XEvent)]
        x.XNextEvent.restype = ctypes.c_int
        x.XGetEventData.argtypes = [ctypes.c_void_p, ctypes.POINTER(XGenericEventCookie)]
        x.XGetEventData.restype = ctypes.c_int
        x.XFreeEventData.argtypes = [ctypes.c_void_p, ctypes.POINTER(XGenericEventCookie)]
        x.XSelectInput.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long]
        x.XSelectInput.restype = ctypes.c_int
        x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XSync.restype = ctypes.c_int
        x.XFlush.argtypes = [ctypes.c_void_p]
        x.XFlush.restype = ctypes.c_int
        x.XSetErrorHandler.argtypes = [XERROR_HANDLER_TYPE]
        x.XSetErrorHandler.restype = ctypes.c_void_p
        x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x.XInternAtom.restype = ctypes.c_ulong
        x.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        x.XGetWindowProperty.restype = ctypes.c_int
        x.XGetClassHint.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(XClassHint)]
        x.XGetClassHint.restype = ctypes.c_int
        x.XGetInputFocus.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
        ]
        x.XGetInputFocus.restype = ctypes.c_int
        x.XQueryTree.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
            ctypes.POINTER(ctypes.c_uint),
        ]
        x.XQueryTree.restype = ctypes.c_int
        x.XFree.argtypes = [ctypes.c_void_p]
        x.XFree.restype = ctypes.c_int
        x.XStringToKeysym.argtypes = [ctypes.c_char_p]
        x.XStringToKeysym.restype = ctypes.c_ulong
        x.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x.XKeysymToKeycode.restype = ctypes.c_ubyte
        x.XRefreshKeyboardMapping.argtypes = [ctypes.POINTER(XMappingEvent)]
        x.XRefreshKeyboardMapping.restype = ctypes.c_int
        x.XGrabKey.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        x.XGrabKey.restype = ctypes.c_int
        x.XUngrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong]
        x.XUngrabKey.restype = ctypes.c_int
        x.XAllowEvents.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ulong]
        x.XAllowEvents.restype = ctypes.c_int
        x.XQueryPointer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint),
        ]
        x.XQueryPointer.restype = ctypes.c_int
        x.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_char * 32]
        x.XQueryKeymap.restype = ctypes.c_int
        x.XGetGeometry.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
        ]
        x.XGetGeometry.restype = ctypes.c_int
        x.XGetModifierMapping.argtypes = [ctypes.c_void_p]
        x.XGetModifierMapping.restype = ctypes.POINTER(XModifierKeymap)
        x.XFreeModifiermap.argtypes = [ctypes.POINTER(XModifierKeymap)]
        x.XFreeModifiermap.restype = ctypes.c_int
        x.XGetSelectionOwner.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x.XGetSelectionOwner.restype = ctypes.c_ulong

        self.xi.XIQueryVersion.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
        ]
        self.xi.XIQueryVersion.restype = ctypes.c_int
        self.xi.XISelectEvents.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(XIEventMask),
            ctypes.c_int,
        ]
        self.xi.XISelectEvents.restype = ctypes.c_int

        self.xtst.XTestFakeKeyEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        self.xtst.XTestFakeKeyEvent.restype = ctypes.c_int

    def _setup_xi2(self) -> None:
        major, minor = ctypes.c_int(2), ctypes.c_int(2)
        if self.xi.XIQueryVersion(self.display, ctypes.byref(major), ctypes.byref(minor)) != 0:
            raise RuntimeError("XInput2 extension unavailable")
        mask_bytes = (ctypes.c_ubyte * 4)(0, 0, 0, 0)
        mask_bytes[XI_RAW_KEY_PRESS // 8] |= 1 << (XI_RAW_KEY_PRESS % 8)
        mask_bytes[XI_RAW_KEY_RELEASE // 8] |= 1 << (XI_RAW_KEY_RELEASE % 8)
        evmask = XIEventMask(XI_ALL_MASTER_DEVICES, 4, mask_bytes)
        self.xi.XISelectEvents(self.display, self.root, ctypes.byref(evmask), 1)

    def refresh_modifier_map(self) -> None:
        """Rebuild modifier keycode -> mask table from X server modifier mapping."""
        mm = self.xlib.XGetModifierMapping(self.display)
        if not mm:
            return
        new_map: dict[int, int] = {}
        try:
            mkp = int(mm.contents.max_keypermod)
            row_to_mask = (
                (0, ShiftMask),
                (2, ControlMask),
                (3, Mod1Mask),
                (6, Mod4Mask),
            )
            for row, mask in row_to_mask:
                for i in range(mkp):
                    kc = int(mm.contents.modifiermap[row * mkp + i])
                    if kc:
                        new_map[kc] = new_map.get(kc, 0) | mask
        finally:
            self.xlib.XFreeModifiermap(mm)
        self._mod_keycode_map = new_map
        self._sync_pressed_modifiers_from_keymap()

    def _sync_pressed_modifiers_from_keymap(self) -> None:
        keymap = (ctypes.c_char * 32)()
        self.xlib.XQueryKeymap(self.display, keymap)
        raw = bytes(keymap)
        self._pressed_mod_keycodes = {
            kc
            for kc in self._mod_keycode_map
            if 0 < kc < 256 and (raw[kc // 8] & (1 << (kc % 8)))
        }

    def _tracked_modifiers(self) -> int:
        mask = 0
        for kc in self._pressed_mod_keycodes:
            mask |= self._mod_keycode_map.get(kc, 0)
        return mask & CHECKED_MOD_MASK

    def connection_fd(self) -> int:
        return int(self.xlib.XConnectionNumber(self.display))

    def has_pending(self) -> bool:
        return bool(self.xlib.XPending(self.display) > 0)

    def has_queued(self) -> bool:
        """Return True if Xlib already buffered events in memory (QueuedAlready=0)."""
        return bool(self.display and self.xlib.XEventsQueued(self.display, 0) > 0)

    def keycode_from_keysym(self, name: str) -> int:
        keysym = self.xlib.XStringToKeysym(name.encode("utf-8"))
        if not keysym:
            return 0
        return int(self.xlib.XKeysymToKeycode(self.display, keysym))

    def parse_hotkey(self, spec: str) -> tuple[int, int]:
        """Parse e.g. 'ctrl+shift+return' -> (mod_mask, keycode)."""
        mod_map = {
            "ctrl": ControlMask,
            "control": ControlMask,
            "shift": ShiftMask,
            "alt": Mod1Mask,
            "mod1": Mod1Mask,
            "super": Mod4Mask,
            "mod4": Mod4Mask,
        }
        key_aliases = {
            "enter": "Return",
            "return": "Return",
            "esc": "Escape",
            "escape": "Escape",
        }
        parts = [p.strip() for p in spec.split("+") if p.strip()]
        if not parts:
            raise ValueError(f"Empty hotkey specification: {spec!r}")
        mod_mask = 0
        key_token = parts[-1]
        for token in parts[:-1]:
            low = token.lower()
            if low not in mod_map:
                raise ValueError(f"Unknown modifier {token!r} in hotkey {spec!r}")
            mod_mask |= mod_map[low]
        keysym_name = key_aliases.get(key_token.lower(), key_token)
        keycode = self.keycode_from_keysym(keysym_name)
        if not keycode:
            raise ValueError(f"Unknown key {key_token!r} in hotkey {spec!r}")
        return mod_mask, keycode

    def get_active_window(self) -> int:
        """Return currently focused top-level X11 window ID, or 0."""
        actual_type = ctypes.c_ulong()
        actual_format = ctypes.c_int()
        nitems = ctypes.c_ulong()
        bytes_after = ctypes.c_ulong()
        prop_ptr = ctypes.c_void_p()

        rc = self.xlib.XGetWindowProperty(
            self.display,
            self.root,
            self.atom_active_window,
            0,
            1,
            0,
            XA_WINDOW,
            ctypes.byref(actual_type),
            ctypes.byref(actual_format),
            ctypes.byref(nitems),
            ctypes.byref(bytes_after),
            ctypes.byref(prop_ptr),
        )
        win_id = 0
        if rc == 0 and prop_ptr.value:
            if actual_format.value == 32 and nitems.value >= 1:
                win_id = int(ctypes.cast(prop_ptr, ctypes.POINTER(ctypes.c_ulong)).contents.value)
            self.xlib.XFree(prop_ptr)

        if win_id:
            return win_id

        # Fallback: walk up from XGetInputFocus to a client window with WM_CLASS
        focus_win = ctypes.c_ulong()
        revert_to = ctypes.c_int()
        self.xlib.XGetInputFocus(self.display, ctypes.byref(focus_win), ctypes.byref(revert_to))
        cur = int(focus_win.value)
        for _ in range(16):
            if cur <= 1 or cur == self.root:
                return 0
            cls = self.get_window_class(cur)
            if cls != ("", ""):
                return cur
            parent = self._get_parent(cur)
            if not parent or parent == cur:
                break
            cur = parent
        return 0

    def _get_parent(self, window_id: int) -> int:
        root_ret = ctypes.c_ulong()
        parent_ret = ctypes.c_ulong()
        children_ptr = ctypes.POINTER(ctypes.c_ulong)()
        nchildren = ctypes.c_uint()
        ok = self.xlib.XQueryTree(
            self.display,
            window_id,
            ctypes.byref(root_ret),
            ctypes.byref(parent_ret),
            ctypes.byref(children_ptr),
            ctypes.byref(nchildren),
        )
        if children_ptr:
            self.xlib.XFree(children_ptr)
        return int(parent_ret.value) if ok else 0

    def get_window_class(self, window_id: int) -> tuple[str, str]:
        """Return (res_name, res_class) for window_id, or ('', '') on failure."""
        if not window_id:
            return ("", "")
        hint = XClassHint()
        self.consume_error()
        ok = self.xlib.XGetClassHint(self.display, window_id, ctypes.byref(hint))
        if not ok:
            return ("", "")
        res_name = ""
        res_class = ""
        try:
            if hint.res_name:
                res_name = ctypes.string_at(hint.res_name).decode("utf-8", errors="replace")
            if hint.res_class:
                res_class = ctypes.string_at(hint.res_class).decode("utf-8", errors="replace")
        finally:
            if hint.res_name:
                self.xlib.XFree(hint.res_name)
            if hint.res_class:
                self.xlib.XFree(hint.res_class)
        return (res_name, res_class)

    def get_clipboard_owner(self) -> int:
        return int(self.xlib.XGetSelectionOwner(self.display, self.atom_clipboard))

    def window_exists(self, window_id: int) -> bool:
        """Return True if window_id is still a valid X11 window/drawable."""
        if not window_id:
            return False
        self.xlib.XSync(self.display, 0)
        self.consume_error()
        root_ret = ctypes.c_ulong()
        x_ret = ctypes.c_int()
        y_ret = ctypes.c_int()
        w_ret = ctypes.c_uint()
        h_ret = ctypes.c_uint()
        bw_ret = ctypes.c_uint()
        depth_ret = ctypes.c_uint()
        ok = self.xlib.XGetGeometry(
            self.display,
            window_id,
            ctypes.byref(root_ret),
            ctypes.byref(x_ret),
            ctypes.byref(y_ret),
            ctypes.byref(w_ret),
            ctypes.byref(h_ret),
            ctypes.byref(bw_ret),
            ctypes.byref(depth_ret),
        )
        return bool(ok) and self.consume_error() == 0

    def watch_window_destroy(self, window_id: int) -> bool:
        """Subscribe to StructureNotifyMask on window_id to receive DestroyNotify."""
        if not window_id:
            return False
        self.xlib.XSync(self.display, 0)
        self.consume_error()
        self.xlib.XSelectInput(self.display, window_id, StructureNotifyMask)
        self.xlib.XSync(self.display, 0)
        return self.consume_error() == 0

    def unwatch_window_destroy(self, window_id: int) -> None:
        if not window_id or window_id == self.root:
            return
        self.xlib.XSelectInput(self.display, window_id, 0)
        self.xlib.XFlush(self.display)

    def grab_key(self, window_id: int, keycode: int, mods: int) -> bool:
        """Grab keycode+mods (with CapsLock/NumLock variants) synchronously on window_id."""
        if not window_id or not keycode:
            return False
        self.xlib.XSync(self.display, 0)
        self.consume_error()
        for variant in LOCK_MOD_VARIANTS:
            self.xlib.XGrabKey(
                self.display,
                keycode,
                mods | variant,
                window_id,
                0,
                GrabModeAsync,
                GrabModeSync,
            )
        self.xlib.XSync(self.display, 0)
        err = self.consume_error()
        return err == 0

    def ungrab_key(self, window_id: int, keycode: int, mods: int) -> None:
        if not window_id or not keycode:
            return
        for variant in LOCK_MOD_VARIANTS:
            self.xlib.XUngrabKey(self.display, keycode, mods | variant, window_id)
        self.xlib.XFlush(self.display)

    def allow_replay(self, event_time: int) -> None:
        self.xlib.XAllowEvents(self.display, ReplayKeyboard, event_time)
        self.xlib.XFlush(self.display)

    def allow_consume(self, event_time: int) -> None:
        self.xlib.XAllowEvents(self.display, AsyncKeyboard, event_time)
        self.xlib.XFlush(self.display)

    def query_modifiers(self) -> int:
        """Query current keyboard modifier state mask."""
        root_ret = ctypes.c_ulong()
        child_ret = ctypes.c_ulong()
        rx = ctypes.c_int()
        ry = ctypes.c_int()
        wx = ctypes.c_int()
        wy = ctypes.c_int()
        mask_ret = ctypes.c_uint()
        ok = self.xlib.XQueryPointer(
            self.display,
            self.root,
            ctypes.byref(root_ret),
            ctypes.byref(child_ret),
            ctypes.byref(rx),
            ctypes.byref(ry),
            ctypes.byref(wx),
            ctypes.byref(wy),
            ctypes.byref(mask_ret),
        )
        return int(mask_ret.value) if ok else 0

    def is_any_keycode_down(self, keycodes: Iterable[int]) -> bool:
        keymap = (ctypes.c_char * 32)()
        self.xlib.XQueryKeymap(self.display, keymap)
        raw = bytes(keymap)
        for kc in keycodes:
            if 0 < kc < 256 and (raw[kc // 8] & (1 << (kc % 8))):
                return True
        return False

    def send_key_combo(self, mods_mask: int, keycode: int) -> None:
        """Synthesize key combination via XTest without disturbing already-held modifiers."""
        if not keycode:
            return
        ctrl_l = self.keycode_from_keysym("Control_L")
        ctrl_r = self.keycode_from_keysym("Control_R")
        shift_l = self.keycode_from_keysym("Shift_L")
        shift_r = self.keycode_from_keysym("Shift_R")
        alt_l = self.keycode_from_keysym("Alt_L")
        alt_r = self.keycode_from_keysym("Alt_R")

        pressed_by_us: list[int] = []
        if (mods_mask & ControlMask) and ctrl_l and not self.is_any_keycode_down((ctrl_l, ctrl_r)):
            self.xtst.XTestFakeKeyEvent(self.display, ctrl_l, 1, CurrentTime)
            pressed_by_us.append(ctrl_l)
        if (mods_mask & ShiftMask) and shift_l and not self.is_any_keycode_down((shift_l, shift_r)):
            self.xtst.XTestFakeKeyEvent(self.display, shift_l, 1, CurrentTime)
            pressed_by_us.append(shift_l)
        if (mods_mask & Mod1Mask) and alt_l and not self.is_any_keycode_down((alt_l, alt_r)):
            self.xtst.XTestFakeKeyEvent(self.display, alt_l, 1, CurrentTime)
            pressed_by_us.append(alt_l)

        self.xtst.XTestFakeKeyEvent(self.display, keycode, 1, CurrentTime)
        self.xtst.XTestFakeKeyEvent(self.display, keycode, 0, CurrentTime)

        for mod_kc in reversed(pressed_by_us):
            self.xtst.XTestFakeKeyEvent(self.display, mod_kc, 0, CurrentTime)

        self.xlib.XFlush(self.display)

    def poll_events(self) -> list[object]:
        """Drain all currently queued X11/XI2 events without blocking."""
        events: list[object] = []
        ev = XEvent()
        while self.xlib.XPending(self.display) > 0:
            self.xlib.XNextEvent(self.display, ctypes.byref(ev))
            etype = ev.type

            if etype == KeyPress:
                events.append(
                    GrabbedKeyPressEvent(
                        window_id=int(ev.xkey.window),
                        keycode=int(ev.xkey.keycode),
                        state=int(ev.xkey.state),
                        time=int(ev.xkey.time),
                    )
                )
            elif etype == DestroyNotify:
                events.append(WindowDestroyedEvent(window_id=int(ev.xdestroywindow.window)))
            elif etype == PropertyNotify:
                if int(ev.xproperty.window) == self.root and int(ev.xproperty.atom) == self.atom_active_window:
                    events.append(ActiveWindowChangedEvent(window_id=self.get_active_window()))
            elif etype == MappingNotify:
                self.xlib.XRefreshKeyboardMapping(ctypes.byref(ev.xmapping))
                self.refresh_modifier_map()
                events.append(KeymapChangedEvent())
            elif etype == GenericEvent:
                if self.xlib.XGetEventData(self.display, ctypes.byref(ev.xcookie)):
                    try:
                        if ev.xcookie.evtype == XI_RAW_KEY_PRESS and ev.xcookie.data:
                            raw = ctypes.cast(ev.xcookie.data, ctypes.POINTER(XIRawEvent)).contents
                            kc = int(raw.detail)
                            if kc in self._mod_keycode_map:
                                self._pressed_mod_keycodes.add(kc)
                            if not (raw.flags & XI_KEY_REPEAT):
                                mods = self._tracked_modifiers()
                                events.append(
                                    RawKeyPressEvent(
                                        keycode=kc,
                                        mods=mods,
                                        time=int(raw.time),
                                    )
                                )
                        elif ev.xcookie.evtype == XI_RAW_KEY_RELEASE and ev.xcookie.data:
                            raw = ctypes.cast(ev.xcookie.data, ctypes.POINTER(XIRawEvent)).contents
                            kc = int(raw.detail)
                            if kc in self._mod_keycode_map:
                                self._pressed_mod_keycodes.discard(kc)
                    finally:
                        self.xlib.XFreeEventData(self.display, ctypes.byref(ev.xcookie))

        if self._pressed_mod_keycodes:
            keymap = (ctypes.c_char * 32)()
            self.xlib.XQueryKeymap(self.display, keymap)
            if self.xlib.XPending(self.display) == 0:
                raw = bytes(keymap)
                self._pressed_mod_keycodes = {
                    kc
                    for kc in self._pressed_mod_keycodes
                    if 0 < kc < 256 and (raw[kc // 8] & (1 << (kc % 8)))
                }

        return events

    def close(self) -> None:
        if self.display:
            self.xlib.XCloseDisplay(self.display)
            self.display = 0
