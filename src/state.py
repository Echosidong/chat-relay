#!/usr/bin/env python3
"""Pure Python state machine for chat-relay queue and clipboard lifecycle."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum

from config import AppProfile
from splitter import split_text


class ActionType(str, Enum):
    PASS_THROUGH = "PASS_THROUGH"
    PASTE_CHUNK = "PASTE_CHUNK"
    RELAY_NEXT = "RELAY_NEXT"
    COMPLETED = "COMPLETED"
    IGNORE = "IGNORE"
    EXPIRED = "EXPIRED"
    NO_SPLIT = "NO_SPLIT"
    SPLIT_SEND_FIRST_AND_FILL_SECOND = "SPLIT_SEND_FIRST_AND_FILL_SECOND"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True)
class RelayAction:
    """Decision returned by RelayStateMachine for the daemon to execute."""

    type: ActionType
    text: str | None = None
    next_text: str | None = None
    index: int = 0
    total: int = 0
    is_last: bool = False
    restore_clipboard: str | None = None


class RelayStateMachine:
    """Manages active chunk queue, window binding, timeouts, and clipboard restoration."""

    def __init__(self, *, queue_timeout_sec: int = 180, restore_clipboard: bool = True) -> None:
        self.queue_timeout_sec = max(5, int(queue_timeout_sec))
        self.restore_clipboard_enabled = bool(restore_clipboard)

        self.queue: deque[str] = deque()
        self.total_chunks: int = 0
        self.current_index: int = 0
        self.queue_window_id: int | None = None
        self.saved_clipboard: str | None = None
        self.saved_clipboard_gen: int | None = None
        self.awaiting_final_send: bool = False
        self.queue_updated_at: float = 0.0

    @property
    def is_active(self) -> bool:
        """True when a relay queue is waiting for Send or Escape."""
        return bool(self.queue) or self.awaiting_final_send

    def clear(self) -> None:
        """Reset all active relay state."""
        self.queue.clear()
        self.total_chunks = 0
        self.current_index = 0
        self.queue_window_id = None
        self.saved_clipboard = None
        self.saved_clipboard_gen = None
        self.awaiting_final_send = False
        self.queue_updated_at = 0.0

    def _compute_restore(self, current_clip_gen: int | None) -> str | None:
        if not self.restore_clipboard_enabled or self.saved_clipboard is None:
            return None
        if current_clip_gen is not None and self.saved_clipboard_gen is not None:
            if current_clip_gen != self.saved_clipboard_gen:
                return None
        return self.saved_clipboard

    def check_expired(self, now: float) -> bool:
        """Clear and return True if an active queue exceeded queue_timeout_sec."""
        if not self.is_active:
            return False
        if (now - self.queue_updated_at) > self.queue_timeout_sec:
            self.clear()
            return True
        return False

    def handle_paste(
        self,
        window_id: int,
        profile: AppProfile,
        clip_text: str | None,
        has_media: bool,
        clip_gen: int,
        now: float,
    ) -> RelayAction:
        """Evaluate a Ctrl+V event on a target chat window."""
        if has_media or not clip_text:
            return RelayAction(ActionType.PASS_THROUGH)

        chunks = split_text(clip_text, profile.max_chars, profile.max_bytes)
        if len(chunks) <= 1:
            return RelayAction(ActionType.PASS_THROUGH)

        self.clear()
        self.queue = deque(chunks[1:])
        self.total_chunks = len(chunks)
        self.current_index = 1
        self.queue_window_id = window_id
        self.saved_clipboard = clip_text
        self.saved_clipboard_gen = clip_gen
        self.awaiting_final_send = False
        self.queue_updated_at = now

        return RelayAction(
            type=ActionType.PASTE_CHUNK,
            text=chunks[0],
            index=1,
            total=self.total_chunks,
            is_last=False,
        )

    def handle_send_key(
        self,
        window_id: int,
        now: float,
        current_clip_gen: int | None = None,
    ) -> RelayAction:
        """Advance the relay queue when the user presses Send in the bound window."""
        if not self.is_active:
            return RelayAction(ActionType.IGNORE)

        if self.check_expired(now):
            return RelayAction(ActionType.EXPIRED)

        if window_id != self.queue_window_id:
            return RelayAction(ActionType.IGNORE)

        if self.queue:
            next_chunk = self.queue.popleft()
            self.current_index += 1
            is_last = len(self.queue) == 0
            if is_last:
                self.awaiting_final_send = True
            self.queue_updated_at = now
            return RelayAction(
                type=ActionType.RELAY_NEXT,
                text=next_chunk,
                index=self.current_index,
                total=self.total_chunks,
                is_last=is_last,
            )

        if self.awaiting_final_send:
            restore = self._compute_restore(current_clip_gen)
            total = self.total_chunks
            self.clear()
            return RelayAction(
                type=ActionType.COMPLETED,
                index=total,
                total=total,
                is_last=True,
                restore_clipboard=restore,
            )

        return RelayAction(ActionType.IGNORE)

    def handle_manual_split(
        self,
        window_id: int,
        profile: AppProfile,
        input_text: str | None,
        clip_gen: int,
        now: float,
        saved_clipboard: str | None = None,
    ) -> RelayAction:
        """Split manually typed oversized text already in the input box."""
        if not input_text:
            return RelayAction(ActionType.NO_SPLIT)

        chunks = split_text(input_text, profile.max_chars, profile.max_bytes)
        if len(chunks) <= 1:
            return RelayAction(ActionType.NO_SPLIT)

        self.clear()
        self.queue = deque(chunks[2:])
        self.total_chunks = len(chunks)
        self.current_index = 2
        self.queue_window_id = window_id
        self.saved_clipboard = saved_clipboard
        self.saved_clipboard_gen = clip_gen
        self.awaiting_final_send = len(chunks) == 2
        self.queue_updated_at = now

        return RelayAction(
            type=ActionType.SPLIT_SEND_FIRST_AND_FILL_SECOND,
            text=chunks[0],
            next_text=chunks[1],
            index=2,
            total=self.total_chunks,
            is_last=(len(chunks) == 2),
        )

    def handle_cancel(self, current_clip_gen: int | None = None) -> RelayAction:
        """Cancel the remaining relay queue and optionally restore clipboard."""
        if not self.is_active:
            return RelayAction(ActionType.IGNORE)

        restore = self._compute_restore(current_clip_gen)
        idx = self.current_index
        total = self.total_chunks
        self.clear()
        return RelayAction(
            type=ActionType.CANCELLED,
            index=idx,
            total=total,
            restore_clipboard=restore,
        )

    def requeue_front(self, chunk: str) -> None:
        """Put a popped chunk back at the front if focus changed before pasting."""
        if not chunk:
            return
        self.queue.appendleft(chunk)
        self.current_index = max(1, self.current_index - 1)
        self.awaiting_final_send = False

    def status_dict(self) -> dict[str, object]:
        """Return JSON-serializable snapshot of queue state."""
        return {
            "active": self.is_active,
            "current_index": self.current_index,
            "total_chunks": self.total_chunks,
            "remaining_chunks": len(self.queue),
            "awaiting_final_send": self.awaiting_final_send,
            "queue_window_id": self.queue_window_id,
        }
