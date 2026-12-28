#!/usr/bin/env python3
"""Windows 10/11 silent long-message relay daemon + system tray for WeChat/QQ."""

from __future__ import annotations

import argparse
import ctypes
import gc
import json
import logging
import logging.handlers
import os
import sys
import time
from pathlib import Path
from typing import Callable

from config import AppProfile, RelayConfig, load_config
from splitter import split_text
from state import ActionType, RelayAction, RelayStateMachine
from win32_backend import (
    CHAT_RELAY_EXTRA_INFO,
    HC_ACTION,
    KBDLLHOOKSTRUCT,
    MF_CHECKED,
    MF_GRAYED,
    MF_SEPARATOR,
    MF_STRING,
    MOD_CTRL,
    MOD_SHIFT,
    VK_A,
    VK_CONTROL,
    VK_ESCAPE,
    VK_LCONTROL,
    VK_LSHIFT,
    VK_RCONTROL,
    VK_RETURN,
    VK_RSHIFT,
    VK_V,
    VK_X,
    WM_APP,
    WM_CLIPBOARDUPDATE,
    WM_CLOSE,
    WM_CONTEXTMENU,
    WM_DESTROY,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_LBUTTONDBLCLK,
    WM_RBUTTONUP,
    WM_SYSKEYDOWN,
    WM_SYSKEYUP,
    WM_TIMER,
    ClipboardSnapshot,
    Win32Backend,
    parse_win_hotkey,
)

LOG = logging.getLogger("chat-relay.win")

# Custom internal window messages
WM_TRAYICON = WM_APP + 1
WM_APP_PASTE_INITIAL = WM_APP + 10
WM_APP_SEND_KEY = WM_APP + 11
WM_APP_CANCEL = WM_APP + 12
WM_APP_MANUAL_SPLIT = WM_APP + 13

# Dedicated replaceable timer ID for queue timeout auto-expiry
TIMER_ID_QUEUE_EXPIRY = 1

# Safety thresholds
SWALLOW_STALE_SEC = 2.0
PASTE_IN_FLIGHT_STALE_SEC = 5.0
RECLAIM_MIN_BYTES = 32 * 1024

# Tray menu command IDs
CMD_TOGGLE_PAUSE = 1001
CMD_OPEN_CONFIG = 1002
CMD_RELOAD_CONFIG = 1003
CMD_OPEN_LOG_DIR = 1004
CMD_TOGGLE_AUTOSTART = 1005
CMD_EXIT = 1006

RUN_REG_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_VALUE = "ChatRelay"


def win_data_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    p = base / "chat-relay"
    p.mkdir(parents=True, exist_ok=True)
    return p


def win_status_path(instance_name: str) -> Path:
    base = win_data_dir()
    if instance_name == "default":
        return base / "status.json"
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in instance_name)
    return base / f"status-{safe}.json"


def autostart_command() -> str:
    """Return the quoted command line registered in HKCU\\...\\Run."""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    exe = Path(sys.executable).resolve()
    pythonw = exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.is_file() else exe
    script = Path(__file__).resolve()
    return f'"{runner}" "{script}"'


def is_autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_SUBKEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REG_VALUE)
            return bool(str(val).strip())
    except FileNotFoundError:
        return False
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            RUN_REG_SUBKEY,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                winreg.SetValueEx(key, RUN_REG_VALUE, 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, RUN_REG_VALUE)
                except FileNotFoundError:
                    pass
        return True
    except OSError as exc:
        LOG.error("Failed updating autostart registry: %s", exc)
        return False


