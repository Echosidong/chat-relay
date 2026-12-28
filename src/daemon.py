#!/usr/bin/env python3
"""Main GLib + GTK3 clipboard + X11 daemon for chat-relay."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from config import AppProfile, RelayConfig, load_config  # noqa: E402
from state import ActionType, RelayStateMachine  # noqa: E402
from x11_backend import (  # noqa: E402
    ActiveWindowChangedEvent,
    CHECKED_MOD_MASK,
    ControlMask,
    GrabbedKeyPressEvent,
    KeymapChangedEvent,
    RawKeyPressEvent,
    WindowDestroyedEvent,
    X11Backend,
)

LOG = logging.getLogger("chat-relay")

MEDIA_EXACT_TARGETS = {
    "text/uri-list",
    "x-special/gnome-copied-files",
    "x-special/nautilus-clipboard",
    "application/x-qt-image",
}

MEDIA_PREFIX_TARGETS = (
    "image/",
    "application/x-qq",
    "application/x-wechat",
    "application/x-tencent",
    "wechat/",
    "qq/",
)

INTERNAL_TEXT_TARGETS = (
    "UTF8_STRING",
    "text/plain;charset=utf-8",
    "text/plain",
    "STRING",
    "TEXT",
)


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base:
        return Path(base)
    p = Path(f"/tmp/chat-relay-{os.getuid()}")
    p.mkdir(parents=True, exist_ok=True)
    return p


def runtime_paths(instance_name: str) -> tuple[Path, Path]:
    rdir = runtime_dir()
    if instance_name == "default":
        return rdir / "chat-relay.lock", rdir / "chat-relay.status.json"
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in instance_name)
    return rdir / f"chat-relay-{safe}.lock", rdir / f"chat-relay-{safe}.status.json"


class TransientNotifier:
    """In-place, non-intrusive D-Bus desktop notification helper."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self._proxy: Gio.DBusProxy | None = None
        self._replaces_id: int = 0
        if not enabled:
            return
        try:
            self._proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION,
                Gio.DBusProxyFlags.NONE,
                None,
                "org.freedesktop.Notifications",
                "/org/freedesktop/Notifications",
                "org.freedesktop.Notifications",
                None,
            )
        except Exception as exc:
            LOG.debug("Notifications unavailable: %s", exc)
            self._proxy = None

    def show(self, summary: str, body: str = "", timeout_ms: int = 1800) -> None:
        if not self.enabled or self._proxy is None:
            return
        try:
            hints = {
                "urgency": GLib.Variant("y", 0),
                "transient": GLib.Variant("b", True),
            }
            res = self._proxy.call_sync(
                "Notify",
                GLib.Variant(
                    "(susssasa{sv}i)",
                    (
                        "chat-relay",
                        self._replaces_id,
                        "dialog-information-symbolic",
                        summary,
                        body,
                        [],
                        hints,
                        timeout_ms,
                    ),
                ),
                Gio.DBusCallFlags.NONE,
                500,
                None,
            )
            if res and len(res) >= 1:
                self._replaces_id = int(res[0])
        except Exception as exc:
            LOG.debug("Notification call ignored: %s", exc)


class _X11PendingSource(GLib.Source):
    """Wakes GLib whenever synchronous Xlib calls buffer events into XEventsQueued()."""

    def __init__(self, x11: X11Backend, drain_cb) -> None:
        super().__init__()
        self._x11 = x11
        self._drain_cb = drain_cb

    def prepare(self) -> tuple[bool, int]:
        return (self._x11.has_queued(), -1)

    def check(self) -> bool:
        return self._x11.has_queued()

    def dispatch(self, _callback, _user_data) -> bool:
        if self._x11.has_queued():
            self._drain_cb()
        return True


