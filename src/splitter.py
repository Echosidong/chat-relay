#!/usr/bin/env python3
"""Pure Python text splitter respecting both character and UTF-8 byte bounds."""

from __future__ import annotations

_SENTENCE_BREAKS = ("。", "！", "？", "；", ". ", "! ", "? ", "; ")
_CLAUSE_BREAKS = ("，", "、", ", ", "：", ": ", " ")


def _compute_hard_end(text: str, pos: int, max_chars: int, max_bytes: int) -> int:
    """Return exclusive end index > pos fitting within max_chars and max_bytes."""
    limit_end = min(len(text), pos + max_chars)
    if len(text[pos:limit_end].encode("utf-8")) <= max_bytes:
        return limit_end

    byte_count = 0
    end = pos
    while end < limit_end:
        char_bytes = len(text[end].encode("utf-8"))
        if byte_count + char_bytes > max_bytes:
            break
        byte_count += char_bytes
        end += 1

    # Always advance at least one Unicode character so splitting never stalls.
    return end if end > pos else pos + 1


def _find_paragraph_break(text: str, pos: int, min_search: int, hard_end: int) -> tuple[int, int] | None:
    search_end = min(len(text), hard_end + 1)
    idx = text.rfind("\n\n", min_search, search_end)
    if idx == -1:
        return None
    # Trim backward across consecutive newlines so chunk 1 has no trailing blank line.
    cut = idx
    while cut > pos and text[cut - 1] == "\n":
        cut -= 1
    if cut <= pos:
        return None
    next_pos = idx + 2
    while next_pos < len(text) and text[next_pos] == "\n":
        next_pos += 1
    return cut, next_pos


def _find_newline_break(text: str, pos: int, min_search: int, hard_end: int) -> tuple[int, int] | None:
    search_end = min(len(text), hard_end + 1)
    idx = text.rfind("\n", min_search, search_end)
    if idx <= pos:
        return None
    return idx, idx + 1


def _find_delimiter_break(
    text: str,
    pos: int,
    min_search: int,
    hard_end: int,
    delimiters: tuple[str, ...],
) -> tuple[int, int] | None:
    best: tuple[int, int] | None = None
    search_end = min(len(text), hard_end + 1)

    for delim in delimiters:
        idx = text.rfind(delim, min_search, search_end)
        if idx == -1:
            continue
        if delim == " ":
            cut = idx
            next_pos = idx + 1
        elif delim.endswith(" "):
            # Keep punctuation in current chunk; skip the separating space.
            cut = idx + len(delim) - 1
            next_pos = idx + len(delim)
        else:
            cut = idx + len(delim)
            next_pos = cut

        if cut <= pos or cut > hard_end:
            continue
        if best is None or cut > best[0]:
            best = (cut, next_pos)

    return best


def split_text(text: str, max_chars: int = 1800, max_bytes: int = 4000) -> list[str]:
    """Split text into chunks fitting max_chars and max_bytes at natural boundaries."""
    if max_chars < 1 or max_bytes < 1:
        raise ValueError("max_chars and max_bytes must be >= 1")

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        return []

    if len(normalized) <= max_chars and len(normalized.encode("utf-8")) <= max_bytes:
        return [normalized]

    chunks: list[str] = []
    pos = 0
    total_len = len(normalized)

    while pos < total_len:
        hard_end = _compute_hard_end(normalized, pos, max_chars, max_bytes)
        if hard_end >= total_len:
            tail = normalized[pos:]
            if tail:
                chunks.append(tail)
            break

        min_search = pos + int((hard_end - pos) * 0.55)
        split = (
            _find_paragraph_break(normalized, pos, min_search, hard_end)
            or _find_newline_break(normalized, pos, min_search, hard_end)
            or _find_delimiter_break(normalized, pos, min_search, hard_end, _SENTENCE_BREAKS)
            or _find_delimiter_break(normalized, pos, min_search, hard_end, _CLAUSE_BREAKS)
        )

        if split is not None:
            cut, next_pos = split
        else:
            cut, next_pos = hard_end, hard_end

        chunk = normalized[pos:cut]
        if chunk:
            chunks.append(chunk)

        pos = next_pos if next_pos > pos else pos + 1

    return chunks
