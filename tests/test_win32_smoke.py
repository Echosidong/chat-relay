#!/usr/bin/env python3
"""Real Windows Win32 API smoke tests (automatically skipped on non-Windows)."""

from __future__ import annotations

import ctypes
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


@unittest.skipUnless(sys.platform == "win32", "Windows-only Win32 smoke test")
class TestWin32Smoke(unittest.TestCase):
    def test_win32_backend_structs_mutex_window_and_clipboard(self) -> None:
        from win32_backend import INPUT, NOTIFYICONDATAW, Win32Backend

        expected_input_size = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        self.assertEqual(ctypes.sizeof(INPUT), expected_input_size)
        self.assertGreater(ctypes.sizeof(NOTIFYICONDATAW), 900)

        win = Win32Backend()
        mutex_name = f"Local\\ChatRelaySmoke_{os.getpid()}"
        self.assertTrue(win.acquire_mutex(mutex_name))
        try:
            # Second acquisition from another backend instance must detect duplicate
            win2 = Win32Backend()
            self.assertFalse(win2.acquire_mutex(mutex_name))

            cls_name = f"ChatRelaySmokeWnd_{os.getpid()}"
            hwnd = win.create_message_window(cls_name, "smoke", win.def_window_proc)
            self.assertTrue(win.is_window(hwnd))
            orig = win.read_clipboard_snapshot(hwnd)
            try:
                self.assertTrue(win.add_clipboard_listener(hwnd))
                sample = "你好 Windows 11 🎉\n第二行测试"
                seq = win.set_clipboard_text(hwnd, sample, normalize_crlf=True, exclude_history=True)
                self.assertIsNotNone(seq)

                snap = win.read_clipboard_snapshot(hwnd)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertFalse(snap.has_media)
                self.assertEqual(snap.text, "你好 Windows 11 🎉\r\n第二行测试")
                self.assertEqual(snap.seq, seq)

                # Oversized clipboard text above max_text_bytes is safely skipped
                skipped = win.read_clipboard_snapshot(hwnd, max_text_bytes=8)
                self.assertIsNotNone(skipped)
                assert skipped is not None
                self.assertIsNone(skipped.text)
                self.assertFalse(skipped.has_media)

                win.trim_working_set()

                fg = win.get_foreground_window()
                if fg:
                    proc, wcls = win.get_window_info(fg)
                    self.assertIsInstance(proc, str)
                    self.assertIsInstance(wcls, str)
            finally:
                if orig is not None and not orig.has_media and orig.text is not None:
                    win.set_clipboard_text(hwnd, orig.text, normalize_crlf=False, exclude_history=True)
                win.remove_clipboard_listener(hwnd)
                win.destroy_window(hwnd, cls_name)
        finally:
            win.release_mutex()


if __name__ == "__main__":
    unittest.main()