class WinChatRelayDaemon:
    """Single-threaded Win32 message-loop daemon coordinating hook, clipboard, state, and tray."""

    def __init__(
        self,
        config: RelayConfig,
        *,
        instance_name: str = "default",
        enable_tray: bool = True,
        backend: Win32Backend | None = None,
    ) -> None:
        self.config = config
        self.instance_name = instance_name
        self.enable_tray = enable_tray
        self.status_path = win_status_path(instance_name)

        self.win = backend if backend is not None else Win32Backend()
        self.state = RelayStateMachine(
            queue_timeout_sec=config.queue_timeout_sec,
            restore_clipboard=config.restore_clipboard,
        )
        self.paused: bool = False
        self.hwnd: int = 0
        self._window_class_name = f"ChatRelayHiddenWnd_{instance_name}"
        self._wm_taskbar_created: int = 0

        # Foreground window cache
        self._last_hwnd: int = 0
        self._last_proc_name: str = ""
        self._last_win_class: str = ""
        self._last_profile: AppProfile | None = None

        # Clipboard generation tracking (lazy read on demand; zero eager text retention)
        self._last_seen_clip_seq: int = -1
        self._internal_clip_seq: int = -1
        self._external_clip_gen: int = 0
        self._last_relay_size_bytes: int = 0

        # Hotkey & re-entrancy guards
        self._manual_mods, self._manual_vk = parse_win_hotkey(config.manual_split_hotkey)
        self._paste_in_flight: bool = False
        self._paste_in_flight_at: float = 0.0
        self._return_is_down: bool = False
        self._return_down_at: float = 0.0
        self._v_swallowed_down: bool = False
        self._v_swallowed_at: float = 0.0
        self._esc_swallowed_down: bool = False
        self._esc_swallowed_at: float = 0.0
        self._manual_swallowed_down: bool = False
        self._manual_swallowed_at: float = 0.0
        self._pending_paste_request: tuple[int, AppProfile] | None = None
        self._pending_manual_hwnd: int = 0
        self._pending_manual_profile: AppProfile | None = None
        self._pending_send_hwnd: int = 0

        # One-shot timer registry: timer_id -> callback (IDs >= 100; ID 1 reserved for expiry)
        self._next_timer_id: int = 100
        self._timers: dict[int, Callable[[], None]] = {}
        self._expiry_timer_armed: bool = False

    def _set_paste_in_flight(self, value: bool) -> None:
        self._paste_in_flight = value
        self._paste_in_flight_at = time.monotonic() if value else 0.0

    def _schedule_once(self, delay_ms: int, callback: Callable[[], None]) -> int:
        if not self.hwnd:
            return 0
        tid = self._next_timer_id
        self._next_timer_id += 1
        if not self.win.set_timer(self.hwnd, tid, delay_ms):
            LOG.warning("SetTimer failed for one-shot timer id=%d", tid)
            return 0
        self._timers[tid] = callback
        return tid

    def _arm_expiry_timer(self) -> None:
        if not self.hwnd or not self.state.is_active:
            return
        delay_ms = (self.config.queue_timeout_sec + 1) * 1000
        if self.win.set_timer(self.hwnd, TIMER_ID_QUEUE_EXPIRY, delay_ms):
            self._expiry_timer_armed = True

    def _disarm_expiry_timer(self) -> None:
        if self._expiry_timer_armed and self.hwnd:
            self.win.kill_timer(self.hwnd, TIMER_ID_QUEUE_EXPIRY)
        self._expiry_timer_armed = False

    def _reclaim_memory(self, *, force: bool = False) -> None:
        should_trim = force or self._last_relay_size_bytes >= RECLAIM_MIN_BYTES
        self._last_relay_size_bytes = 0
        if should_trim:
            gc.collect()
            trim = getattr(self.win, "trim_working_set", None)
            if callable(trim):
                trim()

    def _dispatch_timer(self, tid: int) -> None:
        if tid == TIMER_ID_QUEUE_EXPIRY:
            self._disarm_expiry_timer()
            if self.state.check_expired(time.monotonic()):
                self._update_tray_and_status()
                self._notify("长消息接力已超时清空")
                self._reclaim_memory(force=True)
            return
        if self.hwnd:
            self.win.kill_timer(self.hwnd, tid)
        cb = self._timers.pop(tid, None)
        if cb is not None:
            cb()

    # ------------------------------------------------------------------
    # Foreground matching & status
    # ------------------------------------------------------------------

    def _resolve_foreground(self, hwnd: int | None = None) -> tuple[int, AppProfile | None]:
        fg = self.win.get_foreground_window() if hwnd is None else hwnd
        if not fg:
            self._last_hwnd = 0
            self._last_proc_name = ""
            self._last_win_class = ""
            self._last_profile = None
            return (0, None)

        if fg == self._last_hwnd:
            return (fg, self._last_profile)

        # Clean up dead queue window if it was closed
        if (
            self.state.is_active
            and self.state.queue_window_id is not None
            and self.state.queue_window_id != fg
            and not self.win.is_window(self.state.queue_window_id)
        ):
            self._cancel_dead_queue_window()

        proc_name, win_class = self.win.get_window_info(fg)
        profile = self.config.match_windows_target(proc_name, win_class)
        self._last_hwnd = fg
        self._last_proc_name = proc_name
        self._last_win_class = win_class
        self._last_profile = profile
        return (fg, profile)

    def _cancel_dead_queue_window(self) -> None:
        self._sync_external_clip_gen()
        self._disarm_expiry_timer()
        action = self.state.handle_cancel(self._external_clip_gen)
        if action.type == ActionType.CANCELLED and action.restore_clipboard is not None:
            expected_gen = self._external_clip_gen
            self._schedule_once(
                80,
                lambda txt=action.restore_clipboard, g=expected_gen: self._maybe_restore_clipboard(txt, g),
            )
        self._update_tray_and_status()
        self._reclaim_memory()

    def _write_status(self) -> None:
        payload = {
            "pid": os.getpid(),
            "platform": "win32",
            "instance": self.instance_name,
            "paused": self.paused,
            "config_path": str(self.config.config_path),
            "apps": {
                p.name: {
                    "process_names": list(p.process_names),
                    "window_classes": list(p.window_classes),
                    "max_chars": p.max_chars,
                    "max_bytes": p.max_bytes,
                }
                for p in self.config.apps
            },
            "send_key": self.config.send_key,
            "manual_split_hotkey": self.config.manual_split_hotkey,
            "active_window": self._last_hwnd,
            "active_process": self._last_proc_name or None,
            "active_app": self._last_profile.name if self._last_profile else None,
            "state": self.state.status_dict(),
            "updated_at": time.time(),
        }
        tmp = self.status_path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.status_path)
        except Exception as exc:
            LOG.debug("Failed writing status file: %s", exc)

    def _tray_tooltip(self) -> str:
        if self.paused:
            return "chat-relay (已暂停)"
        if self.state.is_active:
            return f"chat-relay (接力中 {self.state.current_index}/{self.state.total_chunks})"
        return "chat-relay (微信/QQ 长消息自动分段)"

    def _update_tray_and_status(self) -> None:
        if self.enable_tray:
            self.win.update_tray_tooltip(self._tray_tooltip())
        self._write_status()

    def _notify(self, title: str, body: str = "") -> None:
        if self.config.notify and self.enable_tray:
            self.win.show_tray_balloon(title, body)

    # ------------------------------------------------------------------
    # Clipboard synchronization (lazy read, zero eager OS-wide retention)
    # ------------------------------------------------------------------

    def _sync_external_clip_gen(self, *, count_external: bool = True) -> None:
        cur_seq = self.win.get_clipboard_seq()
        if cur_seq == self._internal_clip_seq:
            self._last_seen_clip_seq = cur_seq
            return
        if cur_seq != self._last_seen_clip_seq:
            self._last_seen_clip_seq = cur_seq
            if count_external:
                self._external_clip_gen += 1

    def _read_clipboard_fresh(
        self,
        *,
        retries: int = 12,
        count_external: bool = True,
    ) -> ClipboardSnapshot | None:
        snap = self.win.read_clipboard_snapshot(self.hwnd, retries=retries)
        if snap is None:
            return None
        if snap.seq == self._internal_clip_seq:
            self._last_seen_clip_seq = snap.seq
            return snap
        if snap.seq != self._last_seen_clip_seq:
            self._last_seen_clip_seq = snap.seq
            if count_external:
                self._external_clip_gen += 1
        return snap

    def _set_clipboard_internal(self, text: str, *, normalize_crlf: bool = True) -> bool:
        try:
            seq = self.win.set_clipboard_text(
                self.hwnd,
                text,
                normalize_crlf=normalize_crlf,
                exclude_history=True,
            )
        except TypeError:
            seq = self.win.set_clipboard_text(
                self.hwnd,
                text,
                normalize_crlf=normalize_crlf,
            )
        if seq is None:
            return False
        self._internal_clip_seq = seq
        self._last_seen_clip_seq = seq
        return True

    def _maybe_restore_clipboard(self, text: str, expected_gen: int) -> None:
        self._sync_external_clip_gen()
        if self._external_clip_gen == expected_gen and not self.state.is_active:
            # Preserve original line endings on restore
            self._set_clipboard_internal(text, normalize_crlf=False)
        self._reclaim_memory()

    # ------------------------------------------------------------------
    # Fast low-level keyboard hook (< 0.1ms, zero clipboard I/O or SendInput)
    # ------------------------------------------------------------------

    def _clear_stale_hook_guards(self, now: float) -> None:
        if self._v_swallowed_down and (now - self._v_swallowed_at) > SWALLOW_STALE_SEC:
            self._v_swallowed_down = False
        if self._esc_swallowed_down and (now - self._esc_swallowed_at) > SWALLOW_STALE_SEC:
            self._esc_swallowed_down = False
        if self._manual_swallowed_down and (now - self._manual_swallowed_at) > SWALLOW_STALE_SEC:
            self._manual_swallowed_down = False
        if self._return_is_down and (now - self._return_down_at) > 0.8:
            self._return_is_down = False
        if self._paste_in_flight and (now - self._paste_in_flight_at) > PASTE_IN_FLIGHT_STALE_SEC:
            LOG.warning("Recovering stale _paste_in_flight guard after %.1fs", now - self._paste_in_flight_at)
            self._set_paste_in_flight(False)

    def _on_keyboard_hook(self, ncode: int, wparam: int, lparam: int) -> int:
        if ncode != HC_ACTION or self.paused:
            return self.win.call_next_hook(ncode, wparam, lparam)

        try:
            return self._handle_keyboard_hook_event(ncode, wparam, lparam)
        except Exception:
            LOG.exception("Unhandled error in keyboard hook; passing key through")
            return self.win.call_next_hook(ncode, wparam, lparam)

    def _handle_keyboard_hook_event(self, ncode: int, wparam: int, lparam: int) -> int:
        kb = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents

        # Skip only our own injected events (keeps Barrier / Synergy / RDP / Win+V working)
        if kb.dwExtraInfo == CHAT_RELAY_EXTRA_INFO:
            return self.win.call_next_hook(ncode, wparam, lparam)

        vk = int(kb.vkCode)
        is_down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
        is_up = wparam in (WM_KEYUP, WM_SYSKEYUP)

        # Cleanly swallow paired key-up for keys whose key-down we consumed
        if is_up:
            if vk == VK_RETURN:
                self._return_is_down = False
            if vk == VK_V and self._v_swallowed_down:
                self._v_swallowed_down = False
                return 1
            if vk == VK_ESCAPE and self._esc_swallowed_down:
                self._esc_swallowed_down = False
                return 1
            if vk == self._manual_vk and self._manual_swallowed_down:
                self._manual_swallowed_down = False
                return 1
            return self.win.call_next_hook(ncode, wparam, lparam)

        if not is_down:
            return self.win.call_next_hook(ncode, wparam, lparam)

        now = time.monotonic()
        self._clear_stale_hook_guards(now)

        # Swallow auto-repeat keydowns while a consumed trigger key is still physically held
        if (
            (vk == VK_V and self._v_swallowed_down)
            or (vk == VK_ESCAPE and self._esc_swallowed_down)
            or (vk == self._manual_vk and self._manual_swallowed_down)
        ):
            return 1

        hwnd, profile = self._resolve_foreground()
        if profile is None or not hwnd:
            return self.win.call_next_hook(ncode, wparam, lparam)

        mods = self.win.query_modifiers()

        # 1. Manual split hotkey (default Ctrl+Shift+Return)
        if vk == self._manual_vk and mods == self._manual_mods and not self._paste_in_flight:
            if not self.win.post_message(self.hwnd, WM_APP_MANUAL_SPLIT, 0, 0):
                return self.win.call_next_hook(ncode, wparam, lparam)
            self._manual_swallowed_down = True
            self._manual_swallowed_at = now
            self._pending_manual_hwnd = hwnd
            self._pending_manual_profile = profile
            return 1

        # 2. Escape cancels active relay queue without closing WeChat/QQ window
        if (
            vk == VK_ESCAPE
            and mods == 0
            and self.state.is_active
            and hwnd == self.state.queue_window_id
        ):
            if not self.win.post_message(self.hwnd, WM_APP_CANCEL, 0, 0):
                return self.win.call_next_hook(ncode, wparam, lparam)
            self._esc_swallowed_down = True
            self._esc_swallowed_at = now
            return 1

        # 3. Ctrl+V interception: always inspect clipboard asynchronously on the message
        # loop thread so the hook never stalls on OpenClipboard/split_text or misses updates.
        if vk == VK_V and mods == MOD_CTRL and not self._paste_in_flight:
            if not self.win.post_message(self.hwnd, WM_APP_PASTE_INITIAL, 0, 0):
                return self.win.call_next_hook(ncode, wparam, lparam)
            self._v_swallowed_down = True
            self._v_swallowed_at = now
            self._set_paste_in_flight(True)
            self._pending_paste_request = (hwnd, profile)
            return 1

        # 4. Passive observation of Send key (Enter or Ctrl+Enter) when relay is active
        if vk == VK_RETURN:
            if self._return_is_down:
                # Ignore key-repeat while Enter is held
                return self.win.call_next_hook(ncode, wparam, lparam)
            self._return_is_down = True
            self._return_down_at = now

            expected_mods = MOD_CTRL if self.config.send_key == "ctrl+enter" else 0
            if self.state.is_active:
                if (
                    mods == expected_mods
                    and not self._paste_in_flight
                    and hwnd == self.state.queue_window_id
                ):
                    self._pending_send_hwnd = hwnd
                    self.win.post_message(self.hwnd, WM_APP_SEND_KEY, 0, 0)
                else:
                    LOG.info(
                        "Return ignored during active relay: mods=%d expected=%d in_flight=%s hwnd=%s queue_hwnd=%s",
                        mods,
                        expected_mods,
                        self._paste_in_flight,
                        hwnd,
                        self.state.queue_window_id,
                    )
            return self.win.call_next_hook(ncode, wparam, lparam)

        return self.win.call_next_hook(ncode, wparam, lparam)

    # ------------------------------------------------------------------
    # Async message-loop handlers (safe for clipboard reads/writes & SendInput)
    # ------------------------------------------------------------------

    def _handle_paste_initial(self) -> None:
        req = self._pending_paste_request
        self._pending_paste_request = None
        if req is None:
            self._set_paste_in_flight(False)
            return

        target_hwnd, profile = req
        if not self.win.is_window(target_hwnd):
            self._set_paste_in_flight(False)
            return

        # During Win+V popup dismissal, foreground can briefly bounce away from the target
        # chat window. Wait briefly for focus to settle instead of silently dropping paste.
        if self.win.get_foreground_window() != target_hwnd:
            deadline = time.monotonic() + 0.25
            tid = self._schedule_once(
                20,
                lambda: self._poll_paste_focus(target_hwnd, profile, deadline),
            )
            if not tid:
                self._set_paste_in_flight(False)
            return

        self._execute_paste_initial(target_hwnd, profile)

    def _poll_paste_focus(self, target_hwnd: int, profile: AppProfile, deadline: float) -> None:
        if not self.win.is_window(target_hwnd):
            self._set_paste_in_flight(False)
            return
        fg = self.win.get_foreground_window()
        if fg == target_hwnd:
            self._execute_paste_initial(target_hwnd, profile)
            return
        if time.monotonic() >= deadline:
            LOG.info(
                "Paste aborted: foreground stayed on hwnd=%s instead of target=%s",
                fg,
                target_hwnd,
            )
            self._set_paste_in_flight(False)
            return
        tid = self._schedule_once(
            20,
            lambda: self._poll_paste_focus(target_hwnd, profile, deadline),
        )
        if not tid:
            self._set_paste_in_flight(False)

    def _execute_paste_initial(self, target_hwnd: int, profile: AppProfile) -> None:
        snap = self._read_clipboard_fresh(retries=12, count_external=True)
        if snap is None:
            LOG.info("Paste passthrough: clipboard busy/unreadable (app=%s hwnd=%s)", profile.name, target_hwnd)
            # Clipboard unavailable/locked: pass through Ctrl+V untouched.
            self._wait_vks_release_then(
                (VK_CONTROL, VK_LCONTROL, VK_RCONTROL),
                100,
                lambda: self._paste_into_window(target_hwnd),
            )
            return

        text_len = len(snap.text) if snap.text else 0
        text_bytes = len(snap.text.encode("utf-8")) if snap.text else 0
        action = self.state.handle_paste(
            window_id=target_hwnd,
            profile=profile,
            clip_text=snap.text,
            has_media=snap.has_media,
            clip_gen=self._external_clip_gen,
            now=time.monotonic(),
        )

        if action.type != ActionType.PASTE_CHUNK or action.text is None:
            LOG.info(
                "Paste passthrough: app=%s hwnd=%s has_media=%s chars=%d bytes=%d",
                profile.name,
                target_hwnd,
                snap.has_media,
                text_len,
                text_bytes,
            )
            # Short text, image, file, or empty clipboard: re-send Ctrl+V without touching clipboard.
            self._wait_vks_release_then(
                (VK_CONTROL, VK_LCONTROL, VK_RCONTROL),
                80,
                lambda: self._paste_into_window(target_hwnd),
            )
            return

        LOG.info(
            "Paste split started: app=%s hwnd=%s chars=%d bytes=%d chunks=%d",
            profile.name,
            target_hwnd,
            text_len,
            text_bytes,
            action.total,
        )
        self._last_relay_size_bytes = text_bytes
        if not self._set_clipboard_internal(action.text, normalize_crlf=True):
            LOG.warning("Paste aborted: failed writing chunk 1 to clipboard")
            self._abort_initial_paste(target_hwnd)
            self._set_paste_in_flight(False)
            return

        self._arm_expiry_timer()
        self._update_tray_and_status()
        self._notify(
            f"长消息已切分 ({action.index}/{action.total})",
            "按回车发送当前段，Esc 取消",
        )
        self._wait_vks_release_then(
            (VK_CONTROL, VK_LCONTROL, VK_RCONTROL),
            120,
            lambda: self._paste_into_window(
                target_hwnd,
                on_abort=lambda: self._abort_initial_paste(target_hwnd),
            ),
        )

    def _abort_initial_paste(self, target_hwnd: int) -> None:
        self._sync_external_clip_gen()
        if self.state.is_active and self.state.queue_window_id == target_hwnd:
            self._disarm_expiry_timer()
            action = self.state.handle_cancel(self._external_clip_gen)
            if action.type == ActionType.CANCELLED and action.restore_clipboard is not None:
                expected_gen = self._external_clip_gen
                self._schedule_once(
                    80,
                    lambda txt=action.restore_clipboard, g=expected_gen: self._maybe_restore_clipboard(txt, g),
                )
        self._update_tray_and_status()
        self._reclaim_memory()

    def _handle_send_key_async(self) -> None:
        target_hwnd = self._pending_send_hwnd
        self._pending_send_hwnd = 0
        if not target_hwnd or self._paste_in_flight or not self.state.is_active:
            return

        self._sync_external_clip_gen()
        action = self.state.handle_send_key(
            window_id=target_hwnd,
            now=time.monotonic(),
            current_clip_gen=self._external_clip_gen,
        )

        if action.type == ActionType.IGNORE:
            return

        if action.type == ActionType.EXPIRED:
            self._disarm_expiry_timer()
            self._update_tray_and_status()
            self._notify("长消息接力已超时清空")
            self._reclaim_memory(force=True)
            return

        if action.type == ActionType.COMPLETED:
            LOG.info("Relay completed (%d/%d) restore=%s", action.total, action.total, action.restore_clipboard is not None)
            self._disarm_expiry_timer()
            self._update_tray_and_status()
            if action.restore_clipboard is not None:
                expected_gen = self._external_clip_gen
                tid = self._schedule_once(
                    120,
                    lambda txt=action.restore_clipboard, g=expected_gen: self._maybe_restore_clipboard(txt, g),
                )
                if not tid:
                    self._maybe_restore_clipboard(action.restore_clipboard, expected_gen)
            else:
                self._reclaim_memory()
            self._notify(f"已全部发送 ({action.total}/{action.total})")
            return

        if action.type == ActionType.RELAY_NEXT and action.text is not None:
            LOG.info("Relay advancing to chunk %d/%d (hwnd=%s)", action.index, action.total, target_hwnd)
            self._set_paste_in_flight(True)
            self._arm_expiry_timer()
            self._update_tray_and_status()
            tid = self._schedule_once(
                self.config.relay_delay_ms,
                lambda: self._deliver_relay_chunk(target_hwnd, action),
            )
            if not tid:
                self._deliver_relay_chunk(target_hwnd, action)

    def _deliver_relay_chunk(self, target_hwnd: int, action: RelayAction) -> None:
        if self.win.get_foreground_window() != target_hwnd or not self.win.is_window(target_hwnd):
            LOG.info("Relay chunk %d/%d deferred: focus left hwnd=%s", action.index, action.total, target_hwnd)
            self._abort_relay_chunk(target_hwnd, action.text)
            self._set_paste_in_flight(False)
            return

        assert action.text is not None
        if not self._set_clipboard_internal(action.text, normalize_crlf=True):
            LOG.warning("Relay chunk %d/%d failed setting clipboard", action.index, action.total)
            self._abort_relay_chunk(target_hwnd, action.text)
            self._set_paste_in_flight(False)
            return

        suffix = "最后一段，按回车发送" if action.is_last else "按回车继续，Esc 取消"
        self._notify(f"第 {action.index}/{action.total} 段已填入", suffix)
        self._paste_into_window(
            target_hwnd,
            on_abort=lambda: self._abort_relay_chunk(target_hwnd, action.text),
        )

    def _abort_relay_chunk(self, target_hwnd: int, chunk: str | None) -> None:
        if not self.win.is_window(target_hwnd):
            self._cancel_dead_queue_window()
            return
        if chunk:
            self.state.requeue_front(chunk)
        self._update_tray_and_status()

    def _handle_cancel_async(self) -> None:
        self._sync_external_clip_gen()
        self._disarm_expiry_timer()
        action = self.state.handle_cancel(self._external_clip_gen)
        self._update_tray_and_status()
        if action.type == ActionType.CANCELLED:
            if action.restore_clipboard is not None:
                expected_gen = self._external_clip_gen
                tid = self._schedule_once(
                    80,
                    lambda txt=action.restore_clipboard, g=expected_gen: self._maybe_restore_clipboard(txt, g),
                )
                if not tid:
                    self._maybe_restore_clipboard(action.restore_clipboard, expected_gen)
            else:
                self._reclaim_memory()
            self._notify("已取消长消息分段", f"停在第 {action.index}/{action.total} 段")

    # ------------------------------------------------------------------
    # Manual split fallback (Ctrl+Shift+Return)
    # ------------------------------------------------------------------

    def _handle_manual_split_async(self) -> None:
        target_hwnd = self._pending_manual_hwnd
        profile = self._pending_manual_profile
        self._pending_manual_hwnd = 0
        self._pending_manual_profile = None

        if not target_hwnd or profile is None or self._paste_in_flight:
            return

        prior_snap = self._read_clipboard_fresh(retries=6, count_external=False)
        prior_text = (
            prior_snap.text
            if (prior_snap is not None and not prior_snap.has_media and prior_snap.text)
            else None
        )
        seq_before = self.win.get_clipboard_seq()

        self._set_paste_in_flight(True)
        wait_vks = (self._manual_vk, VK_LSHIFT, VK_RSHIFT, VK_LCONTROL, VK_RCONTROL)
        self._wait_vks_release_then(
            wait_vks,
            450,
            lambda: self._capture_input_via_cut(target_hwnd, profile, prior_text, seq_before),
        )

    def _capture_input_via_cut(
        self,
        target_hwnd: int,
        profile: AppProfile,
        prior_text: str | None,
        seq_before: int,
    ) -> None:
        if self.win.get_foreground_window() != target_hwnd:
            self._set_paste_in_flight(False)
            return
        self.win.send_key_combo(MOD_CTRL, VK_A)
        tid = self._schedule_once(
            40,
            lambda: self._send_cut_and_poll(target_hwnd, profile, prior_text, seq_before),
        )
        if not tid:
            self._set_paste_in_flight(False)

    def _send_cut_and_poll(
        self,
        target_hwnd: int,
        profile: AppProfile,
        prior_text: str | None,
        seq_before: int,
    ) -> None:
        if self.win.get_foreground_window() != target_hwnd:
            self._set_paste_in_flight(False)
            return
        self.win.send_key_combo(MOD_CTRL, VK_X)
        deadline = time.monotonic() + 0.35
        tid = self._schedule_once(
            25,
            lambda: self._poll_cut_result(target_hwnd, profile, prior_text, seq_before, deadline),
        )
        if not tid:
            self._set_paste_in_flight(False)

    def _poll_cut_result(
        self,
        target_hwnd: int,
        profile: AppProfile,
        prior_text: str | None,
        seq_before: int,
        deadline: float,
    ) -> None:
        if self.win.get_foreground_window() != target_hwnd:
            self._set_paste_in_flight(False)
            return
        if self.win.get_clipboard_seq() != seq_before:
            cut_snap = self._read_clipboard_fresh(retries=6, count_external=True)
            input_text = (
                cut_snap.text
                if (cut_snap is not None and not cut_snap.has_media)
                else None
            )
            self._process_manual_split_text(target_hwnd, profile, input_text, prior_text)
            return
        if time.monotonic() >= deadline:
            self._set_paste_in_flight(False)
            return
        tid = self._schedule_once(
            20,
            lambda: self._poll_cut_result(target_hwnd, profile, prior_text, seq_before, deadline),
        )
        if not tid:
            self._set_paste_in_flight(False)

    def _process_manual_split_text(
        self,
        target_hwnd: int,
        profile: AppProfile,
        input_text: str | None,
        prior_text: str | None,
    ) -> None:
        if not input_text:
            if prior_text is not None:
                expected_gen = self._external_clip_gen
                self._schedule_once(
                    100,
                    lambda: self._maybe_restore_clipboard(prior_text, expected_gen),
                )
            self._set_paste_in_flight(False)
            return

        if self.win.get_foreground_window() != target_hwnd:
            self._set_paste_in_flight(False)
            return

        action = self.state.handle_manual_split(
            window_id=target_hwnd,
            profile=profile,
            input_text=input_text,
            clip_gen=self._external_clip_gen,
            now=time.monotonic(),
            saved_clipboard=prior_text,
        )

        if action.type == ActionType.NO_SPLIT:
            restore_gen = self._external_clip_gen
            self._set_clipboard_internal(input_text, normalize_crlf=False)
            self._paste_into_window(
                target_hwnd,
                on_done=(
                    (lambda: self._schedule_once(140, lambda: self._maybe_restore_clipboard(prior_text, restore_gen)))
                    if prior_text is not None
                    else None
                ),
            )
            return

        assert action.text is not None and action.next_text is not None
        self._last_relay_size_bytes = len(input_text.encode("utf-8"))
        self._arm_expiry_timer()
        self._update_tray_and_status()
        if not self._set_clipboard_internal(action.text, normalize_crlf=True):
            self._abort_manual_split(target_hwnd, action)
            self._set_paste_in_flight(False)
            return

        self._paste_into_window(
            target_hwnd,
            clear_in_flight=False,
            on_done=lambda: self._send_first_and_fill_second(target_hwnd, action),
            on_abort=lambda: self._abort_manual_split(target_hwnd, action),
        )

    def _abort_manual_split(self, target_hwnd: int, action: RelayAction) -> None:
        if not self.win.is_window(target_hwnd):
            self._cancel_dead_queue_window()
            return
        if action.next_text:
            self.state.requeue_front(action.next_text)
        if action.text:
            self.state.requeue_front(action.text)
        self._update_tray_and_status()

    def _send_first_and_fill_second(self, target_hwnd: int, action: RelayAction) -> None:
        tid = self._schedule_once(
            70,
            lambda: self._do_send_first_chunk(target_hwnd, action),
        )
        if not tid:
            self._do_send_first_chunk(target_hwnd, action)

    def _do_send_first_chunk(self, target_hwnd: int, action: RelayAction) -> None:
        if self.win.get_foreground_window() != target_hwnd or not self.win.is_window(target_hwnd):
            self._abort_relay_chunk(target_hwnd, action.next_text)
            self._set_paste_in_flight(False)
            return

        send_mods = MOD_CTRL if self.config.send_key == "ctrl+enter" else 0
        self.win.send_key_combo(send_mods, VK_RETURN)
        tid = self._schedule_once(
            self.config.relay_delay_ms,
            lambda: self._fill_second_chunk(target_hwnd, action),
        )
        if not tid:
            self._fill_second_chunk(target_hwnd, action)

    def _fill_second_chunk(self, target_hwnd: int, action: RelayAction) -> None:
        if self.win.get_foreground_window() != target_hwnd or not self.win.is_window(target_hwnd):
            self._abort_relay_chunk(target_hwnd, action.next_text)
            self._set_paste_in_flight(False)
            return

        assert action.next_text is not None
        if not self._set_clipboard_internal(action.next_text, normalize_crlf=True):
            self._abort_relay_chunk(target_hwnd, action.next_text)
            self._set_paste_in_flight(False)
            return

        suffix = "最后一段，按回车发送" if action.is_last else "按回车发送下一段，Esc 取消"
        self._notify(f"已发送第 1/{action.total} 段，填入第 2/{action.total} 段", suffix)
        self._paste_into_window(
            target_hwnd,
            on_abort=lambda: self._abort_relay_chunk(target_hwnd, action.next_text),
        )

    # ------------------------------------------------------------------
    # Key-release waiter & safe synthetic Ctrl+V (cycle-free)
    # ------------------------------------------------------------------

    def _wait_vks_release_then(
        self,
        vks: tuple[int, ...],
        max_ms: int,
        callback: Callable[[], None],
    ) -> None:
        if not vks or not self.win.is_any_vk_down(vks):
            callback()
            return

        deadline = time.monotonic() + (max_ms / 1000.0)
        tid = self._schedule_once(15, lambda: self._poll_vks_release(vks, deadline, callback))
        if not tid:
            callback()

    def _poll_vks_release(
        self,
        vks: tuple[int, ...],
        deadline: float,
        callback: Callable[[], None],
    ) -> None:
        if not self.win.is_any_vk_down(vks) or time.monotonic() >= deadline:
            callback()
            return
        tid = self._schedule_once(15, lambda: self._poll_vks_release(vks, deadline, callback))
        if not tid:
            callback()

    def _paste_into_window(
        self,
        target_hwnd: int,
        *,
        clear_in_flight: bool = True,
        on_done: Callable[[], None] | None = None,
        on_abort: Callable[[], None] | None = None,
    ) -> None:
        if self.win.get_foreground_window() != target_hwnd or not self.win.is_window(target_hwnd):
            self._set_paste_in_flight(False)
            if on_abort is not None:
                on_abort()
            return

        sent = self.win.send_key_combo(MOD_CTRL, VK_V)
        if not sent:
            LOG.warning(
                "SendInput Ctrl+V returned incomplete count for hwnd=%s (target may be elevated)",
                target_hwnd,
            )

        tid = self._schedule_once(
            45,
            lambda: self._finish_paste(clear_in_flight, on_done),
        )
        if not tid:
            self._finish_paste(clear_in_flight, on_done)

    def _finish_paste(
        self,
        clear_in_flight: bool,
        on_done: Callable[[], None] | None,
    ) -> None:
        if clear_in_flight:
            self._set_paste_in_flight(False)
        if on_done is not None:
            on_done()

    # ------------------------------------------------------------------
    # Hidden window WndProc & system tray actions
    # ------------------------------------------------------------------

    def _show_tray_menu(self) -> None:
        autostart_on = is_autostart_enabled()
        status_label = self._tray_tooltip()
        pause_label = "恢复监听" if self.paused else "暂停监听"
        items = [
            (0, status_label, MF_STRING | MF_GRAYED),
            (0, "", MF_SEPARATOR),
            (CMD_TOGGLE_PAUSE, pause_label, MF_STRING),
            (CMD_OPEN_CONFIG, "打开配置文件 (config.json)", MF_STRING),
            (CMD_RELOAD_CONFIG, "重新加载配置", MF_STRING),
            (CMD_OPEN_LOG_DIR, "打开日志目录", MF_STRING),
            (
                CMD_TOGGLE_AUTOSTART,
                "开机自动启动",
                MF_STRING | (MF_CHECKED if autostart_on else 0),
            ),
            (0, "", MF_SEPARATOR),
            (CMD_EXIT, "退出 chat-relay", MF_STRING),
        ]
        cmd = self.win.show_popup_menu(self.hwnd, items)
        self._handle_menu_command(cmd)

    def _handle_menu_command(self, cmd: int) -> None:
        if cmd == CMD_TOGGLE_PAUSE:
            self.paused = not self.paused
            if self.paused:
                self._disarm_expiry_timer()
                self._set_paste_in_flight(False)
                self._v_swallowed_down = False
                self._esc_swallowed_down = False
                self._manual_swallowed_down = False
                if self.state.is_active:
                    self.state.clear()
                    self._reclaim_memory(force=True)
            self._update_tray_and_status()
            self._notify("chat-relay 已暂停" if self.paused else "chat-relay 已恢复运行")
        elif cmd == CMD_OPEN_CONFIG:
            try:
                load_config(self.config.config_path, create_if_missing=True)
                os.startfile(str(self.config.config_path))  # type: ignore[attr-defined]
            except Exception as exc:
                LOG.warning("Failed opening config file: %s", exc)
        elif cmd == CMD_OPEN_LOG_DIR:
            try:
                os.startfile(str(win_data_dir()))  # type: ignore[attr-defined]
            except Exception as exc:
                LOG.warning("Failed opening log dir: %s", exc)
        elif cmd == CMD_RELOAD_CONFIG:
            try:
                new_cfg = load_config(self.config.config_path, create_if_missing=True)
                self.config = new_cfg
                self._manual_mods, self._manual_vk = parse_win_hotkey(new_cfg.manual_split_hotkey)
                self.state.queue_timeout_sec = new_cfg.queue_timeout_sec
                self.state.restore_clipboard_enabled = new_cfg.restore_clipboard
                if self.state.is_active:
                    self._arm_expiry_timer()
                self._last_hwnd = 0  # force foreground re-match
                self._update_tray_and_status()
                self._notify("配置已重新加载")
            except Exception as exc:
                self._notify("配置加载失败", str(exc))
        elif cmd == CMD_TOGGLE_AUTOSTART:
            target = not is_autostart_enabled()
            if set_autostart(target):
                self._notify("已开启开机自启动" if target else "已关闭开机自启动")
        elif cmd == CMD_EXIT:
            self.win.post_quit(0)

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if msg == WM_CLIPBOARDUPDATE:
                self._sync_external_clip_gen(count_external=True)
                return 0
            if msg == WM_TIMER:
                self._dispatch_timer(int(wparam))
                return 0
            if msg == WM_APP_PASTE_INITIAL:
                self._handle_paste_initial()
                return 0
            if msg == WM_APP_SEND_KEY:
                self._handle_send_key_async()
                return 0
            if msg == WM_APP_CANCEL:
                self._handle_cancel_async()
                return 0
            if msg == WM_APP_MANUAL_SPLIT:
                self._handle_manual_split_async()
                return 0
            if msg == WM_TRAYICON:
                low_event = int(lparam) & 0xFFFF
                if low_event == WM_RBUTTONUP:
                    self._show_tray_menu()
                elif low_event == WM_LBUTTONDBLCLK:
                    self._handle_menu_command(CMD_OPEN_CONFIG)
                return 0
            if self._wm_taskbar_created and msg == self._wm_taskbar_created:
                if self.enable_tray:
                    self.win.add_tray_icon(self.hwnd, WM_TRAYICON, self._tray_tooltip(), self._icon_path())
                return 0
            if msg in (WM_CLOSE, WM_DESTROY):
                self.win.post_quit(0)
                return 0
        except Exception:
            LOG.exception("Unhandled error in message loop (msg=0x%x)", msg)
            self._set_paste_in_flight(False)
            return 0
        return self.win.def_window_proc(hwnd, msg, wparam, lparam)

    def _icon_path(self) -> Path | None:
        candidates = [
            Path(__file__).resolve().parent / "chat-relay.ico",
            Path(__file__).resolve().parent.parent / "windows" / "chat-relay.ico",
            Path(sys.executable).resolve().parent / "chat-relay.ico",
        ]
        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def run(self) -> None:
        mutex_name = f"Local\\ChatRelayDaemon_{self.instance_name}"
        if not self.win.acquire_mutex(mutex_name):
            raise RuntimeError(f"Another chat-relay instance ({self.instance_name}) is already running")

        try:
            self._wm_taskbar_created = self.win.register_window_message("TaskbarCreated")
            self.hwnd = self.win.create_message_window(
                self._window_class_name,
                "chat-relay",
                self._wndproc,
            )
            self.win.add_clipboard_listener(self.hwnd)
            self._sync_external_clip_gen(count_external=False)
            if self.enable_tray:
                self.win.add_tray_icon(self.hwnd, WM_TRAYICON, self._tray_tooltip(), self._icon_path())
            self.win.install_keyboard_hook(self._on_keyboard_hook)
            self._write_status()
            LOG.info("chat-relay Windows daemon started (instance=%s, pid=%d)", self.instance_name, os.getpid())
            self.win.run_message_loop()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self.win.uninstall_keyboard_hook()
        if self.enable_tray:
            self.win.remove_tray_icon()
        if self.hwnd:
            self.win.remove_clipboard_listener(self.hwnd)
            self._disarm_expiry_timer()
            for tid in list(self._timers.keys()):
                self.win.kill_timer(self.hwnd, tid)
            self._timers.clear()
            self.win.destroy_window(self.hwnd, self._window_class_name)
            self.hwnd = 0
        self.state.clear()
        if self.status_path.exists():
            try:
                self.status_path.unlink()
            except OSError:
                pass
        self.win.release_mutex()


