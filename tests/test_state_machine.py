#!/usr/bin/env python3
"""Unit tests for state.py."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from config import AppProfile  # noqa: E402
from state import ActionType, RelayStateMachine  # noqa: E402


PROFILE = AppProfile(name="test", wm_classes=("test",), max_chars=20, max_bytes=60)


class TestRelayStateMachine(unittest.TestCase):
    def test_short_and_media_paste_passthrough_keeps_active_queue(self) -> None:
        sm = RelayStateMachine()
        long_text = "A" * 20 + "\n" + "B" * 20
        act = sm.handle_paste(100, PROFILE, long_text, False, clip_gen=1, now=10.0)
        self.assertEqual(act.type, ActionType.PASTE_CHUNK)
        self.assertEqual(act.total, 2)

        short_act = sm.handle_paste(100, PROFILE, "short", False, clip_gen=2, now=11.0)
        self.assertEqual(short_act.type, ActionType.PASS_THROUGH)
        self.assertTrue(sm.is_active)

        media_act = sm.handle_paste(100, PROFILE, long_text, True, clip_gen=3, now=12.0)
        self.assertEqual(media_act.type, ActionType.PASS_THROUGH)
        self.assertTrue(sm.is_active)

    def test_oversized_paste_relay_to_completion_and_restore_clipboard(self) -> None:
        sm = RelayStateMachine(restore_clipboard=True)
        text = "111111111111111111\n222222222222222222\n333333333333333333"
        a1 = sm.handle_paste(101, PROFILE, text, False, clip_gen=5, now=1.0)
        self.assertEqual(a1.type, ActionType.PASTE_CHUNK)
        self.assertEqual((a1.index, a1.total), (1, 3))
        self.assertEqual(a1.text, "111111111111111111")

        a2 = sm.handle_send_key(101, now=2.0, current_clip_gen=5)
        self.assertEqual(a2.type, ActionType.RELAY_NEXT)
        self.assertEqual((a2.index, a2.total, a2.is_last), (2, 3, False))
        self.assertEqual(a2.text, "222222222222222222")

        a3 = sm.handle_send_key(101, now=3.0, current_clip_gen=5)
        self.assertEqual(a3.type, ActionType.RELAY_NEXT)
        self.assertEqual((a3.index, a3.total, a3.is_last), (3, 3, True))
        self.assertEqual(a3.text, "333333333333333333")

        done = sm.handle_send_key(101, now=4.0, current_clip_gen=5)
        self.assertEqual(done.type, ActionType.COMPLETED)
        self.assertEqual(done.restore_clipboard, text)
        self.assertFalse(sm.is_active)

    def test_external_clipboard_copy_prevents_restore_overwrite(self) -> None:
        sm = RelayStateMachine(restore_clipboard=True)
        text = "A" * 18 + "\n" + "B" * 18
        sm.handle_paste(101, PROFILE, text, False, clip_gen=5, now=1.0)

        a2 = sm.handle_send_key(101, now=2.0, current_clip_gen=6)
        self.assertEqual(a2.type, ActionType.RELAY_NEXT)

        done = sm.handle_send_key(101, now=3.0, current_clip_gen=6)
        self.assertEqual(done.type, ActionType.COMPLETED)
        self.assertIsNone(done.restore_clipboard)

    def test_window_mismatch_and_requeue_front(self) -> None:
        sm = RelayStateMachine()
        text = "A" * 18 + "\n" + "B" * 18 + "\n" + "C" * 18
        sm.handle_paste(101, PROFILE, text, False, clip_gen=1, now=1.0)

        self.assertEqual(sm.handle_send_key(202, now=2.0).type, ActionType.IGNORE)
        self.assertTrue(sm.is_active)

        a2 = sm.handle_send_key(101, now=2.5)
        self.assertEqual(a2.type, ActionType.RELAY_NEXT)
        sm.requeue_front(a2.text or "")

        a2_again = sm.handle_send_key(101, now=3.0)
        self.assertEqual(a2_again.type, ActionType.RELAY_NEXT)
        self.assertEqual(a2_again.text, a2.text)

    def test_timeout_expiry_and_cancel(self) -> None:
        sm = RelayStateMachine(queue_timeout_sec=10)
        text = "A" * 18 + "\n" + "B" * 18
        sm.handle_paste(101, PROFILE, text, False, clip_gen=1, now=100.0)

        exp = sm.handle_send_key(101, now=111.0)
        self.assertEqual(exp.type, ActionType.EXPIRED)
        self.assertFalse(sm.is_active)

        sm.handle_paste(101, PROFILE, text, False, clip_gen=2, now=200.0)
        cancel = sm.handle_cancel(current_clip_gen=2)
        self.assertEqual(cancel.type, ActionType.CANCELLED)
        self.assertEqual(cancel.restore_clipboard, text)
        self.assertFalse(sm.is_active)

    def test_manual_split_flows(self) -> None:
        sm = RelayStateMachine()
        self.assertEqual(
            sm.handle_manual_split(101, PROFILE, "short", clip_gen=1, now=1.0).type,
            ActionType.NO_SPLIT,
        )

        two_part = "111111111111111111\n222222222222222222"
        act2 = sm.handle_manual_split(
            101, PROFILE, two_part, clip_gen=7, now=2.0, saved_clipboard="PREV"
        )
        self.assertEqual(act2.type, ActionType.SPLIT_SEND_FIRST_AND_FILL_SECOND)
        self.assertEqual((act2.index, act2.total, act2.is_last), (2, 2, True))
        self.assertEqual(act2.text, "111111111111111111")
        self.assertEqual(act2.next_text, "222222222222222222")

        done = sm.handle_send_key(101, now=3.0, current_clip_gen=7)
        self.assertEqual(done.type, ActionType.COMPLETED)
        self.assertEqual(done.restore_clipboard, "PREV")

        three_part = "111111111111111111\n222222222222222222\n333333333333333333"
        act3 = sm.handle_manual_split(101, PROFILE, three_part, clip_gen=8, now=4.0)
        self.assertEqual((act3.index, act3.total, act3.is_last), (2, 3, False))
        next3 = sm.handle_send_key(101, now=5.0)
        self.assertEqual(next3.type, ActionType.RELAY_NEXT)
        self.assertEqual(next3.text, "333333333333333333")
        self.assertTrue(next3.is_last)

    def test_requeue_front_on_final_chunk_and_manual_split_restore(self) -> None:
        sm = RelayStateMachine(restore_clipboard=True)
        text = "111111111111111111\n222222222222222222"
        sm.handle_paste(101, PROFILE, text, False, clip_gen=10, now=1.0)

        a2 = sm.handle_send_key(101, now=2.0, current_clip_gen=10)
        self.assertEqual(a2.type, ActionType.RELAY_NEXT)
        self.assertTrue(a2.is_last)
        self.assertTrue(sm.awaiting_final_send)

        sm.requeue_front(a2.text or "")
        self.assertFalse(sm.awaiting_final_send)
        self.assertEqual(sm.current_index, 1)

        a2_again = sm.handle_send_key(101, now=3.0, current_clip_gen=10)
        self.assertEqual(a2_again.type, ActionType.RELAY_NEXT)
        self.assertTrue(a2_again.is_last)
        self.assertEqual(a2_again.text, "222222222222222222")

        done = sm.handle_send_key(101, now=4.0, current_clip_gen=10)
        self.assertEqual(done.type, ActionType.COMPLETED)
        self.assertEqual(done.restore_clipboard, text)

        # Manual split cancelled or completed after external copy
        sm.handle_manual_split(
            101, PROFILE, text, clip_gen=20, now=5.0, saved_clipboard="KEEP_CLIP"
        )
        cancel_same_gen = sm.handle_cancel(current_clip_gen=20)
        self.assertEqual(cancel_same_gen.type, ActionType.CANCELLED)
        self.assertEqual(cancel_same_gen.restore_clipboard, "KEEP_CLIP")

        sm.handle_manual_split(
            101, PROFILE, text, clip_gen=21, now=6.0, saved_clipboard="KEEP_CLIP"
        )
        cancel_new_gen = sm.handle_cancel(current_clip_gen=22)
        self.assertEqual(cancel_new_gen.type, ActionType.CANCELLED)
        self.assertIsNone(cancel_new_gen.restore_clipboard)


if __name__ == "__main__":
    unittest.main()
