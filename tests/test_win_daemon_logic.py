#!/usr/bin/env python3
"""Cross-platform unit tests for Windows daemon logic & Win32 helpers (runs on Linux & Windows)."""

from __future__ import annotations

import ctypes
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from config import load_config  # noqa: E402
from win32_backend import (  # noqa: E402
    CF_DIB,
    CF_ENHMETAFILE,
    CF_HDROP,
    CF_METAFILEPICT,
    CF_UNICODETEXT,
    CHAT_RELAY_EXTRA_INFO,
    ClipboardSnapshot,
    HC_ACTION,
    INPUT,
    KBDLLHOOKSTRUCT,
    LLKHF_INJECTED,
    MOD_CTRL,
    MOD_SHIFT,
    VK_A,
    VK_ESCAPE,
    VK_RETURN,
    VK_V,
    VK_X,
    WM_CLIPBOARDUPDATE,
    WM_KEYDOWN,
    WM_KEYUP,
    is_chat_rich_format_name,
    is_media_clipboard_formats,
    normalize_for_win_clipboard,
    parse_win_hotkey,
    rich_payload_has_media,
)
from win_daemon import (  # noqa: E402
    CMD_TOGGLE_PAUSE,
    PASTE_IN_FLIGHT_STALE_SEC,
    SWALLOW_STALE_SEC,
    TIMER_ID_QUEUE_EXPIRY,
    WM_APP_CANCEL,
    WM_APP_MANUAL_SPLIT,
    WM_APP_PASTE_INITIAL,
    WM_APP_SEND_KEY,
    WinChatRelayDaemon,
)


class FakeWin32Backend:
    """Deterministic fake Win32Backend for testing WinChatRelayDaemon without Windows OS."""

    def __init__(self) -> None:
        self.foreground_hwnd = 1001
        self.windows: dict[int, tuple[str, str]] = {
            1001: ("weixin.exe", "Qt51514QWindowIcon"),
            2002: ("msedge.exe", "Chrome_WidgetWin_1"),
        }
        self.mods = 0
        self.down_vks: set[int] = set()
        self.clip_seq = 1
        self.clip_text: str | None = ""
        self.clip_has_media = False
        self.posted: list[tuple[int, int, int, int]] = []
        self.sent_combos: list[tuple[int, int]] = []
        self.notifications: list[tuple[str, str]] = []
        self.tooltips: list[str] = []
        self.timers: dict[int, int] = {}
        self.next_hook_calls = 0
        self.set_clipboard_calls: list[tuple[str, bool]] = []
        self.trim_calls = 0

    def get_foreground_window(self) -> int:
        return self.foreground_hwnd

    def is_window(self, hwnd: int) -> bool:
        return hwnd in self.windows

    def get_window_info(self, hwnd: int) -> tuple[str, str]:
        return self.windows.get(hwnd, ("", ""))

    def query_modifiers(self) -> int:
        return self.mods

    def is_any_vk_down(self, vks) -> bool:
        return any(vk in self.down_vks for vk in vks)

    def get_clipboard_seq(self) -> int:
        return self.clip_seq

    def read_clipboard_snapshot(self, hwnd: int, *, retries: int = 12) -> ClipboardSnapshot:
        return ClipboardSnapshot(text=self.clip_text, has_media=self.clip_has_media, seq=self.clip_seq)

    def set_clipboard_text(
        self,
        hwnd: int,
        text: str,
        *,
        normalize_crlf: bool = False,
        exclude_history: bool = True,
        retries: int = 12,
    ) -> int:
        self.clip_seq += 1
        self.clip_text = normalize_for_win_clipboard(text) if normalize_crlf else text
        self.clip_has_media = False
        self.set_clipboard_calls.append((self.clip_text, exclude_history))
        return self.clip_seq

    def trim_working_set(self) -> None:
        self.trim_calls += 1

    def external_copy(self, text: str | None, *, has_media: bool = False) -> None:
        self.clip_seq += 1
        self.clip_text = text
        self.clip_has_media = has_media

    def call_next_hook(self, ncode: int, wparam: int, lparam: int) -> int:
        self.next_hook_calls += 1
        return 0

    def post_message(self, hwnd: int, msg: int, wparam: int = 0, lparam: int = 0) -> bool:
        self.posted.append((hwnd, msg, wparam, lparam))
        return True

    def set_timer(self, hwnd: int, timer_id: int, delay_ms: int) -> int:
        self.timers[timer_id] = delay_ms
        return timer_id

    def kill_timer(self, hwnd: int, timer_id: int) -> None:
        self.timers.pop(timer_id, None)

    def send_key_combo(self, mods_mask: int, vk: int) -> bool:
        self.sent_combos.append((mods_mask, vk))
        return True

    def update_tray_tooltip(self, tooltip: str) -> None:
        self.tooltips.append(tooltip)

    def show_tray_balloon(self, title: str, body: str) -> None:
        self.notifications.append((title, body))


