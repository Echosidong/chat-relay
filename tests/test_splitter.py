#!/usr/bin/env python3
"""Unit tests for splitter.py."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from splitter import split_text  # noqa: E402


class TestSplitter(unittest.TestCase):
    def test_empty_and_short_passthrough(self) -> None:
        self.assertEqual(split_text(""), [])
        self.assertEqual(split_text("hello world", max_chars=20, max_bytes=40), ["hello world"])
        exact = "a" * 10
        self.assertEqual(split_text(exact, max_chars=10, max_bytes=10), [exact])

    def test_crlf_and_cr_normalization(self) -> None:
        text = "line1\r\nline2\rline3"
        chunks = split_text(text, max_chars=100, max_bytes=200)
        self.assertEqual(chunks, ["line1\nline2\nline3"])

    def test_cjk_byte_limit_enforced(self) -> None:
        # 50 Chinese chars = 150 UTF-8 bytes
        text = "测" * 50
        chunks = split_text(text, max_chars=100, max_bytes=60)
        self.assertEqual(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 100)
            self.assertLessEqual(len(chunk.encode("utf-8")), 60)
        self.assertEqual("".join(chunks), text)

    def test_emoji_four_byte_utf8_never_corrupted(self) -> None:
        text = "\U0001f600" * 15  # 60 bytes
        chunks = split_text(text, max_chars=50, max_bytes=22)
        self.assertGreaterEqual(len(chunks), 3)
        for chunk in chunks:
            # 22 bytes fits at most 5 four-byte emojis (20 bytes)
            self.assertLessEqual(len(chunk.encode("utf-8")), 22)
            chunk.encode("utf-8").decode("utf-8")
        self.assertEqual("".join(chunks), text)

    def test_paragraph_break_priority_drops_blank_lines(self) -> None:
        p1 = "第一段内容。" * 6  # 36 chars
        p2 = "第二段内容。" * 6  # 36 chars
        text = f"{p1}\n\n\n{p2}"
        chunks = split_text(text, max_chars=50, max_bytes=200)
        self.assertEqual(chunks, [p1, p2])

    def test_newline_break_priority(self) -> None:
        l1 = "这是一行比较长的话，包含逗号，然后结束"
        l2 = "这是第二行内容，应该在下一段出现"
        text = f"{l1}\n{l2}"
        chunks = split_text(text, max_chars=26, max_bytes=200)
        self.assertEqual(chunks, [l1, l2])

    def test_sentence_punctuation_priority_and_rightmost(self) -> None:
        text = "Hello 3.14 world. Next sentence! Final words here."
        # 33 chars up to '!' is inside max_chars=36, min_search=19
        chunks = split_text(text, max_chars=36, max_bytes=200)
        self.assertEqual(chunks, ["Hello 3.14 world. Next sentence!", "Final words here."])

    def test_cjk_sentence_punctuation_priority(self) -> None:
        text = "第一句话，有点长。第二句话？第三句话在这里继续展开。"
        chunks = split_text(text, max_chars=20, max_bytes=200)
        self.assertEqual(chunks[0], "第一句话，有点长。第二句话？")
        self.assertEqual(chunks[1], "第三句话在这里继续展开。")

    def test_clause_and_space_priority(self) -> None:
        text = "alpha beta gamma delta epsilon zeta eta"
        chunks = split_text(text, max_chars=24, max_bytes=200)
        self.assertEqual(chunks[0], "alpha beta gamma delta")
        self.assertEqual(chunks[1], "epsilon zeta eta")

    def test_hard_cut_no_delimiters(self) -> None:
        text = "x" * 95
        chunks = split_text(text, max_chars=40, max_bytes=40)
        self.assertEqual([len(c) for c in chunks], [40, 40, 15])
        self.assertEqual("".join(chunks), text)

    def test_lossless_mixed_content(self) -> None:
        paragraphs = [
            "你好，这是第一段测试内容。包含中英文混合 Foo Bar 3.14，以及四字节字符 \U0001f389\U0001f680。",
            "Second paragraph: testing commas, semicolons; and newlines.\nSub-line inside paragraph two!",
            "第三段没有太多标点只是一段连续描述用来验证不会丢失任何字符也不会产生空片段。",
        ]
        text = "\n\n".join(paragraphs)
        chunks = split_text(text, max_chars=45, max_bytes=100)
        self.assertTrue(all(chunks))
        for c in chunks:
            self.assertLessEqual(len(c), 45)
            self.assertLessEqual(len(c.encode("utf-8")), 100)
        reconstructed = "".join(c.replace("\n", "") for c in chunks)
        expected = text.replace("\n", "")
        # Only single spaces at English word/sentence split boundaries may be dropped
        self.assertEqual(reconstructed.replace(" ", ""), expected.replace(" ", ""))


if __name__ == "__main__":
    unittest.main()