class ChatRelayDaemon:
    """Coordinates X11 focus/keys, GTK clipboard cache, and RelayStateMachine."""

    def __init__(self, config: RelayConfig, instance_name: str = "default") -> None:
        self.config = config
        self.instance_name = instance_name
        self.lock_path, self.status_path = runtime_paths(instance_name)
        self._lock_fp = None
        self._acquire_lock()

        self.x11 = X11Backend()
        self.state = RelayStateMachine(
            queue_timeout_sec=config.queue_timeout_sec,
            restore_clipboard=config.restore_clipboard,
        )
        self.notifier = TransientNotifier(config.notify)
        self.loop = GLib.MainLoop()

        self.clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        self._internal_clip_owner: Gtk.Invisible | None = Gtk.Invisible()
        self._internal_clip_owner.realize()
        self._internal_clip_text: str = ""
        self._pending_paste_done = None
        self._paste_seq: int = 0
        self._internal_clip_owner.connect("selection-get", self._on_internal_selection_get)
        Gtk.selection_add_targets(
            self._internal_clip_owner,
            Gdk.SELECTION_CLIPBOARD,
            [Gtk.TargetEntry.new(t, 0, i) for i, t in enumerate(INTERNAL_TEXT_TARGETS)],
        )

        self._clip_text: str | None = None
        self._clip_has_media: bool = False
        self._clip_ready: bool = False
        self._clip_req_seq: int = 0
        self._owner_change_seq: int = 0
        self._external_clip_gen: int = 0

        self._active_window: int = 0
        self._active_profile: AppProfile | None = None
        self._grabbed_window: int | None = None
        self._watched_queue_window: int | None = None
        self._escape_grabbed: bool = False

        self._paste_in_flight: bool = False
        self._suppress_raw_send_until: float = 0.0
        self._suppress_raw_send_count: int = 0
        self._keymap_refresh_pending: bool = False
        self._expiry_timer_id: int = 0

        self._refresh_keycodes()

        self.clipboard.connect("owner-change", self._on_clipboard_owner_change)
        self._request_clipboard_refresh()

        self._io_watch_id = GLib.io_add_watch(
            self.x11.connection_fd(),
            GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
            self._on_x11_io,
        )
        self._pending_source: _X11PendingSource | None = _X11PendingSource(
            self.x11, self._drain_x11_events
        )
        self._pending_source.attach(GLib.MainContext.default())
        self._sigint_id = GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_signal)
        self._sigterm_id = GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_signal)

        self._handle_active_window_change(self.x11.get_active_window())
        self._write_status()

    def _acquire_lock(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "w", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fp.close()
            raise RuntimeError(f"Another chat-relay instance ({self.instance_name}) is already running")
        fp.write(str(os.getpid()))
        fp.flush()
        self._lock_fp = fp

    def _refresh_keycodes(self) -> None:
        self._kc_v = self.x11.keycode_from_keysym("v")
        self._kc_a = self.x11.keycode_from_keysym("a")
        self._kc_x = self.x11.keycode_from_keysym("x")
        self._kc_escape = self.x11.keycode_from_keysym("Escape")
        self._kc_return = self.x11.keycode_from_keysym("Return")
        self._kc_kp_return = self.x11.keycode_from_keysym("KP_Enter")
        self._kc_ctrl_l = self.x11.keycode_from_keysym("Control_L")
        self._kc_ctrl_r = self.x11.keycode_from_keysym("Control_R")
        self._kc_shift_l = self.x11.keycode_from_keysym("Shift_L")
        self._kc_shift_r = self.x11.keycode_from_keysym("Shift_R")
        self._manual_mods, self._manual_kc = self.x11.parse_hotkey(self.config.manual_split_hotkey)

    def _write_status(self) -> None:
        payload = {
            "pid": os.getpid(),
            "instance": self.instance_name,
            "config_path": str(self.config.config_path),
            "apps": {
                p.name: {
                    "wm_classes": list(p.wm_classes),
                    "max_chars": p.max_chars,
                    "max_bytes": p.max_bytes,
                }
                for p in self.config.apps
            },
            "send_key": self.config.send_key,
            "manual_split_hotkey": self.config.manual_split_hotkey,
            "active_window": self._active_window,
            "active_app": self._active_profile.name if self._active_profile else None,
            "state": self.state.status_dict(),
            "updated_at": time.time(),
        }
        tmp_path = self.status_path.with_suffix(".json.tmp")
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self.status_path)
        except Exception as exc:
            LOG.debug("Failed writing status file: %s", exc)

    # ------------------------------------------------------------------
    # Clipboard management
    # ------------------------------------------------------------------

    def _on_clipboard_owner_change(self, _clipboard: Gtk.Clipboard, event: Gdk.EventOwnerChange) -> None:
        is_ours = (
            event.owner is not None
            and event.owner.get_window_type() != Gdk.WindowType.FOREIGN
        )
        if is_ours:
            return

        self._owner_change_seq += 1
        self._external_clip_gen += 1
        self._clip_ready = False
        self._request_clipboard_refresh()

    def _request_clipboard_refresh(self) -> None:
        self._clip_req_seq += 1
        seq = self._clip_req_seq
        self.clipboard.request_targets(self._on_targets_received, seq)

    def _on_targets_received(
        self,
        _clipboard: Gtk.Clipboard,
        targets: list[Gdk.Atom] | None,
        n_targets: int,
        seq: int,
    ) -> None:
        if seq != self._clip_req_seq:
            return
        if not targets:
            self._clip_text = None
            self._clip_has_media = False
            self._clip_ready = True
            return

        target_names = [t.name() for t in targets if t is not None]
        base_names = [name.split(";", 1)[0].strip().lower() for name in target_names]
        has_media = any(
            base in MEDIA_EXACT_TARGETS or base.startswith(MEDIA_PREFIX_TARGETS)
            for base in base_names
        )
        if has_media:
            self._clip_text = None
            self._clip_has_media = True
            self._clip_ready = True
            return

        has_text_target = any(
            name in {"UTF8_STRING", "STRING", "TEXT"}
            or base in {"text/plain", "utf8_string", "string", "text"}
            for name, base in zip(target_names, base_names)
        )
        if not has_text_target:
            self._clip_text = None
            self._clip_has_media = False
            self._clip_ready = True
            return

        self.clipboard.request_text(self._on_text_received, seq)

    def _on_text_received(self, _clipboard: Gtk.Clipboard, text: str | None, seq: int) -> None:
        if seq != self._clip_req_seq:
            return
        self._clip_text = text
        self._clip_has_media = False
        self._clip_ready = True

    def _ensure_clipboard_ready(self, timeout_ms: int = 80) -> None:
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        ctx = GLib.MainContext.default()
        while not self._clip_ready and time.monotonic() < deadline:
            while ctx.pending():
                ctx.iteration(False)
            if self._clip_ready:
                break
            time.sleep(0.002)

    def _on_internal_selection_get(
        self,
        _widget: Gtk.Widget,
        sel_data: Gtk.SelectionData,
        _info: int,
        _time: int,
    ) -> None:
        sel_data.set_text(self._internal_clip_text, -1)
        if (
            self._pending_paste_done is not None
            and sel_data.get_target().name() in INTERNAL_TEXT_TARGETS
        ):
            cb = self._pending_paste_done
            self._pending_paste_done = None
            GLib.idle_add(cb)

    def _set_clipboard_internal(self, text: str) -> None:
        self._clip_req_seq += 1
        self._clip_text = text
        self._clip_has_media = False
        self._clip_ready = True
        self._internal_clip_text = text
        if self._internal_clip_owner is not None:
            Gtk.selection_owner_set(
                self._internal_clip_owner,
                Gdk.SELECTION_CLIPBOARD,
                Gdk.CURRENT_TIME,
            )
        else:
            self.clipboard.set_text(text, -1)
        display = Gdk.Display.get_default()
        if display is not None:
            display.flush()

    # ------------------------------------------------------------------
    # Window / Grab management
    # ------------------------------------------------------------------

    def _grab_base_keys(self, window_id: int) -> bool:
        ok_v = self.x11.grab_key(window_id, self._kc_v, ControlMask)
        ok_m = self.x11.grab_key(window_id, self._manual_kc, self._manual_mods)
        if ok_v and ok_m:
            return True
        if ok_v and self.x11.window_exists(window_id):
            self.x11.ungrab_key(window_id, self._kc_v, ControlMask)
        if ok_m and self.x11.window_exists(window_id):
            self.x11.ungrab_key(window_id, self._manual_kc, self._manual_mods)
        return False

    def _ungrab_base_keys(self, window_id: int) -> None:
        self.x11.ungrab_key(window_id, self._kc_v, ControlMask)
        self.x11.ungrab_key(window_id, self._manual_kc, self._manual_mods)

    def _sync_queue_window_watch(self) -> None:
        target = self.state.queue_window_id if self.state.is_active else None
        if target == self._watched_queue_window:
            return
        if self._watched_queue_window is not None:
            if self.x11.window_exists(self._watched_queue_window):
                self.x11.unwatch_window_destroy(self._watched_queue_window)
            self._watched_queue_window = None
        if target is not None and target != self.x11.root:
            if self.x11.watch_window_destroy(target):
                self._watched_queue_window = target

    def _sync_escape_grab(self) -> None:
        want_escape = (
            self.state.is_active
            and self._grabbed_window is not None
            and self._grabbed_window == self.state.queue_window_id
        )
        if want_escape and not self._escape_grabbed:
            if self.x11.grab_key(self._grabbed_window, self._kc_escape, 0):
                self._escape_grabbed = True
        elif not want_escape and self._escape_grabbed:
            if self._grabbed_window is not None and self.x11.window_exists(self._grabbed_window):
                self.x11.ungrab_key(self._grabbed_window, self._kc_escape, 0)
            self._escape_grabbed = False
        self._sync_queue_window_watch()

    def _ungrab_all(self) -> None:
        if self._grabbed_window is not None:
            if self.x11.window_exists(self._grabbed_window):
                self._ungrab_base_keys(self._grabbed_window)
                if self._escape_grabbed:
                    self.x11.ungrab_key(self._grabbed_window, self._kc_escape, 0)
            self._escape_grabbed = False
            self._grabbed_window = None

    def _arm_expiry_timer(self) -> None:
        self._disarm_expiry_timer()
        if self.state.is_active:
            self._expiry_timer_id = GLib.timeout_add_seconds(
                self.config.queue_timeout_sec + 1,
                self._on_queue_expiry_timer,
            )

    def _disarm_expiry_timer(self) -> None:
        if self._expiry_timer_id:
            ctx = GLib.MainContext.default()
            if ctx.find_source_by_id(self._expiry_timer_id) is not None:
                GLib.source_remove(self._expiry_timer_id)
            self._expiry_timer_id = 0

    def _on_queue_expiry_timer(self) -> bool:
        self._expiry_timer_id = 0
        if self.state.check_expired(time.monotonic()):
            self._sync_escape_grab()
            self._write_status()
            self.notifier.show("长消息接力已超时清空")
        return False

    def _handle_window_destroyed(self, window_id: int) -> None:
        changed = False
        if self._grabbed_window == window_id:
            self._grabbed_window = None
            self._escape_grabbed = False
            changed = True
        if self._active_window == window_id:
            self._active_window = 0
            self._active_profile = None
            changed = True
        if self._watched_queue_window == window_id:
            self._watched_queue_window = None
        if self.state.is_active and self.state.queue_window_id == window_id:
            self._disarm_expiry_timer()
            action = self.state.handle_cancel(self._external_clip_gen)
            if action.type == ActionType.CANCELLED and action.restore_clipboard is not None:
                GLib.timeout_add(
                    60,
                    self._maybe_restore_clipboard,
                    action.restore_clipboard,
                    self._external_clip_gen,
                )
            changed = True
        if changed:
            self._sync_escape_grab()
            self._write_status()

    def _handle_active_window_change(self, new_win: int) -> None:
        if new_win == self._active_window and (
            (self._grabbed_window is None) == (self._active_profile is None)
        ):
            return

        if (
            self.state.is_active
            and self.state.queue_window_id is not None
            and self.state.queue_window_id != new_win
            and not self.x11.window_exists(self.state.queue_window_id)
        ):
            self._handle_window_destroyed(self.state.queue_window_id)

        self._ungrab_all()
        self._active_window = new_win
        classes = self.x11.get_window_class(new_win) if new_win else ("", "")
        self._active_profile = self.config.match_window(classes) if new_win else None

        if self._active_profile is not None and new_win:
            if self._grab_base_keys(new_win):
                self._grabbed_window = new_win
                self._sync_escape_grab()
                LOG.debug("Focused target %s window=0x%x classes=%s", self._active_profile.name, new_win, classes)
            else:
                self._active_profile = None
                self._sync_escape_grab()
                LOG.debug("Failed grabbing keys on window=0x%x classes=%s", new_win, classes)
        else:
            self._sync_escape_grab()
            LOG.debug("Focused non-target window=0x%x classes=%s", new_win, classes)
        self._write_status()

    def _is_window_still_focused(self, target_win: int) -> bool:
        if self._active_window != target_win:
            return False
        actual = self.x11.get_active_window()
        if actual != target_win:
            self._handle_active_window_change(actual)
            return False
        if not self.x11.window_exists(target_win):
            self._handle_window_destroyed(target_win)
            return False
        return True

    # ------------------------------------------------------------------
    # X11 event loop & key handlers
    # ------------------------------------------------------------------

    def _on_x11_io(self, _source: int, condition: GLib.IOCondition) -> bool:
        if condition & (GLib.IO_HUP | GLib.IO_ERR):
            LOG.error("X11 connection lost, exiting")
            self.loop.quit()
            return False

        self._drain_x11_events()
        return True

    def _drain_x11_events(self) -> bool:
        while True:
            events = self.x11.poll_events()
            if not events:
                break
            for event in events:
                if isinstance(event, ActiveWindowChangedEvent):
                    self._handle_active_window_change(event.window_id)
                elif isinstance(event, WindowDestroyedEvent):
                    self._handle_window_destroyed(event.window_id)
                elif isinstance(event, KeymapChangedEvent):
                    if not self._keymap_refresh_pending:
                        self._keymap_refresh_pending = True
                        GLib.idle_add(self._handle_keymap_changed)
                elif isinstance(event, GrabbedKeyPressEvent):
                    self._on_grabbed_key(event)
                elif isinstance(event, RawKeyPressEvent):
                    self._on_raw_key(event)
        return False

    def _handle_keymap_changed(self) -> bool:
        self._keymap_refresh_pending = False
        before = (
            self._kc_v,
            self._kc_escape,
            self._manual_kc,
            self._manual_mods,
            self._kc_return,
            self._kc_kp_return,
        )
        self._refresh_keycodes()
        after = (
            self._kc_v,
            self._kc_escape,
            self._manual_kc,
            self._manual_mods,
            self._kc_return,
            self._kc_kp_return,
        )
        if before != after:
            # Temporarily restore old keycodes to ungrab cleanly, then refresh and re-grab
            old_kc_v, old_kc_esc, old_man_kc, old_man_mods, _, _ = before
            if self._grabbed_window is not None:
                if self.x11.window_exists(self._grabbed_window):
                    self.x11.ungrab_key(self._grabbed_window, old_kc_v, ControlMask)
                    self.x11.ungrab_key(self._grabbed_window, old_man_kc, old_man_mods)
                    if self._escape_grabbed:
                        self.x11.ungrab_key(self._grabbed_window, old_kc_esc, 0)
                self._escape_grabbed = False
                self._grabbed_window = None
            self._handle_active_window_change(self.x11.get_active_window())
        if self.x11.has_pending():
            GLib.idle_add(self._drain_x11_events)
        return False

    def _on_grabbed_key(self, ev: GrabbedKeyPressEvent) -> None:
        mods = ev.state & CHECKED_MOD_MASK

        if ev.keycode == self._kc_v and mods == ControlMask:
            self._handle_paste_keypress(ev)
        elif ev.keycode == self._manual_kc and mods == self._manual_mods:
            self._handle_manual_split_keypress(ev)
        elif ev.keycode == self._kc_escape and mods == 0:
            self._handle_escape_keypress(ev)
        else:
            self.x11.allow_replay(ev.time)

    def _handle_paste_keypress(self, ev: GrabbedKeyPressEvent) -> None:
        if self._active_profile is None or ev.window_id != self._active_window or self._paste_in_flight:
            self.x11.allow_replay(ev.time)
            return

        self._ensure_clipboard_ready(80)
        if self._active_profile is None or ev.window_id != self._active_window or self._paste_in_flight:
            self.x11.allow_replay(ev.time)
            return

        action = self.state.handle_paste(
            window_id=ev.window_id,
            profile=self._active_profile,
            clip_text=self._clip_text,
            has_media=self._clip_has_media,
            clip_gen=self._external_clip_gen,
            now=time.monotonic(),
        )

        if action.type != ActionType.PASTE_CHUNK or action.text is None:
            self.x11.allow_replay(ev.time)
            return

        self.x11.allow_consume(ev.time)
        self._arm_expiry_timer()
        self._sync_escape_grab()
        self._write_status()

        self._paste_in_flight = True
        self._set_clipboard_internal(action.text)
        self.notifier.show(
            f"长消息已切分 ({action.index}/{action.total})",
            "按回车发送当前段，Esc 取消",
        )
        target_win = ev.window_id
        self._wait_keys_release_then(
            (self._kc_v,),
            250,
            lambda: self._paste_chunk_into_window(
                target_win,
                on_abort=lambda: self._abort_initial_paste(target_win),
            ),
        )

    def _abort_initial_paste(self, target_win: int) -> None:
        if not self.x11.window_exists(target_win):
            self._handle_window_destroyed(target_win)
            return
        if self.state.is_active and self.state.queue_window_id == target_win:
            self._disarm_expiry_timer()
            action = self.state.handle_cancel(self._external_clip_gen)
            if action.type == ActionType.CANCELLED and action.restore_clipboard is not None:
                GLib.timeout_add(
                    60,
                    self._maybe_restore_clipboard,
                    action.restore_clipboard,
                    self._external_clip_gen,
                )
        self._sync_escape_grab()
        self._write_status()

    def _handle_escape_keypress(self, ev: GrabbedKeyPressEvent) -> None:
        if not self.state.is_active or ev.window_id != self.state.queue_window_id:
            self.x11.allow_replay(ev.time)
            return

        self.x11.allow_consume(ev.time)
        self._disarm_expiry_timer()
        action = self.state.handle_cancel(self._external_clip_gen)
        self._sync_escape_grab()
        self._write_status()

        if action.type == ActionType.CANCELLED:
            if action.restore_clipboard is not None:
                GLib.timeout_add(60, self._maybe_restore_clipboard, action.restore_clipboard, self._external_clip_gen)
            self.notifier.show("已取消长消息分段", f"停在第 {action.index}/{action.total} 段")

    def _handle_manual_split_keypress(self, ev: GrabbedKeyPressEvent) -> None:
        if self._active_profile is None or ev.window_id != self._active_window or self._paste_in_flight:
            self.x11.allow_replay(ev.time)
            return

        self.x11.allow_consume(ev.time)
        self._ensure_clipboard_ready(80)
        if self._active_profile is None or ev.window_id != self._active_window or self._paste_in_flight:
            return

        prior_text = self._clip_text if (not self._clip_has_media and self._clip_text) else None
        prior_gen = self._external_clip_gen
        target_win = ev.window_id
        profile = self._active_profile

        self._paste_in_flight = True
        wait_keys = (
            self._manual_kc,
            self._kc_shift_l,
            self._kc_shift_r,
            self._kc_ctrl_l,
            self._kc_ctrl_r,
        )
        self._wait_keys_release_then(
            wait_keys,
            450,
            lambda: self._capture_input_via_cut(target_win, profile, prior_text, prior_gen),
        )

    def _capture_input_via_cut(
        self,
        target_win: int,
        profile: AppProfile,
        prior_text: str | None,
        prior_gen: int,
    ) -> None:
        if not self._is_window_still_focused(target_win):
            self._paste_in_flight = False
            return

        seq_before = self._owner_change_seq
        self.x11.send_key_combo(ControlMask, self._kc_a)
        GLib.timeout_add(35, self._send_cut_and_wait, target_win, profile, prior_text, prior_gen, seq_before)

    def _send_cut_and_wait(
        self,
        target_win: int,
        profile: AppProfile,
        prior_text: str | None,
        prior_gen: int,
        seq_before: int,
    ) -> bool:
        if not self._is_window_still_focused(target_win):
            self._paste_in_flight = False
            return False

        self.x11.send_key_combo(ControlMask, self._kc_x)
        deadline = time.monotonic() + 0.35
        GLib.timeout_add(
            15,
            self._poll_cut_result,
            target_win,
            profile,
            prior_text,
            prior_gen,
            seq_before,
            deadline,
        )
        return False

    def _poll_cut_result(
        self,
        target_win: int,
        profile: AppProfile,
        prior_text: str | None,
        prior_gen: int,
        seq_before: int,
        deadline: float,
    ) -> bool:
        if not self._is_window_still_focused(target_win):
            self._paste_in_flight = False
            return False

        if self._owner_change_seq > seq_before and self._clip_ready:
            input_text = self._clip_text if not self._clip_has_media else None
            self._process_manual_split_text(target_win, profile, input_text, prior_text, prior_gen)
            return False

        if time.monotonic() >= deadline:
            # Empty input box or target ignored Ctrl+X
            self._paste_in_flight = False
            return False

        return True

    def _process_manual_split_text(
        self,
        target_win: int,
        profile: AppProfile,
        input_text: str | None,
        prior_text: str | None,
        prior_gen: int,
    ) -> None:
        if not input_text:
            if prior_text is not None:
                self._restore_after_no_split(prior_text, self._external_clip_gen)
            self._paste_in_flight = False
            return

        if not self._is_window_still_focused(target_win):
            self._paste_in_flight = False
            return

        action = self.state.handle_manual_split(
            window_id=target_win,
            profile=profile,
            input_text=input_text,
            clip_gen=self._external_clip_gen,
            now=time.monotonic(),
            saved_clipboard=prior_text,
        )

        if action.type == ActionType.NO_SPLIT:
            # Restore original text back into input box without sending
            restore_gen = self._external_clip_gen
            self._set_clipboard_internal(input_text)
            self._paste_chunk_into_window(
                target_win,
                on_done=lambda: self._restore_after_no_split(prior_text, restore_gen),
            )
            return

        assert action.text is not None and action.next_text is not None
        self._arm_expiry_timer()
        self._sync_escape_grab()
        self._write_status()

        self._set_clipboard_internal(action.text)
        self._paste_chunk_into_window(
            target_win,
            clear_in_flight=False,
            on_done=lambda: self._send_first_and_fill_second(target_win, action),
            on_abort=lambda: self._abort_manual_split_before_send(target_win, action),
        )

    def _abort_manual_split_before_send(self, target_win: int, action) -> None:
        if not self.x11.window_exists(target_win):
            self._handle_window_destroyed(target_win)
            return
        if action.next_text:
            self.state.requeue_front(action.next_text)
        if action.text:
            self.state.requeue_front(action.text)
        self._sync_escape_grab()
        self._write_status()

    def _abort_relay_chunk(self, target_win: int, chunk: str | None) -> None:
        if not self.x11.window_exists(target_win):
            self._handle_window_destroyed(target_win)
            return
        if chunk:
            self.state.requeue_front(chunk)
        self._sync_escape_grab()
        self._write_status()

    def _restore_after_no_split(self, prior_text: str | None, prior_gen: int) -> None:
        if prior_text is not None:
            GLib.timeout_add(120, self._maybe_restore_clipboard, prior_text, prior_gen)

    def _send_first_and_fill_second(self, target_win: int, action) -> None:
        if not self._is_window_still_focused(target_win):
            self._abort_relay_chunk(target_win, action.next_text)
            self._paste_in_flight = False
            return

        def _do_send() -> bool:
            if not self._is_window_still_focused(target_win):
                self._abort_relay_chunk(target_win, action.next_text)
                self._paste_in_flight = False
                return False

            self._suppress_raw_send_count += 1
            self._suppress_raw_send_until = time.monotonic() + 0.5
            mods = ControlMask if self.config.send_key == "ctrl+enter" else 0
            self.x11.send_key_combo(mods, self._kc_return)
            GLib.timeout_add(
                self.config.relay_delay_ms,
                self._fill_second_chunk,
                target_win,
                action,
            )
            return False

        GLib.timeout_add(65, _do_send)

    def _fill_second_chunk(self, target_win: int, action) -> bool:
        if not self._is_window_still_focused(target_win):
            self._abort_relay_chunk(target_win, action.next_text)
            self._paste_in_flight = False
            return False

        self._set_clipboard_internal(action.next_text)
        self.notifier.show(
            f"已发送第 1/{action.total} 段，填入第 2/{action.total} 段",
            "按回车发送" + ("（最后一段）" if action.is_last else "下一段，Esc 取消"),
        )
        self._paste_chunk_into_window(
            target_win,
            on_abort=lambda: self._abort_relay_chunk(target_win, action.next_text),
        )
        return False

    def _on_raw_key(self, ev: RawKeyPressEvent) -> None:
        if ev.keycode not in (self._kc_return, self._kc_kp_return):
            return

        if self._suppress_raw_send_count > 0 and time.monotonic() <= self._suppress_raw_send_until:
            self._suppress_raw_send_count -= 1
            return
        self._suppress_raw_send_count = 0

        expected_mods = ControlMask if self.config.send_key == "ctrl+enter" else 0
        if ev.mods != expected_mods:
            return

        if not self.state.is_active or self._paste_in_flight:
            return

        if self._active_profile is None or not self._active_window:
            return

        action = self.state.handle_send_key(
            window_id=self._active_window,
            now=time.monotonic(),
            current_clip_gen=self._external_clip_gen,
        )

        if action.type == ActionType.IGNORE:
            return

        if action.type == ActionType.EXPIRED:
            self._disarm_expiry_timer()
            self._sync_escape_grab()
            self._write_status()
            self.notifier.show("长消息接力已超时清空")
            return

        if action.type == ActionType.COMPLETED:
            self._disarm_expiry_timer()
            self._sync_escape_grab()
            self._write_status()
            if action.restore_clipboard is not None:
                GLib.timeout_add(80, self._maybe_restore_clipboard, action.restore_clipboard, self._external_clip_gen)
            self.notifier.show(f"已全部发送 ({action.total}/{action.total})")
            return

        if action.type == ActionType.RELAY_NEXT and action.text is not None:
            self._paste_in_flight = True
            self._arm_expiry_timer()
            target_win = self._active_window
            self._write_status()
            GLib.timeout_add(
                self.config.relay_delay_ms,
                self._deliver_relay_chunk,
                target_win,
                action,
            )

    def _deliver_relay_chunk(self, target_win: int, action) -> bool:
        if not self._is_window_still_focused(target_win):
            self._abort_relay_chunk(target_win, action.text)
            self._paste_in_flight = False
            return False

        self._set_clipboard_internal(action.text)
        suffix = "（最后一段）" if action.is_last else "（按回车继续，Esc 取消）"
        self.notifier.show(f"第 {action.index}/{action.total} 段已填入", suffix)
        self._paste_chunk_into_window(
            target_win,
            on_abort=lambda: self._abort_relay_chunk(target_win, action.text),
        )
        return False

    # ------------------------------------------------------------------
    # Safe key release wait & synthetic Ctrl+V helpers
    # ------------------------------------------------------------------

    def _wait_keys_release_then(self, keycodes: tuple[int, ...], max_ms: int, callback) -> None:
        valid = tuple(kc for kc in keycodes if kc)
        if not valid or not self.x11.is_any_keycode_down(valid):
            callback()
            return

        deadline = time.monotonic() + (max_ms / 1000.0)

        def _poll() -> bool:
            if not self.x11.is_any_keycode_down(valid) or time.monotonic() >= deadline:
                callback()
                return False
            return True

        GLib.timeout_add(10, _poll)

    def _paste_chunk_into_window(
        self,
        target_win: int,
        *,
        clear_in_flight: bool = True,
        on_done=None,
        on_abort=None,
    ) -> None:
        if not self._is_window_still_focused(target_win):
            self._paste_in_flight = False
            if on_abort is not None:
                on_abort()
            return

        self._drain_x11_events()
        self._paste_seq += 1
        seq = self._paste_seq

        was_grabbed = self._grabbed_window == target_win
        if was_grabbed:
            self.x11.ungrab_key(target_win, self._kc_v, ControlMask)
            self.x11.xlib.XSync(self.x11.display, 0)

        completed = False

        def _regrab_ctrl_v() -> bool:
            if (
                seq == self._paste_seq
                and not self._paste_in_flight
                and self._grabbed_window == target_win
                and self.x11.window_exists(target_win)
            ):
                self.x11.grab_key(target_win, self._kc_v, ControlMask)
            return False

        def _complete_paste() -> bool:
            nonlocal completed
            if completed:
                return False
            completed = True
            if self._pending_paste_done is _complete_paste:
                self._pending_paste_done = None
            self._drain_x11_events()
            if clear_in_flight and seq == self._paste_seq:
                self._paste_in_flight = False
            if on_done is not None:
                on_done()
            if was_grabbed:
                GLib.timeout_add(20, _regrab_ctrl_v)
            if self.x11.has_pending():
                GLib.idle_add(self._drain_x11_events)
            return False

        self._pending_paste_done = _complete_paste
        self.x11.send_key_combo(ControlMask, self._kc_v)
        self.x11.xlib.XSync(self.x11.display, 0)
        GLib.timeout_add(60, _complete_paste)

    def _maybe_restore_clipboard(self, text: str, expected_gen: int) -> bool:
        if self._external_clip_gen == expected_gen and not self.state.is_active:
            self._set_clipboard_internal(text)
        return False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _on_signal(self) -> bool:
        self.loop.quit()
        return False

    def run(self) -> None:
        LOG.info("chat-relay daemon started (instance=%s, pid=%d)", self.instance_name, os.getpid())
        try:
            self.loop.run()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._disarm_expiry_timer()
        ctx = GLib.MainContext.default()
        for sid in (self._io_watch_id, self._sigint_id, self._sigterm_id):
            if sid and ctx.find_source_by_id(sid) is not None:
                GLib.source_remove(sid)
        self._io_watch_id = 0
        self._sigint_id = 0
        self._sigterm_id = 0
        if self._pending_source is not None:
            self._pending_source.destroy()
            self._pending_source = None
        self._ungrab_all()
        if self._internal_clip_owner is not None:
            self._internal_clip_owner.destroy()
            self._internal_clip_owner = None
        if self._watched_queue_window is not None:
            if self.x11.window_exists(self._watched_queue_window):
                self.x11.unwatch_window_destroy(self._watched_queue_window)
            self._watched_queue_window = None
        self.x11.close()
        if self.status_path.exists():
            try:
                self.status_path.unlink()
            except OSError:
                pass
        if self._lock_fp is not None:
            try:
                fcntl.flock(self._lock_fp.fileno(), fcntl.LOCK_UN)
                self._lock_fp.close()
            except OSError:
                pass
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            self._lock_fp = None


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Silent X11 long-message relay daemon for QQ/WeChat")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--instance-name", default="default", help="Instance name for lock/status isolation")
    parser.add_argument(
        "--extra-class",
        action="append",
        default=[],
        help="Additional target window rule: ClassName:max_chars:max_bytes",
    )
    parser.add_argument("--no-notify", action="store_true", help="Disable desktop notifications")
    parser.add_argument("--relay-delay-ms", type=int, default=None, help="Override relay paste delay (ms)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    Gtk.init([])
    config = load_config(
        args.config,
        create_if_missing=(args.config is None),
        extra_classes=args.extra_class,
        no_notify=args.no_notify,
        relay_delay_ms_override=args.relay_delay_ms,
    )
    try:
        daemon = ChatRelayDaemon(config, instance_name=args.instance_name)
    except RuntimeError as exc:
        LOG.error("%s", exc)
        return 1
    daemon.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
