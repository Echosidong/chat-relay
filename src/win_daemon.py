#!/usr/bin/env python3
"""Windows 10/11 silent long-message relay daemon + system tray for WeChat/QQ."""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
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

        # Clipboard cache
        self._clip_text: str | None = None
        self._clip_has_media: bool = False
        self._cached_clip_seq: int = -1
        self._internal_clip_seq: int = -1
        self._external_clip_gen: int = 0

        # Hotkey & re-entrancy guards
        self._manual_mods, self._manual_vk = parse_win_hotkey(config.manual_split_hotkey)
        self._paste_in_flight: bool = False
        self._return_is_down: bool = False
        self._v_swallowed_down: bool = False
        self._esc_swallowed_down: bool = False
        self._manual_swallowed_down: bool = False
        self._pending_initial_paste: tuple[int, RelayAction] | None = None
        self._pending_manual_hwnd: int = 0
        self._pending_manual_profile: AppProfile | None = None
        self._pending_send_hwnd: int = 0

        # One-shot timer registry: timer_id -> callback
        self._next_timer_id: int = 100
        self._timers: dict[int, Callable[[], None]] = {}

    def _schedule_once(self, delay_ms: int, callback: Callable[[], None]) -> int:
        tid = self._next_timer_id
        self._next_timer_id += 1
        self._timers[tid] = callback
        if self.hwnd:
            self.win.set_timer(self.hwnd, tid, delay_ms)
        return tid

    def _dispatch_timer(self, tid: int) -> None:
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
        action = self.state.handle_cancel(self._external_clip_gen)
        if action.type == ActionType.CANCELLED and action.restore_clipboard is not None:
            expected_gen = self._external_clip_gen
            self._schedule_once(
                80,
                lambda txt=action.restore_clipboard, g=expected_gen: self._maybe_restore_clipboard(txt, g),
            )
        self._update_tray_and_status()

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
    # Clipboard synchronization
    # ------------------------------------------------------------------

    def _refresh_clipboard_cache(self, *, retries: int = 6, count_external: bool = True) -> None:
        cur_seq = self.win.get_clipboard_seq()
        if cur_seq == self._internal_clip_seq:
            self._cached_clip_seq = cur_seq
            return

        snap = self.win.read_clipboard_snapshot(self.hwnd, retries=retries)
        if snap is None:
            return

        changed = snap.seq != self._cached_clip_seq
        self._cached_clip_seq = snap.seq
        self._clip_text = snap.text
        self._clip_has_media = snap.has_media
        if count_external and changed:
            self._external_clip_gen += 1

    def _set_clipboard_internal(self, text: str, *, normalize_crlf: bool = True) -> bool:
        seq = self.win.set_clipboard_text(self.hwnd, text, normalize_crlf=normalize_crlf)
        if seq is None:
            return False
        self._internal_clip_seq = seq
        self._cached_clip_seq = seq
        self._clip_text = text
        self._clip_has_media = False
        return True

    def _maybe_restore_clipboard(self, text: str, expected_gen: int) -> None:
        if self._external_clip_gen == expected_gen and not self.state.is_active:
            # Preserve original line endings on restore
            self._set_clipboard_internal(text, normalize_crlf=False)

    # ------------------------------------------------------------------
    # Fast low-level keyboard hook (< 1ms, never sleeps or calls SendInput)
    # ------------------------------------------------------------------

    def _on_keyboard_hook(self, ncode: int, wparam: int, lparam: int) -> int:
        if ncode != HC_ACTION or self.paused:
            return self.win.call_next_hook(ncode, wparam, lparam)

        kb = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents

        # Skip only our own injected events (keeps Barrier / Synergy / RDP working)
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
            self._manual_swallowed_down = True
            self._pending_manual_hwnd = hwnd
            self._pending_manual_profile = profile
            self.win.post_message(self.hwnd, WM_APP_MANUAL_SPLIT, 0, 0)
            return 1

        # 2. Escape cancels active relay queue without closing WeChat/QQ window
        if (
            vk == VK_ESCAPE
            and mods == 0
            and self.state.is_active
            and hwnd == self.state.queue_window_id
        ):
            self._esc_swallowed_down = True
            self.win.post_message(self.hwnd, WM_APP_CANCEL, 0, 0)
            return 1

        # 3. Ctrl+V interception (pass through if short/media/busy)
        if vk == VK_V and mods == MOD_CTRL and not self._paste_in_flight:
            if self.win.get_clipboard_seq() != self._cached_clip_seq:
                # Non-blocking single attempt so hook never stalls
                self._refresh_clipboard_cache(retries=1, count_external=True)

            action = self.state.handle_paste(
                window_id=hwnd,
                profile=profile,
                clip_text=self._clip_text,
                has_media=self._clip_has_media,
                clip_gen=self._external_clip_gen,
                now=time.monotonic(),
            )
            if action.type == ActionType.PASTE_CHUNK and action.text is not None:
                self._v_swallowed_down = True
                self._paste_in_flight = True
                self._pending_initial_paste = (hwnd, action)
                self.win.post_message(self.hwnd, WM_APP_PASTE_INITIAL, 0, 0)
                return 1
            return self.win.call_next_hook(ncode, wparam, lparam)

        # 4. Passive observation of Send key (Enter or Ctrl+Enter) when relay is active
        if vk == VK_RETURN:
            if self._return_is_down:
                # Ignore key-repeat while Enter is held
                return self.win.call_next_hook(ncode, wparam, lparam)
            self._return_is_down = True

            expected_mods = MOD_CTRL if self.config.send_key == "ctrl+enter" else 0
            if (
                mods == expected_mods
                and self.state.is_active
                and not self._paste_in_flight
                and hwnd == self.state.queue_window_id
            ):
                self._pending_send_hwnd = hwnd
                self.win.post_message(self.hwnd, WM_APP_SEND_KEY, 0, 0)
            return self.win.call_next_hook(ncode, wparam, lparam)

        return self.win.call_next_hook(ncode, wparam, lparam)

    # ------------------------------------------------------------------
    # Async message-loop handlers (safe for clipboard writes & SendInput)
    # ------------------------------------------------------------------

    def _handle_paste_initial(self) -> None:
        item = self._pending_initial_paste
        self._pending_initial_paste = None
        if item is None:
            self._paste_in_flight = False
            return

        target_hwnd, action = item
        if action.text is None:
            self._paste_in_flight = False
            return

        if not self._set_clipboard_internal(action.text, normalize_crlf=True):
            self._abort_initial_paste(target_hwnd)
            self._paste_in_flight = False
            return

        self._update_tray_and_status()
        self._notify(
            f"长消息已切分 ({action.index}/{action.total})",
            "按回车发送当前段，Esc 取消",
        )
        self._wait_vks_release_then(
            (VK_V,),
            250,
            lambda: self._paste_into_window(
                target_hwnd,
                on_abort=lambda: self._abort_initial_paste(target_hwnd),
            ),
        )

    def _abort_initial_paste(self, target_hwnd: int) -> None:
        if self.state.is_active and self.state.queue_window_id == target_hwnd:
            action = self.state.handle_cancel(self._external_clip_gen)
            if action.type == ActionType.CANCELLED and action.restore_clipboard is not None:
                expected_gen = self._external_clip_gen
                self._schedule_once(
                    80,
                    lambda txt=action.restore_clipboard, g=expected_gen: self._maybe_restore_clipboard(txt, g),
                )
        self._update_tray_and_status()

    def _handle_send_key_async(self) -> None:
        target_hwnd = self._pending_send_hwnd
        self._pending_send_hwnd = 0
        if not target_hwnd or self._paste_in_flight or not self.state.is_active:
            return

        action = self.state.handle_send_key(
            window_id=target_hwnd,
            now=time.monotonic(),
            current_clip_gen=self._external_clip_gen,
        )

        if action.type == ActionType.IGNORE:
            return

        if action.type == ActionType.EXPIRED:
            self._update_tray_and_status()
            self._notify("长消息接力已超时清空")
            return

        if action.type == ActionType.COMPLETED:
            self._update_tray_and_status()
            if action.restore_clipboard is not None:
                expected_gen = self._external_clip_gen
                self._schedule_once(
                    120,
                    lambda txt=action.restore_clipboard, g=expected_gen: self._maybe_restore_clipboard(txt, g),
                )
            self._notify(f"已全部发送 ({action.total}/{action.total})")
            return

        if action.type == ActionType.RELAY_NEXT and action.text is not None:
            self._paste_in_flight = True
            self._update_tray_and_status()
            self._schedule_once(
                self.config.relay_delay_ms,
                lambda: self._deliver_relay_chunk(target_hwnd, action),
            )

    def _deliver_relay_chunk(self, target_hwnd: int, action: RelayAction) -> None:
        if self.win.get_foreground_window() != target_hwnd or not self.win.is_window(target_hwnd):
            self._abort_relay_chunk(target_hwnd, action.text)
            self._paste_in_flight = False
            return

        assert action.text is not None
        if not self._set_clipboard_internal(action.text, normalize_crlf=True):
            self._abort_relay_chunk(target_hwnd, action.text)
            self._paste_in_flight = False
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
        action = self.state.handle_cancel(self._external_clip_gen)
        self._update_tray_and_status()
        if action.type == ActionType.CANCELLED:
            if action.restore_clipboard is not None:
                expected_gen = self._external_clip_gen
                self._schedule_once(
                    80,
                    lambda txt=action.restore_clipboard, g=expected_gen: self._maybe_restore_clipboard(txt, g),
                )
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

        self._refresh_clipboard_cache(retries=3, count_external=False)
        prior_text = self._clip_text if (not self._clip_has_media and self._clip_text) else None
        seq_before = self.win.get_clipboard_seq()

        self._paste_in_flight = True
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
            self._paste_in_flight = False
            return
        self.win.send_key_combo(MOD_CTRL, VK_A)
        self._schedule_once(
            40,
            lambda: self._send_cut_and_poll(target_hwnd, profile, prior_text, seq_before),
        )

    def _send_cut_and_poll(
        self,
        target_hwnd: int,
        profile: AppProfile,
        prior_text: str | None,
        seq_before: int,
    ) -> None:
        if self.win.get_foreground_window() != target_hwnd:
            self._paste_in_flight = False
            return
        self.win.send_key_combo(MOD_CTRL, VK_X)
        deadline = time.monotonic() + 0.35

        def _poll() -> None:
            if self.win.get_foreground_window() != target_hwnd:
                self._paste_in_flight = False
                return
            if self.win.get_clipboard_seq() != seq_before:
                self._refresh_clipboard_cache(retries=4, count_external=True)
                input_text = self._clip_text if not self._clip_has_media else None
                self._process_manual_split_text(target_hwnd, profile, input_text, prior_text)
                return
            if time.monotonic() >= deadline:
                self._paste_in_flight = False
                return
            self._schedule_once(20, _poll)

        self._schedule_once(25, _poll)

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
            self._paste_in_flight = False
            return

        if self.win.get_foreground_window() != target_hwnd:
            self._paste_in_flight = False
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
        self._update_tray_and_status()
        if not self._set_clipboard_internal(action.text, normalize_crlf=True):
            self._abort_manual_split(target_hwnd, action)
            self._paste_in_flight = False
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
        def _do_send() -> None:
            if self.win.get_foreground_window() != target_hwnd or not self.win.is_window(target_hwnd):
                self._abort_relay_chunk(target_hwnd, action.next_text)
                self._paste_in_flight = False
                return

            send_mods = MOD_CTRL if self.config.send_key == "ctrl+enter" else 0
            self.win.send_key_combo(send_mods, VK_RETURN)
            self._schedule_once(
                self.config.relay_delay_ms,
                lambda: self._fill_second_chunk(target_hwnd, action),
            )

        self._schedule_once(70, _do_send)

    def _fill_second_chunk(self, target_hwnd: int, action: RelayAction) -> None:
        if self.win.get_foreground_window() != target_hwnd or not self.win.is_window(target_hwnd):
            self._abort_relay_chunk(target_hwnd, action.next_text)
            self._paste_in_flight = False
            return

        assert action.next_text is not None
        if not self._set_clipboard_internal(action.next_text, normalize_crlf=True):
            self._abort_relay_chunk(target_hwnd, action.next_text)
            self._paste_in_flight = False
            return

        suffix = "最后一段，按回车发送" if action.is_last else "按回车发送下一段，Esc 取消"
        self._notify(f"已发送第 1/{action.total} 段，填入第 2/{action.total} 段", suffix)
        self._paste_into_window(
            target_hwnd,
            on_abort=lambda: self._abort_relay_chunk(target_hwnd, action.next_text),
        )

    # ------------------------------------------------------------------
    # Key-release waiter & safe synthetic Ctrl+V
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

        def _poll() -> None:
            if not self.win.is_any_vk_down(vks) or time.monotonic() >= deadline:
                callback()
                return
            self._schedule_once(15, _poll)

        self._schedule_once(15, _poll)

    def _paste_into_window(
        self,
        target_hwnd: int,
        *,
        clear_in_flight: bool = True,
        on_done: Callable[[], None] | None = None,
        on_abort: Callable[[], None] | None = None,
    ) -> None:
        if self.win.get_foreground_window() != target_hwnd or not self.win.is_window(target_hwnd):
            self._paste_in_flight = False
            if on_abort is not None:
                on_abort()
            return

        self.win.send_key_combo(MOD_CTRL, VK_V)

        def _finish() -> None:
            if clear_in_flight:
                self._paste_in_flight = False
            if on_done is not None:
                on_done()

        self._schedule_once(45, _finish)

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
            if self.paused and self.state.is_active:
                self.state.clear()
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
        if msg == WM_CLIPBOARDUPDATE:
            self._refresh_clipboard_cache(retries=4, count_external=True)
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
        return self.win.def_window_proc(hwnd, msg, wparam, lparam)

    def _icon_path(self) -> Path | None:
        candidates = [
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
            self._refresh_clipboard_cache(retries=3, count_external=False)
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
            for tid in list(self._timers.keys()):
                self.win.kill_timer(self.hwnd, tid)
            self._timers.clear()
            self.win.destroy_window(self.hwnd, self._window_class_name)
            self.hwnd = 0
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
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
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
            print(st_path.read_text(encoding="utf-8"))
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
