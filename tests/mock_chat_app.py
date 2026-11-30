#!/usr/bin/env python3
"""Isolated GTK3 mock chat window for chat-relay X11 integration tests."""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
from pathlib import Path

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402


class MockChatApp:
    def __init__(self, sock_path: Path, title: str = "ChatRelayTest Mock Window") -> None:
        self.sock_path = sock_path
        if self.sock_path.exists():
            self.sock_path.unlink()

        self.sent_messages: list[str] = []
        self.escape_count: int = 0
        self.paste_count: int = 0
        self.xid: int = 0
        self._clip_owner: Gtk.Invisible | None = None
        self._clip_payloads: dict[str, bytes] = {}

        self.window = Gtk.Window(title=title)
        self.window.set_default_size(460, 180)
        self.window.set_keep_above(True)
        self.window.connect("destroy", lambda *_: Gtk.main_quit())

        self.textview = Gtk.TextView()
        self.textview.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.textview.connect("key-press-event", self._on_key_press)
        self.textview.connect("paste-clipboard", self._on_paste_clipboard)
        self.buffer = self.textview.get_buffer()

        scroller = Gtk.ScrolledWindow()
        scroller.add(self.textview)
        self.window.add(scroller)

        self.clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)

        self.window.show_all()
        gdk_win = self.window.get_window()
        if gdk_win is not None:
            self.xid = int(gdk_win.get_xid())
        self.textview.grab_focus()

        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(self.sock_path))
        self.server.listen(8)
        self.server.setblocking(False)
        GLib.io_add_watch(self.server.fileno(), GLib.IO_IN, self._on_accept)

    def _on_paste_clipboard(self, _widget: Gtk.TextView) -> None:
        self.paste_count += 1

    def _on_selection_get(self, _widget: Gtk.Widget, sel_data: Gtk.SelectionData, _info: int, _time: int) -> None:
        target = sel_data.get_target()
        tname = target.name()
        data = self._clip_payloads.get(tname, b"")
        if tname in ("UTF8_STRING", "STRING", "TEXT") or tname.lower().startswith("text/plain"):
            sel_data.set_text(data.decode("utf-8", errors="replace"), -1)
        else:
            sel_data.set(target, 8, data)

    def _set_clipboard_targets(self, text_targets: dict[str, str], binary_targets: dict[str, str]) -> bool:
        if self._clip_owner is not None:
            self._clip_owner.destroy()
            self._clip_owner = None

        payloads: dict[str, bytes] = {}
        for k, v in text_targets.items():
            payloads[str(k)] = str(v).encode("utf-8")
        for k, v in binary_targets.items():
            payloads[str(k)] = base64.b64decode(v)
        self._clip_payloads = payloads

        inv = Gtk.Invisible()
        inv.realize()
        inv.connect("selection-get", self._on_selection_get)
        entries = [Gtk.TargetEntry.new(name, 0, idx) for idx, name in enumerate(payloads)]
        Gtk.selection_add_targets(inv, Gdk.SELECTION_CLIPBOARD, entries)
        ok = bool(Gtk.selection_owner_set(inv, Gdk.SELECTION_CLIPBOARD, Gdk.CURRENT_TIME))
        self._clip_owner = inv
        display = Gdk.Display.get_default()
        if display is not None:
            display.flush()
        return ok

    def _on_key_press(self, _widget: Gtk.TextView, event: Gdk.EventKey) -> bool:
        mods = event.state & (
            Gdk.ModifierType.SHIFT_MASK
            | Gdk.ModifierType.CONTROL_MASK
            | Gdk.ModifierType.MOD1_MASK
            | Gdk.ModifierType.SUPER_MASK
        )
        if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and mods == 0:
            text = self.buffer.get_text(
                self.buffer.get_start_iter(), self.buffer.get_end_iter(), True
            )
            self.sent_messages.append(text)
            self.buffer.set_text("")
            return True
        if event.keyval == Gdk.KEY_Escape:
            self.escape_count += 1
            return True
        return False

    def _on_accept(self, _fd: int, _cond: GLib.IOCondition) -> bool:
        conn, _ = self.server.accept()
        try:
            data = conn.recv(65536).decode("utf-8")
            req = json.loads(data) if data.strip() else {}
            resp = self._handle_cmd(req)
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        finally:
            conn.close()
        return True

    def _handle_cmd(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "ping":
            return {"ok": True, "xid": self.xid}
        if cmd == "focus":
            self.window.present_with_time(Gdk.CURRENT_TIME)
            self.textview.grab_focus()
            return {"ok": True, "xid": self.xid}
        if cmd == "get_state":
            buf_text = self.buffer.get_text(
                self.buffer.get_start_iter(), self.buffer.get_end_iter(), True
            )
            return {
                "ok": True,
                "xid": self.xid,
                "buffer": buf_text,
                "sent": list(self.sent_messages),
                "escape_count": self.escape_count,
                "paste_count": self.paste_count,
            }
        if cmd == "reset":
            self.sent_messages.clear()
            self.escape_count = 0
            self.paste_count = 0
            self.buffer.set_text("")
            return {"ok": True}
        if cmd == "set_buffer":
            self.buffer.set_text(str(req.get("text", "")))
            return {"ok": True}
        if cmd == "set_clipboard":
            self.clipboard.set_text(str(req.get("text", "")), -1)
            display = Gdk.Display.get_default()
            if display is not None:
                display.flush()
            return {"ok": True}
        if cmd == "set_clipboard_targets":
            ok = self._set_clipboard_targets(
                req.get("targets", {}) or {},
                req.get("binary_targets", {}) or {},
            )
            return {"ok": ok}
        if cmd == "get_clipboard":
            text = self.clipboard.wait_for_text()
            return {"ok": True, "text": text}
        if cmd == "quit":
            GLib.idle_add(Gtk.main_quit)
            return {"ok": True}
        return {"ok": False, "error": f"unknown cmd: {cmd}"}

    def run(self) -> None:
        try:
            Gtk.main()
        finally:
            if self._clip_owner is not None:
                self._clip_owner.destroy()
                self._clip_owner = None
            self.server.close()
            if self.sock_path.exists():
                self.sock_path.unlink()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sock", type=Path, required=True)
    parser.add_argument("--title", default="ChatRelayTest Mock Window")
    parser.add_argument("--wm-class", default="ChatRelayTest")
    args = parser.parse_args()

    GLib.set_prgname(args.wm_class.lower())
    Gdk.set_program_class(args.wm_class)
    Gtk.init([])
    app = MockChatApp(args.sock, title=args.title)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