def _setup_logging(verbose: bool) -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    try:
        log_file = win_data_dir() / "chat-relay.log"
        handlers.append(
            logging.handlers.RotatingFileHandler(
                log_file,
                maxBytes=1_048_576,
                backupCount=2,
                encoding="utf-8",
            )
        )
    except OSError:
        pass
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers or None,
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Silent Windows 11 long-message relay for WeChat/QQ")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--instance-name", default="default", help="Instance name for mutex/status isolation")
    parser.add_argument(
        "--extra-process",
        action="append",
        default=[],
        help="Additional target process rule: Process.exe:max_chars:max_bytes",
    )
    parser.add_argument(
        "--extra-class",
        action="append",
        default=[],
        help="Additional target window class rule: ClassName:max_chars:max_bytes",
    )
    parser.add_argument("--no-notify", action="store_true", help="Disable tray balloon notifications")
    parser.add_argument("--no-tray", action="store_true", help="Run without system tray icon")
    parser.add_argument("--relay-delay-ms", type=int, default=None, help="Override relay paste delay (ms)")
    parser.add_argument("--install-autostart", action="store_true", help="Register HKCU Run autostart and exit")
    parser.add_argument("--uninstall-autostart", action="store_true", help="Remove HKCU Run autostart and exit")
    parser.add_argument("--status", action="store_true", help="Print current runtime status JSON and exit")
    parser.add_argument("--test-split", metavar="APP", default=None, help="Read stdin and preview split for APP")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose logging")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])

    if args.install_autostart:
        ok = set_autostart(True)
        print("Autostart enabled." if ok else "Failed enabling autostart.")
        return 0 if ok else 1

    if args.uninstall_autostart:
        ok = set_autostart(False)
        print("Autostart disabled." if ok else "Failed disabling autostart.")
        return 0 if ok else 1

    config = load_config(
        args.config,
        create_if_missing=(args.config is None),
        extra_classes=args.extra_class,
        extra_processes=args.extra_process,
        no_notify=args.no_notify,
        relay_delay_ms_override=args.relay_delay_ms,
    )

    if args.status:
        st_path = win_status_path(args.instance_name)
        if st_path.exists():
            raw = st_path.read_text(encoding="utf-8")
            try:
                data = json.loads(raw)
                pid = int(data.get("pid", 0))
            except Exception:
                pid = 0
            alive = False
            if pid > 0:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                hproc = k32.OpenProcess(0x1000, False, pid)
                if hproc:
                    try:
                        code = ctypes.c_uint32(0)
                        if k32.GetExitCodeProcess(hproc, ctypes.byref(code)):
                            alive = code.value == 259  # STILL_ACTIVE
                    finally:
                        k32.CloseHandle(hproc)
            if alive:
                print(raw)
            else:
                print(f"Not running (stale status file for exited pid={pid} at {st_path})")
        else:
            print(f"Not running (no status file at {st_path})")
        return 0

    if args.test_split:
        profile = next((p for p in config.apps if p.name == args.test_split), None)
        max_chars = profile.max_chars if profile else 1800
        max_bytes = profile.max_bytes if profile else 4000
        text = sys.stdin.read()
        chunks = split_text(text, max_chars=max_chars, max_bytes=max_bytes)
        print(f"limits: max_chars={max_chars}, max_bytes={max_bytes} -> {len(chunks)} chunk(s)")
        for idx, chunk in enumerate(chunks, 1):
            print(f"--- chunk {idx}/{len(chunks)} (chars={len(chunk)}, bytes={len(chunk.encode('utf-8'))}) ---")
            print(chunk)
        return 0

    _setup_logging(args.verbose)
    daemon = WinChatRelayDaemon(
        config,
        instance_name=args.instance_name,
        enable_tray=(not args.no_tray),
    )
    try:
        daemon.run()
    except RuntimeError as exc:
        LOG.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