class TestWinHelpersAndDaemonLogic(unittest.TestCase):
    def test_hotkey_parser_and_media_format_classifier(self) -> None:
        self.assertEqual(parse_win_hotkey("ctrl+shift+return"), (MOD_CTRL | MOD_SHIFT, VK_RETURN))
        self.assertEqual(parse_win_hotkey("ctrl+v"), (MOD_CTRL, VK_V))
        with self.assertRaises(ValueError):
            parse_win_hotkey("ctrl+unknownkey")

        # HTML Format, RTF, Word/WPS metafiles, and WeChat/QQ rich text wrappers are NOT blindly media
        self.assertFalse(is_media_clipboard_formats([CF_UNICODETEXT], ["HTML Format", "Rich Text Format"]))
        self.assertFalse(is_media_clipboard_formats([CF_UNICODETEXT, CF_METAFILEPICT, CF_ENHMETAFILE], []))
        self.assertFalse(is_media_clipboard_formats([CF_UNICODETEXT], ["WeChat_RichEdit_Format"]))
        self.assertFalse(is_media_clipboard_formats([CF_UNICODETEXT], ["QQ_Unicode_RichEdit_Format"]))
        self.assertFalse(is_media_clipboard_formats([CF_UNICODETEXT], ["Preferred DropEffect"]))

        # Chat rich-edit inspection distinguishes pure text vs embedded images
        self.assertTrue(is_chat_rich_format_name("QQ_Unicode_RichEdit_Format"))
        self.assertTrue(is_chat_rich_format_name("WeChat_RichEdit_Format"))
        self.assertFalse(is_chat_rich_format_name("HTML Format"))
        qq_pure_text_xml = '<QQRichEditFormat><EditElement type="0"><![CDATA[纯文本长消息]]></EditElement></QQRichEditFormat>'.encode("utf-16-le")
        qq_mixed_img_xml = '<QQRichEditFormat><EditElement type="1" filepath="C:\\pic.png"/></QQRichEditFormat>'.encode("utf-16-le")
        self.assertFalse(rich_payload_has_media(qq_pure_text_xml))
        self.assertTrue(rich_payload_has_media(qq_mixed_img_xml))
        self.assertTrue(rich_payload_has_media(b'<div class="msg"><img src="file:///C:/a.jpg"/></div>'))

        # True images and file drops ARE media
        self.assertTrue(is_media_clipboard_formats([CF_DIB, CF_UNICODETEXT], []))
        self.assertTrue(is_media_clipboard_formats([CF_HDROP], []))
        self.assertTrue(is_media_clipboard_formats([CF_UNICODETEXT], ["PNG"]))
        self.assertTrue(is_media_clipboard_formats([CF_UNICODETEXT], ["FileGroupDescriptorW"]))

        self.assertEqual(normalize_for_win_clipboard("a\nb\r\nc\rd"), "a\r\nb\r\nc\r\nd")

    def test_input_struct_size_on_64bit(self) -> None:
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(INPUT), 40)

    def _make_daemon(self) -> tuple[WinChatRelayDaemon, FakeWin32Backend, tempfile.TemporaryDirectory]:
        td = tempfile.TemporaryDirectory()
        cfg_path = Path(td.name) / "config.json"
        cfg = load_config(
            cfg_path,
            create_if_missing=True,
            extra_processes=["weixin.exe:40:100"],
            relay_delay_ms_override=120,
        )
        # Put small test limit first for weixin.exe
        cfg = cfg.__class__(
            apps=(cfg.apps[-1],),
            send_key=cfg.send_key,
            relay_delay_ms=cfg.relay_delay_ms,
            queue_timeout_sec=cfg.queue_timeout_sec,
            restore_clipboard=cfg.restore_clipboard,
            notify=cfg.notify,
            manual_split_hotkey=cfg.manual_split_hotkey,
            config_path=cfg.config_path,
        )
        fake = FakeWin32Backend()
        daemon = WinChatRelayDaemon(cfg, instance_name="utest", enable_tray=True, backend=fake)
        daemon.hwnd = 9999
        daemon.status_path = Path(td.name) / "status.json"
        return daemon, fake, td

    def _fire_hook(
        self,
        daemon: WinChatRelayDaemon,
        vk: int,
        wparam: int = WM_KEYDOWN,
        *,
        flags: int = 0,
        extra: int = 0,
    ) -> int:
        kb = KBDLLHOOKSTRUCT(vkCode=vk, scanCode=0, flags=flags, time=0, dwExtraInfo=extra)
        return daemon._on_keyboard_hook(HC_ACTION, wparam, ctypes.addressof(kb))

    def _flush_posted_and_timers(self, daemon: WinChatRelayDaemon, fake: FakeWin32Backend) -> None:
        for _ in range(10):
            progressed = False
            while fake.posted:
                _, msg, wp, lp = fake.posted.pop(0)
                daemon._wndproc(daemon.hwnd, msg, wp, lp)
                progressed = True
            one_shot_tids = [tid for tid in list(fake.timers.keys()) if tid != TIMER_ID_QUEUE_EXPIRY]
            if one_shot_tids:
                for tid in one_shot_tids:
                    daemon._dispatch_timer(tid)
                progressed = True
            if not progressed:
                break

    def test_own_injected_ignored_but_barrier_injected_works(self) -> None:
        daemon, fake, td = self._make_daemon()
        try:
            c1 = "A" * 30
            c2 = "B" * 30
            fake.external_copy(f"{c1}\n\n{c2}")
            fake.mods = MOD_CTRL

            # Our own tagged SendInput event MUST pass through untouched
            rc_own = self._fire_hook(daemon, VK_V, flags=LLKHF_INJECTED, extra=CHAT_RELAY_EXTRA_INFO)
            self.assertEqual(rc_own, 0)
            self.assertEqual(fake.posted, [])

            # Barrier/Synergy remote keystroke has LLKHF_INJECTED but different dwExtraInfo -> MUST intercept!
            rc_barrier = self._fire_hook(daemon, VK_V, flags=LLKHF_INJECTED, extra=0)
            self.assertEqual(rc_barrier, 1)
            self.assertEqual([m for _, m, _, _ in fake.posted], [WM_APP_PASTE_INITIAL])

            # Auto-repeat Ctrl+V while key held is swallowed cleanly
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYDOWN), 1)
            # Paired keyup is swallowed cleanly
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYUP), 1)
        finally:
            td.cleanup()

    def test_paste_relay_shift_enter_and_clipboard_restore(self) -> None:
        daemon, fake, td = self._make_daemon()
        try:
            c1 = "第一段测试文本用来验证自然段落切分以及回车接力功能。"
            c2 = "第二段测试文本会在用户按回车之后自动填进聊天输入框。"
            full_text = f"{c1}\n\n{c2}"
            fake.external_copy(full_text)

            # Ctrl+V triggers split & pastes chunk 1
            fake.mods = MOD_CTRL
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYDOWN), 1)
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYUP), 1)
            self._flush_posted_and_timers(daemon, fake)
            self.assertEqual(fake.sent_combos, [(MOD_CTRL, VK_V)])
            self.assertEqual(fake.clip_text, c1)
            self.assertTrue(daemon.state.is_active)

            # Shift+Enter MUST NOT advance queue
            fake.mods = MOD_SHIFT
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYDOWN), 0)
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYUP), 0)
            self.assertEqual(fake.posted, [])

            # Plain Enter sends chunk 1 and auto-fills chunk 2 (with repeat keydown ignored)
            fake.mods = 0
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYDOWN), 0)
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYDOWN), 0)  # repeat ignored
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYUP), 0)
            self.assertEqual([m for _, m, _, _ in fake.posted], [WM_APP_SEND_KEY])
            self._flush_posted_and_timers(daemon, fake)
            self.assertEqual(fake.sent_combos, [(MOD_CTRL, VK_V), (MOD_CTRL, VK_V)])
            self.assertEqual(fake.clip_text, c2)

            # Final Enter completes and restores original full_text
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYDOWN), 0)
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYUP), 0)
            self._flush_posted_and_timers(daemon, fake)
            self.assertFalse(daemon.state.is_active)
            self.assertEqual(fake.clip_text, full_text)
        finally:
            td.cleanup()

    def test_escape_cancel_media_passthrough_and_external_copy_protection(self) -> None:
        daemon, fake, td = self._make_daemon()
        try:
            # Non-target window passes through
            fake.foreground_hwnd = 2002
            fake.external_copy("A" * 35 + "\n\n" + "B" * 35)
            fake.mods = MOD_CTRL
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYDOWN), 0)

            # Media clipboard on WeChat is inspected asynchronously, untouched, and pasted through
            fake.foreground_hwnd = 1001
            fake.external_copy(None, has_media=True)
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYDOWN), 1)
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYUP), 1)
            self._flush_posted_and_timers(daemon, fake)
            self.assertFalse(daemon.state.is_active)
            self.assertEqual(fake.sent_combos, [(MOD_CTRL, VK_V)])
            self.assertEqual(fake.set_clipboard_calls, [])

            # Short text clipboard on WeChat also passes through without touching clipboard
            fake.sent_combos.clear()
            fake.external_copy("短消息")
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYDOWN), 1)
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYUP), 1)
            self._flush_posted_and_timers(daemon, fake)
            self.assertFalse(daemon.state.is_active)
            self.assertEqual(fake.sent_combos, [(MOD_CTRL, VK_V)])
            self.assertEqual(fake.set_clipboard_calls, [])

            # Start relay on oversized text
            fake.external_copy("A" * 35 + "\n\n" + "B" * 35)
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYDOWN), 1)
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYUP), 1)
            self._flush_posted_and_timers(daemon, fake)
            self.assertTrue(daemon.state.is_active)
            self.assertIn(TIMER_ID_QUEUE_EXPIRY, fake.timers)
            self.assertTrue(all(excl for _, excl in fake.set_clipboard_calls))

            # External copy mid-relay updates clip_gen via WM_CLIPBOARDUPDATE without reading text
            fake.external_copy("USER_NEW_COPY")
            daemon._wndproc(daemon.hwnd, WM_CLIPBOARDUPDATE, 0, 0)

            fake.mods = 0
            self.assertEqual(self._fire_hook(daemon, VK_ESCAPE, WM_KEYDOWN), 1)
            self.assertEqual(self._fire_hook(daemon, VK_ESCAPE, WM_KEYUP), 1)
            self.assertEqual([m for _, m, _, _ in fake.posted], [WM_APP_CANCEL])
            self._flush_posted_and_timers(daemon, fake)
            self.assertFalse(daemon.state.is_active)
            self.assertNotIn(TIMER_ID_QUEUE_EXPIRY, fake.timers)
            self.assertEqual(fake.clip_text, "USER_NEW_COPY")
        finally:
            td.cleanup()

    def test_queue_auto_expiry_timer_and_stale_guard_recovery(self) -> None:
        daemon, fake, td = self._make_daemon()
        try:
            fake.external_copy("A" * 35 + "\n\n" + "B" * 35)
            fake.mods = MOD_CTRL
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYDOWN), 1)
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYUP), 1)
            self._flush_posted_and_timers(daemon, fake)
            self.assertTrue(daemon.state.is_active)
            self.assertIn(TIMER_ID_QUEUE_EXPIRY, fake.timers)

            # Simulate queue age exceeding queue_timeout_sec and firing expiry timer
            daemon.state.queue_updated_at -= (daemon.config.queue_timeout_sec + 5)
            daemon._dispatch_timer(TIMER_ID_QUEUE_EXPIRY)
            self.assertFalse(daemon.state.is_active)
            self.assertIsNone(daemon.state.saved_clipboard)
            self.assertEqual(len(daemon.state.queue), 0)
            self.assertGreaterEqual(fake.trim_calls, 1)

            # Simulate missed VK_V keyup and stuck _paste_in_flight recovering automatically
            fake.external_copy("A" * 35 + "\n\n" + "B" * 35)
            daemon._v_swallowed_down = True
            daemon._v_swallowed_at = 0.0
            daemon._paste_in_flight = True
            daemon._paste_in_flight_at = 0.0
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYDOWN), 1)
            self.assertTrue(daemon._v_swallowed_down)
            self.assertEqual([m for _, m, _, _ in fake.posted], [WM_APP_PASTE_INITIAL])

            # Simulate Win+V focus bounce: foreground briefly leaves target before settling back
            fake.foreground_hwnd = 2002
            _, msg, wp, lp = fake.posted.pop(0)
            daemon._wndproc(daemon.hwnd, msg, wp, lp)
            self.assertFalse(daemon.state.is_active)
            self.assertTrue(any(tid != TIMER_ID_QUEUE_EXPIRY for tid in fake.timers))

            fake.foreground_hwnd = 1001
            self._flush_posted_and_timers(daemon, fake)
            self.assertTrue(daemon.state.is_active)

            # Simulate stuck _return_is_down recovering automatically so Enter still relays
            daemon._return_is_down = True
            daemon._return_down_at = 0.0
            fake.mods = 0
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYDOWN), 0)
            self.assertEqual([m for _, m, _, _ in fake.posted], [WM_APP_SEND_KEY])
        finally:
            td.cleanup()

    def test_manual_split_and_pause_toggle(self) -> None:
        daemon, fake, td = self._make_daemon()
        try:
            fake.external_copy("PRIOR_CLIP")
            daemon._sync_external_clip_gen(count_external=False)
            fake.mods = MOD_CTRL | MOD_SHIFT
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYDOWN), 1)
            self.assertEqual(self._fire_hook(daemon, VK_RETURN, WM_KEYUP), 1)
            self.assertEqual([m for _, m, _, _ in fake.posted], [WM_APP_MANUAL_SPLIT])

            # Dispatch manual split -> sends Ctrl+A then Ctrl+X
            _, msg, wp, lp = fake.posted.pop(0)
            daemon._wndproc(daemon.hwnd, msg, wp, lp)
            # Timer 1 sends Ctrl+X
            for tid in [t for t in list(fake.timers.keys()) if t != TIMER_ID_QUEUE_EXPIRY]:
                daemon._dispatch_timer(tid)
            self.assertEqual(fake.sent_combos[:2], [(MOD_CTRL, VK_A), (MOD_CTRL, VK_X)])

            # Simulate target cutting oversized text to clipboard
            p1 = "手动输入的第一段长内容用于验证现场切分并自动发出。"
            p2 = "手动输入的第二段长内容会自动填进输入框等待用户回车。"
            fake.external_copy(f"{p1}\n\n{p2}")
            self._flush_posted_and_timers(daemon, fake)

            # Should have pasted p1, pressed Return, then pasted p2
            self.assertEqual(
                fake.sent_combos[2:],
                [(MOD_CTRL, VK_V), (0, VK_RETURN), (MOD_CTRL, VK_V)],
            )
            self.assertEqual(fake.clip_text, p2)

            # Pause toggle clears active queue, disarms expiry timer, and passes everything through
            daemon._handle_menu_command(CMD_TOGGLE_PAUSE)
            self.assertTrue(daemon.paused)
            self.assertFalse(daemon.state.is_active)
            self.assertNotIn(TIMER_ID_QUEUE_EXPIRY, fake.timers)
            fake.mods = MOD_CTRL
            self.assertEqual(self._fire_hook(daemon, VK_V, WM_KEYDOWN), 0)
        finally:
            td.cleanup()


if __name__ == "__main__":
    unittest.main()
