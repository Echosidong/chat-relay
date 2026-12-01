#!/usr/bin/env python3
"""Cross-platform unit tests for config.py (Linux WM_CLASS + Windows process/class matching)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from config import load_config, parse_extra_class, parse_extra_process  # noqa: E402


class TestConfig(unittest.TestCase):
    def test_defaults_cover_linux_and_windows_wechat_qq(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg = load_config(cfg_path, create_if_missing=True)
            self.assertTrue(cfg_path.is_file())

            # Linux X11 matching
            self.assertEqual(cfg.match_window(("qq", "QQ")).name, "qq")
            self.assertEqual(cfg.match_window(("wechat", "WeChat")).name, "wechat")
            self.assertIsNone(cfg.match_window(("firefox", "Navigator")))

            # Windows 10/11 process matching (WeChat 4.0 Weixin.exe, 3.9 WeChat.exe, QQNT QQ.exe, TIM.exe)
            self.assertEqual(cfg.match_windows_target("Weixin.exe", "Qt51514QWindowIcon").name, "wechat")
            self.assertEqual(cfg.match_windows_target("WeChat.exe", "WeChatMainWndForPC").name, "wechat")
            self.assertEqual(cfg.match_windows_target("C:\\Program Files\\Tencent\\QQNT\\QQ.exe", "Chrome_WidgetWin_1").name, "qq")
            self.assertEqual(cfg.match_windows_target("TIM.exe").name, "qq")

            # Must NOT match mini programs or unrelated browsers
            self.assertIsNone(cfg.match_windows_target("WeChatAppEx.exe", "Chrome_WidgetWin_1"))
            self.assertIsNone(cfg.match_windows_target("msedge.exe", "Chrome_WidgetWin_1"))
            self.assertIsNone(cfg.match_windows_target("Code.exe", "Chrome_WidgetWin_1"))

    def test_legacy_linux_config_merges_windows_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            legacy = {
                "apps": {
                    "wechat": {"wm_classes": ["wechat", "weixin"], "max_chars": 1200, "max_bytes": 3000},
                },
                "relay_delay_ms": 200,
            }
            cfg_path.write_text(json.dumps(legacy), encoding="utf-8")
            cfg = load_config(cfg_path, create_if_missing=False)
            wechat = cfg.match_windows_target("Weixin.exe")
            self.assertIsNotNone(wechat)
            self.assertEqual(wechat.max_chars, 1200)
            self.assertEqual(wechat.max_bytes, 3000)
            self.assertEqual(cfg.relay_delay_ms, 200)

    def test_extra_process_and_extra_class_overrides(self) -> None:
        p = parse_extra_process("Notepad.exe:80:180")
        self.assertTrue(p.matches_windows("notepad.exe"))
        self.assertEqual((p.max_chars, p.max_bytes), (80, 180))

        c = parse_extra_class("ChatRelayTest:60:150")
        self.assertTrue(c.matches(("chatrelaytest", "ChatRelayTest")))
        self.assertTrue(c.matches_windows("python.exe", "ChatRelayTest"))

        with self.assertRaises(ValueError):
            parse_extra_process("badformat")


if __name__ == "__main__":
    unittest.main()
