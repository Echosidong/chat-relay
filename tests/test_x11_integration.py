#!/usr/bin/env python3
"""Isolated X11 integration tests against ChatRelayTest mock window (never touches QQ/WeChat)."""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SHARE_DIR = TESTS_DIR.parent / "src"
sys.path.insert(0, str(SHARE_DIR))

if sys.platform == "linux":
    from daemon import runtime_paths  # noqa: E402
    from x11_backend import ControlMask, LockMask, Mod2Mask, ShiftMask, X11Backend  # noqa: E402
else:
    runtime_paths = None  # type: ignore[assignment]
    ControlMask = LockMask = Mod2Mask = ShiftMask = 0
    X11Backend = None  # type: ignore[assignment]


def _rpc(sock_path: Path, payload: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5.0)
        s.connect(str(sock_path))
        s.sendall(json.dumps(payload).encode("utf-8"))
        chunks = []
        while True:
            buf = s.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
        return json.loads(b"".join(chunks).decode("utf-8"))


def _pick_free_display() -> str:
    for disp in range(95, 195):
        if not Path(f"/tmp/.X11-unix/X{disp}").exists():
            return f":{disp}"
    raise RuntimeError("No free Xvfb display number found")


@unittest.skipUnless(sys.platform == "linux", "Linux X11 integration tests only")
class TestX11Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.TemporaryDirectory(prefix="chat-relay-test-")
        cls.sock_path = Path(cls.tmpdir.name) / "mock.sock"
        cls.instance_name = "qa"
        cls.lock_path, cls.status_path = runtime_paths(cls.instance_name)

        cls.display = _pick_free_display()
        cls.test_env = os.environ.copy()
        cls.test_env["DISPLAY"] = cls.display
        cls.test_env.pop("XAUTHORITY", None)
        # Ensure pure X11 focus/keys inside isolated Xvfb without host IBus interference
        cls.test_env.pop("GTK_IM_MODULE", None)
        cls.test_env.pop("XMODIFIERS", None)

        cls.xvfb_proc = subprocess.Popen(
            ["Xvfb", cls.display, "-screen", "0", "1024x768x24", "-nolisten", "tcp"],
            env=cls.test_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        sock_file = Path(f"/tmp/.X11-unix/X{cls.display.lstrip(':')}")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not sock_file.exists():
            if cls.xvfb_proc.poll() is not None:
                _, err = cls.xvfb_proc.communicate()
                raise RuntimeError(f"Xvfb failed to start: {err}")
            time.sleep(0.05)
        if not sock_file.exists():
            raise RuntimeError(f"Timed out waiting for Xvfb socket {sock_file}")

        cls.wm_proc = subprocess.Popen(
            ["openbox"],
            env=cls.test_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.25)

        cls.orig_display = os.environ.get("DISPLAY")
        cls.orig_xauth = os.environ.get("XAUTHORITY")
        os.environ["DISPLAY"] = cls.display
        os.environ.pop("XAUTHORITY", None)

        cls.mock_proc = subprocess.Popen(
            [sys.executable, str(TESTS_DIR / "mock_chat_app.py"), "--sock", str(cls.sock_path)],
            env=cls.test_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        deadline = time.monotonic() + 8.0
        cls.mock_xid = 0
        while time.monotonic() < deadline:
            if cls.mock_proc.poll() is not None:
                out, err = cls.mock_proc.communicate()
                raise RuntimeError(f"mock_chat_app exited prematurely: {out} {err}")
            if cls.sock_path.exists():
                try:
                    res = _rpc(cls.sock_path, {"cmd": "ping"})
                    if res.get("xid"):
                        cls.mock_xid = int(res["xid"])
                        break
                except OSError:
                    pass
            time.sleep(0.05)

        if not cls.mock_xid:
            raise RuntimeError("Timed out waiting for ChatRelayTest mock window")

        cls.x11 = X11Backend()
        cls.kc_v = cls.x11.keycode_from_keysym("v")
        cls.kc_return = cls.x11.keycode_from_keysym("Return")
        cls.kc_escape = cls.x11.keycode_from_keysym("Escape")
        cls.kc_caps = cls.x11.keycode_from_keysym("Caps_Lock")
        cls.kc_num = cls.x11.keycode_from_keysym("Num_Lock")

        cls.daemon_proc = subprocess.Popen(
            [
                sys.executable,
                str(SHARE_DIR / "daemon.py"),
                "--instance-name",
                cls.instance_name,
                "--extra-class",
                "ChatRelayTest:80:180",
                "--no-notify",
                "--relay-delay-ms",
                "150",
            ],
            env=cls.test_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        cls._focus_mock_window()

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if cls.daemon_proc.poll() is not None:
                out, err = cls.daemon_proc.communicate()
                raise RuntimeError(f"test daemon exited prematurely: {out} {err}")
            if cls.status_path.exists():
                try:
                    st = json.loads(cls.status_path.read_text(encoding="utf-8"))
                    if st.get("active_window") == cls.mock_xid and st.get("active_app"):
                        break
                except Exception:
                    pass
            time.sleep(0.05)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[str] | None) -> None:
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, "x11", None) is not None:
            cls.x11.close()
        for proc in (
            getattr(cls, "daemon_proc", None),
            getattr(cls, "mock_proc", None),
            getattr(cls, "wm_proc", None),
            getattr(cls, "xvfb_proc", None),
        ):
            cls._terminate_proc(proc)
        if getattr(cls, "orig_display", None) is None:
            os.environ.pop("DISPLAY", None)
        else:
            os.environ["DISPLAY"] = cls.orig_display
        if getattr(cls, "orig_xauth", None) is not None:
            os.environ["XAUTHORITY"] = cls.orig_xauth
        if getattr(cls, "tmpdir", None) is not None:
            cls.tmpdir.cleanup()
        for p in (getattr(cls, "status_path", None), getattr(cls, "lock_path", None)):
            if p is not None and p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    @classmethod
    def _focus_mock_window(cls) -> None:
        subprocess.run(["xdotool", "windowactivate", "--sync", str(cls.mock_xid)], env=cls.test_env, check=True)
        _rpc(cls.sock_path, {"cmd": "focus"})
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            active = cls.x11.get_active_window()
            classes = cls.x11.get_window_class(active)
            if active == cls.mock_xid and tuple(c.lower() for c in classes) == ("chatrelaytest", "chatrelaytest"):
                time.sleep(0.08)
                return
            time.sleep(0.05)
        raise AssertionError(
            f"Safety abort: active window {cls.x11.get_active_window()} != mock {cls.mock_xid}"
        )

    def _assert_mock_focused(self) -> None:
        active = self.x11.get_active_window()
        if active != self.mock_xid:
            self._focus_mock_window()
        classes = self.x11.get_window_class(self.x11.get_active_window())
        self.assertEqual(tuple(c.lower() for c in classes), ("chatrelaytest", "chatrelaytest"))

    def _wait_until(
        self,
        predicate,
        timeout: float = 4.0,
        desc: str = "condition",
        sock_path: Path | None = None,
    ) -> dict:
        target_sock = sock_path or self.sock_path
        deadline = time.monotonic() + timeout
        last_state: dict = {}
        while time.monotonic() < deadline:
            last_state = _rpc(target_sock, {"cmd": "get_state"})
            if predicate(last_state):
                return last_state
            time.sleep(0.04)
        self.fail(f"Timed out waiting for {desc}; last_state={last_state}")

    def _read_daemon_status(self) -> dict:
        if not self.status_path.exists():
            return {}
        try:
            return json.loads(self.status_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _wait_daemon_status(self, predicate, timeout: float = 4.0, desc: str = "daemon status") -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            last = self._read_daemon_status()
            if last and predicate(last):
                return last
            time.sleep(0.03)
        self.fail(f"Timed out waiting for {desc}; last_status={last}")

    def _wait_clipboard(self, expected: str, timeout: float = 2.0, sock_path: Path | None = None) -> None:
        target_sock = sock_path or self.sock_path
        deadline = time.monotonic() + timeout
        got = None
        while time.monotonic() < deadline:
            got = _rpc(target_sock, {"cmd": "get_clipboard"}).get("text")
            if got == expected:
                return
            time.sleep(0.05)
        self.assertEqual(got, expected)

    def _spawn_mock_window(
        self, name: str, wm_class: str = "ChatRelayTest"
    ) -> tuple[subprocess.Popen[str], Path, int]:
        sock = Path(self.tmpdir.name) / f"{name}.sock"
        proc = subprocess.Popen(
            [
                sys.executable,
                str(TESTS_DIR / "mock_chat_app.py"),
                "--sock",
                str(sock),
                "--title",
                f"Mock-{name}",
                "--wm-class",
                wm_class,
            ],
            env=self.test_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 8.0
        xid = 0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate()
                raise RuntimeError(f"mock {name} exited prematurely: {out} {err}")
            if sock.exists():
                try:
                    res = _rpc(sock, {"cmd": "ping"})
                    if res.get("xid"):
                        xid = int(res["xid"])
                        break
                except OSError:
                    pass
            time.sleep(0.04)
        if not xid:
            self._terminate_proc(proc)
            raise RuntimeError(f"Timed out waiting for mock window {name}")
        return proc, sock, xid

    def _close_proc(self, proc: subprocess.Popen[str] | None) -> None:
        self._terminate_proc(proc)

    def _focus_window(self, xid: int, sock_path: Path, expected_class: str = "chatrelaytest") -> None:
        subprocess.run(["xdotool", "windowactivate", "--sync", str(xid)], env=self.test_env, check=True)
        _rpc(sock_path, {"cmd": "focus"})
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            active = self.x11.get_active_window()
            classes = tuple(c.lower() for c in self.x11.get_window_class(active))
            if active == xid and classes == (expected_class, expected_class):
                time.sleep(0.08)
                return
            time.sleep(0.04)
        raise AssertionError(f"Failed to focus window 0x{xid:x}; active=0x{self.x11.get_active_window():x}")

    def _set_lock_mods(self, *, caps: bool, num: bool) -> None:
        cur = self.x11.query_modifiers()
        if bool(cur & LockMask) != caps:
            self.x11.send_key_combo(0, self.kc_caps)
        if bool(cur & Mod2Mask) != num:
            self.x11.send_key_combo(0, self.kc_num)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            now_mods = self.x11.query_modifiers()
            if bool(now_mods & LockMask) == caps and bool(now_mods & Mod2Mask) == num:
                time.sleep(0.05)
                return
            time.sleep(0.02)
        self.fail(f"Failed setting lock modifiers caps={caps} num={num}, got={hex(self.x11.query_modifiers())}")

    def setUp(self) -> None:
        self._focus_mock_window()
        _rpc(self.sock_path, {"cmd": "reset"})
        time.sleep(0.05)

    def test_short_paste_passthrough(self) -> None:
        self._assert_mock_focused()
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": "hello short msg"})
        time.sleep(0.08)

        self.x11.send_key_combo(ControlMask, self.kc_v)
        st = self._wait_until(lambda s: s["buffer"] == "hello short msg", desc="short paste")
        self.assertEqual(st["sent"], [])

        self.x11.send_key_combo(0, self.kc_return)
        st = self._wait_until(lambda s: len(s["sent"]) == 1, desc="short send")
        self.assertEqual(st["sent"], ["hello short msg"])
        self.assertEqual(st["buffer"], "")

    def test_oversized_paste_shift_enter_relay_and_clipboard_restore(self) -> None:
        self._assert_mock_focused()
        c1 = "第一段消息内容用来验证按自然段落自动切分并且每段不会超过字符与字节限制。"
        c2 = "第二段消息内容会在用户按下回车键之后自动接力填入输入框等待下一发。"
        c3 = "第三段也是最后一段消息内容全部发送完毕以后应当无感恢复用户的原始剪贴板。"
        full_text = f"{c1}\n\n{c2}\n\n{c3}"

        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
        time.sleep(0.1)

        # Ctrl+V pastes only chunk 1
        self.x11.send_key_combo(ControlMask, self.kc_v)
        st = self._wait_until(lambda s: s["buffer"] == c1, desc="chunk 1 pasted")
        self.assertEqual(st["sent"], [])

        # Shift+Return inserts newline without advancing relay queue
        self.x11.send_key_combo(ShiftMask, self.kc_return)
        st = self._wait_until(lambda s: s["buffer"] == c1 + "\n", desc="shift+enter newline")
        self.assertEqual(st["sent"], [])

        # Return sends chunk 1 and auto-fills chunk 2
        self.x11.send_key_combo(0, self.kc_return)
        st = self._wait_until(
            lambda s: len(s["sent"]) == 1 and s["buffer"] == c2,
            desc="chunk 1 sent and chunk 2 filled",
        )
        self.assertEqual(st["sent"], [c1 + "\n"])

        # Return sends chunk 2 and auto-fills chunk 3
        self.x11.send_key_combo(0, self.kc_return)
        st = self._wait_until(
            lambda s: len(s["sent"]) == 2 and s["buffer"] == c3,
            desc="chunk 2 sent and chunk 3 filled",
        )
        self.assertEqual(st["sent"], [c1 + "\n", c2])

        # Return sends chunk 3 and restores full_text to clipboard
        self.x11.send_key_combo(0, self.kc_return)
        st = self._wait_until(
            lambda s: len(s["sent"]) == 3 and s["buffer"] == "",
            desc="chunk 3 sent",
        )
        self.assertEqual(st["sent"], [c1 + "\n", c2, c3])

        deadline = time.monotonic() + 2.0
        restored = None
        while time.monotonic() < deadline:
            restored = _rpc(self.sock_path, {"cmd": "get_clipboard"}).get("text")
            if restored == full_text:
                break
            time.sleep(0.05)
        self.assertEqual(restored, full_text)

    def test_escape_cancels_queue_without_reaching_window(self) -> None:
        self._assert_mock_focused()
        c1 = "A" * 60
        c2 = "B" * 60
        full_text = f"{c1}\n\n{c2}"
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
        time.sleep(0.1)

        self.x11.send_key_combo(ControlMask, self.kc_v)
        self._wait_until(lambda s: s["buffer"] == c1, desc="chunk 1 pasted before cancel")

        self.x11.send_key_combo(0, self.kc_escape)
        time.sleep(0.15)
        st = _rpc(self.sock_path, {"cmd": "get_state"})
        self.assertEqual(st["escape_count"], 0)
        self.assertEqual(st["buffer"], c1)

        # Pressing Return now sends chunk 1 normally without filling chunk 2
        self.x11.send_key_combo(0, self.kc_return)
        st = self._wait_until(lambda s: len(s["sent"]) == 1, desc="manual send after cancel")
        time.sleep(0.2)
        st = _rpc(self.sock_path, {"cmd": "get_state"})
        self.assertEqual(st["sent"], [c1])
        self.assertEqual(st["buffer"], "")

    def test_manual_split_hotkey(self) -> None:
        self._assert_mock_focused()
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": "ORIGINAL_CLIPBOARD"})
        time.sleep(0.08)

        p1 = "手动输入的第一段长内容，长度接近八十字符上限，需要被自动切分出去。"
        p2 = "手动输入的第二段长内容，切分后会自动填入输入框等待用户按下回车。"
        _rpc(self.sock_path, {"cmd": "set_buffer", "text": f"{p1}\n\n{p2}"})
        time.sleep(0.05)

        self.x11.send_key_combo(ControlMask | ShiftMask, self.kc_return)
        st = self._wait_until(
            lambda s: len(s["sent"]) == 1 and s["buffer"] == p2,
            timeout=5.0,
            desc="manual split sent chunk 1 and filled chunk 2",
        )
        self.assertEqual(st["sent"], [p1])

        self.x11.send_key_combo(0, self.kc_return)
        st = self._wait_until(
            lambda s: len(s["sent"]) == 2 and s["buffer"] == "",
            desc="manual split sent chunk 2",
        )
        self.assertEqual(st["sent"], [p1, p2])

        deadline = time.monotonic() + 2.0
        restored = None
        while time.monotonic() < deadline:
            restored = _rpc(self.sock_path, {"cmd": "get_clipboard"}).get("text")
            if restored == "ORIGINAL_CLIPBOARD":
                break
            time.sleep(0.05)
        self.assertEqual(restored, "ORIGINAL_CLIPBOARD")

    def test_capslock_and_numlock_hotkeys(self) -> None:
        self._assert_mock_focused()
        c1 = "A" * 55
        c2 = "B" * 55
        full_text = f"{c1}\n\n{c2}"

        try:
            # 1. CapsLock ON: Ctrl+V -> Return -> Return + restore
            self._set_lock_mods(caps=True, num=False)
            _rpc(self.sock_path, {"cmd": "reset"})
            _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
            time.sleep(0.1)
            self.x11.send_key_combo(ControlMask, self.kc_v)
            self._wait_until(lambda s: s["buffer"] == c1, desc="capslock Ctrl+V")
            self.x11.send_key_combo(0, self.kc_return)
            self._wait_until(lambda s: len(s["sent"]) == 1 and s["buffer"] == c2, desc="capslock relay 2")
            self.x11.send_key_combo(0, self.kc_return)
            self._wait_until(lambda s: s["sent"] == [c1, c2] and s["buffer"] == "", desc="capslock done")
            self._wait_clipboard(full_text)

            # 2. NumLock ON: Ctrl+V -> Esc cancel
            self._set_lock_mods(caps=False, num=True)
            _rpc(self.sock_path, {"cmd": "reset"})
            _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
            time.sleep(0.1)
            self.x11.send_key_combo(ControlMask, self.kc_v)
            self._wait_until(lambda s: s["buffer"] == c1, desc="numlock Ctrl+V")
            self.x11.send_key_combo(0, self.kc_escape)
            self._wait_daemon_status(lambda st: not st["state"]["active"], desc="numlock Esc clears queue")
            st = _rpc(self.sock_path, {"cmd": "get_state"})
            self.assertEqual(st["escape_count"], 0)
            self._wait_clipboard(full_text)

            # 3. CapsLock + NumLock BOTH ON: Ctrl+V + Esc + Ctrl+Shift+Return
            self._set_lock_mods(caps=True, num=True)
            _rpc(self.sock_path, {"cmd": "reset"})
            _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
            time.sleep(0.1)
            self.x11.send_key_combo(ControlMask, self.kc_v)
            self._wait_until(lambda s: s["buffer"] == c1, desc="caps+num Ctrl+V")
            self.x11.send_key_combo(0, self.kc_escape)
            self._wait_daemon_status(lambda st: not st["state"]["active"], desc="caps+num Esc")
            self.assertEqual(_rpc(self.sock_path, {"cmd": "get_state"})["escape_count"], 0)

            _rpc(self.sock_path, {"cmd": "reset"})
            _rpc(self.sock_path, {"cmd": "set_clipboard", "text": "ORIG_LOCK_MANUAL"})
            _rpc(self.sock_path, {"cmd": "set_buffer", "text": full_text})
            time.sleep(0.08)
            self.x11.send_key_combo(ControlMask | ShiftMask, self.kc_return)
            self._wait_until(
                lambda s: s["sent"] == [c1] and s["buffer"] == c2,
                timeout=5.0,
                desc="caps+num Ctrl+Shift+Return",
            )
            self.x11.send_key_combo(0, self.kc_return)
            self._wait_until(lambda s: s["sent"] == [c1, c2] and s["buffer"] == "", desc="caps+num finish")
            self._wait_clipboard("ORIG_LOCK_MANUAL")
        finally:
            self._set_lock_mods(caps=False, num=False)

    def test_window_closed_mid_relay_cleans_queue_and_escape_grab(self) -> None:
        self._assert_mock_focused()
        c1 = "W" * 55
        c2 = "Z" * 55
        full_text = f"{c1}\n\n{c2}"

        temp_proc, temp_sock, temp_xid = self._spawn_mock_window("ephemeral")
        try:
            self._focus_window(temp_xid, temp_sock)
            self._wait_daemon_status(
                lambda st: st.get("active_window") == temp_xid and st.get("active_app") is not None,
                desc="daemon bound to ephemeral window",
            )
            _rpc(temp_sock, {"cmd": "set_clipboard", "text": full_text})
            time.sleep(0.1)
            self.x11.send_key_combo(ControlMask, self.kc_v)
            self._wait_until(lambda s: s["buffer"] == c1, desc="ephemeral pasted chunk 1", sock_path=temp_sock)
            self._wait_daemon_status(
                lambda st: st["state"]["active"] and st["state"]["queue_window_id"] == temp_xid,
                desc="daemon queue bound to ephemeral window",
            )

            # Abruptly close ephemeral window mid-relay
            self._close_proc(temp_proc)
            temp_proc = None

            self.assertIsNone(self.daemon_proc.poll(), "daemon crashed after target window closed")
            self._wait_daemon_status(
                lambda st: not st["state"]["active"] and st["state"]["queue_window_id"] is None,
                desc="queue cleaned after window destroyed",
            )

            self._focus_window(self.mock_xid, self.sock_path)
            self._wait_clipboard(full_text)

            # Escape must reach surviving mock window rather than being swallowed by dead queue
            self.x11.send_key_combo(0, self.kc_escape)
            self._wait_until(lambda s: s["escape_count"] == 1, desc="escape forwarded to surviving window")

            # Surviving window's grabs must remain intact (no BadWindow poisoning)
            _rpc(self.sock_path, {"cmd": "reset"})
            _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
            time.sleep(0.1)
            self.x11.send_key_combo(ControlMask, self.kc_v)
            self._wait_until(lambda s: s["buffer"] == c1, desc="surviving window still grabs Ctrl+V")
            self.x11.send_key_combo(0, self.kc_return)
            self._wait_until(lambda s: s["sent"] == [c1] and s["buffer"] == c2, desc="surviving relay 2")
            self.x11.send_key_combo(0, self.kc_return)
            self._wait_until(lambda s: s["sent"] == [c1, c2] and s["buffer"] == "", desc="surviving relay done")
        finally:
            self._close_proc(temp_proc)

    def test_shift_enter_ctrl_enter_no_trigger_and_fast_double_enter(self) -> None:
        self._assert_mock_focused()
        c1 = "1" * 55
        c2 = "2" * 55
        c3 = "3" * 55
        full_text = f"{c1}\n\n{c2}\n\n{c3}"

        # Part A: Shift+Enter & Ctrl+Enter must NOT advance queue
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
        time.sleep(0.1)
        self.x11.send_key_combo(ControlMask, self.kc_v)
        self._wait_until(lambda s: s["buffer"] == c1, desc="part A chunk 1")

        self.x11.send_key_combo(ShiftMask, self.kc_return)
        self.x11.send_key_combo(ShiftMask, self.kc_return)
        self.x11.send_key_combo(ControlMask, self.kc_return)
        time.sleep(0.35)
        st_a = _rpc(self.sock_path, {"cmd": "get_state"})
        ds_a = self._read_daemon_status()["state"]
        self.assertEqual(st_a["sent"], [])
        self.assertEqual(ds_a["current_index"], 1)
        self.assertEqual(ds_a["remaining_chunks"], 2)

        self.x11.send_key_combo(0, self.kc_escape)
        self._wait_daemon_status(lambda st: not st["state"]["active"], desc="part A cancelled")

        # Part B: Fast double-tap Enter (< relay_delay_ms=150ms, 40ms gap)
        _rpc(self.sock_path, {"cmd": "reset"})
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
        time.sleep(0.1)
        self.x11.send_key_combo(ControlMask, self.kc_v)
        self._wait_until(lambda s: s["buffer"] == c1, desc="part B chunk 1")

        self.x11.send_key_combo(0, self.kc_return)
        time.sleep(0.04)
        self.x11.send_key_combo(0, self.kc_return)
        self._wait_until(lambda s: s["buffer"] == c2, desc="part B chunk 2 without concat")
        time.sleep(0.12)
        ds_b = self._read_daemon_status()["state"]
        self.assertEqual(ds_b["current_index"], 2)
        self.assertEqual(ds_b["remaining_chunks"], 1)

        self.x11.send_key_combo(0, self.kc_return)
        self._wait_until(lambda s: s["buffer"] == c3, desc="part B chunk 3")
        self.x11.send_key_combo(0, self.kc_return)
        st_b = self._wait_until(lambda s: s["buffer"] == "" and c3 in s["sent"], desc="part B done")
        self._wait_daemon_status(lambda st: not st["state"]["active"], desc="part B daemon inactive")
        self.assertEqual([m for m in st_b["sent"] if m], [c1, c2, c3])

        # Part C: Double-tap Enter inside paste completion window (165ms > 150ms delay, < 200ms finish)
        _rpc(self.sock_path, {"cmd": "reset"})
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
        time.sleep(0.1)
        self.x11.send_key_combo(ControlMask, self.kc_v)
        self._wait_until(lambda s: s["buffer"] == c1, desc="part C chunk 1")

        self.x11.send_key_combo(0, self.kc_return)
        time.sleep(0.165)
        self.x11.send_key_combo(0, self.kc_return)
        time.sleep(0.25)

        st_c_mid = _rpc(self.sock_path, {"cmd": "get_state"})
        self.assertNotIn(c2 + c3, st_c_mid["buffer"])
        for msg in st_c_mid["sent"]:
            self.assertNotIn(c2 + c3, msg)

        for _ in range(4):
            ds_cur = self._read_daemon_status().get("state", {})
            st_cur = _rpc(self.sock_path, {"cmd": "get_state"})
            if not ds_cur.get("active") and st_cur["buffer"] == "":
                break
            self.x11.send_key_combo(0, self.kc_return)
            time.sleep(0.26)

        self._wait_daemon_status(lambda st: not st["state"]["active"], desc="part C daemon inactive")
        st_c = self._wait_until(lambda s: s["buffer"] == "", desc="part C buffer empty")
        self.assertEqual([m for m in st_c["sent"] if m], [c1, c2, c3])

    def test_clipboard_media_passthrough_html_split_and_external_copy_protection(self) -> None:
        self._assert_mock_focused()
        c1 = "M" * 55
        c2 = "N" * 55
        full_text = f"{c1}\n\n{c2}"

        # 4A: Start active queue, then paste image/png -> must pass through without harming queue
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
        time.sleep(0.1)
        self.x11.send_key_combo(ControlMask, self.kc_v)
        self._wait_until(lambda s: s["buffer"] == c1, desc="4A chunk 1")

        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR").decode("ascii")
        _rpc(self.sock_path, {"cmd": "set_clipboard_targets", "binary_targets": {"image/png": png_b64}})
        time.sleep(0.12)
        before_paste = _rpc(self.sock_path, {"cmd": "get_state"})["paste_count"]
        self.x11.send_key_combo(ControlMask, self.kc_v)
        self._wait_until(lambda s: s["paste_count"] >= before_paste + 1, desc="4A image/png passthrough")
        ds_4a = self._read_daemon_status()["state"]
        self.assertTrue(ds_4a["active"])
        self.assertEqual(ds_4a["remaining_chunks"], 1)

        # 4B: Paste text/uri-list + UTF8_STRING -> must also pass through without harming queue
        _rpc(
            self.sock_path,
            {
                "cmd": "set_clipboard_targets",
                "targets": {
                    "text/uri-list": "file:///tmp/demo.txt\r\n",
                    "UTF8_STRING": "file:///tmp/demo.txt",
                },
            },
        )
        time.sleep(0.12)
        before_paste_uri = _rpc(self.sock_path, {"cmd": "get_state"})["paste_count"]
        self.x11.send_key_combo(ControlMask, self.kc_v)
        self._wait_until(lambda s: s["paste_count"] >= before_paste_uri + 1, desc="4B uri-list passthrough")
        ds_4b = self._read_daemon_status()["state"]
        self.assertTrue(ds_4b["active"])
        self.assertEqual(ds_4b["remaining_chunks"], 1)

        # Finish remaining chunk 2 from 4A/4B
        _rpc(self.sock_path, {"cmd": "set_buffer", "text": c1})
        self.x11.send_key_combo(0, self.kc_return)
        self._wait_until(lambda s: s["sent"] == [c1] and s["buffer"] == c2, desc="4B relay chunk 2")
        self.x11.send_key_combo(0, self.kc_return)
        self._wait_until(lambda s: s["sent"] == [c1, c2] and s["buffer"] == "", desc="4B done")
        self._wait_daemon_status(lambda st: not st["state"]["active"], desc="4B inactive")

        # 4C: text/html + UTF8_STRING -> normal split, and external copy protects against restore overwrite
        _rpc(self.sock_path, {"cmd": "reset"})
        _rpc(
            self.sock_path,
            {
                "cmd": "set_clipboard_targets",
                "targets": {
                    "text/html": f"<p>{c1}</p><p>{c2}</p>",
                    "UTF8_STRING": full_text,
                },
            },
        )
        time.sleep(0.12)
        self.x11.send_key_combo(ControlMask, self.kc_v)
        self._wait_until(lambda s: s["buffer"] == c1, desc="4C html+utf8 split chunk 1")
        self.x11.send_key_combo(0, self.kc_return)
        self._wait_until(lambda s: s["sent"] == [c1] and s["buffer"] == c2, desc="4C chunk 2")

        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": "USER_NEW_COPY_DONE"})
        time.sleep(0.12)
        self.x11.send_key_combo(0, self.kc_return)
        self._wait_until(lambda s: s["sent"] == [c1, c2] and s["buffer"] == "", desc="4C completed")
        time.sleep(0.25)
        self._wait_clipboard("USER_NEW_COPY_DONE")

        # 4D: External copy during relay followed by Esc cancel must NOT overwrite new clipboard
        _rpc(self.sock_path, {"cmd": "reset"})
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
        time.sleep(0.1)
        self.x11.send_key_combo(ControlMask, self.kc_v)
        self._wait_until(lambda s: s["buffer"] == c1, desc="4D chunk 1")
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": "USER_NEW_COPY_CANCEL"})
        time.sleep(0.12)
        self.x11.send_key_combo(0, self.kc_escape)
        self._wait_daemon_status(lambda st: not st["state"]["active"], desc="4D cancelled")
        time.sleep(0.22)
        self._wait_clipboard("USER_NEW_COPY_CANCEL")
        self.assertEqual(_rpc(self.sock_path, {"cmd": "get_state"})["escape_count"], 0)

    def test_focus_switch_during_relay_delay_and_manual_split_edge_cases(self) -> None:
        self._assert_mock_focused()
        c1 = "F" * 55
        c2 = "G" * 55
        c3 = "H" * 55
        full_text = f"{c1}\n\n{c2}\n\n{c3}"

        # 5A: Focus switch inside relay_delay_ms (150ms) triggers requeue_front
        other_proc, other_sock, other_xid = self._spawn_mock_window("other")
        try:
            self._focus_window(self.mock_xid, self.sock_path)
            _rpc(self.sock_path, {"cmd": "set_clipboard", "text": full_text})
            time.sleep(0.1)
            self.x11.send_key_combo(ControlMask, self.kc_v)
            self._wait_until(lambda s: s["buffer"] == c1, desc="5A chunk 1")

            self.x11.send_key_combo(0, self.kc_return)
            subprocess.run(["xdotool", "windowactivate", "--sync", str(other_xid)], env=self.test_env, check=True)
            time.sleep(0.28)

            other_st = _rpc(other_sock, {"cmd": "get_state"})
            self.assertEqual(other_st["buffer"], "")
            self.assertEqual(other_st["sent"], [])

            main_st = _rpc(self.sock_path, {"cmd": "get_state"})
            self.assertEqual(main_st["buffer"], "")
            self.assertEqual(main_st["sent"], [c1])

            ds_5a = self._read_daemon_status()["state"]
            self.assertTrue(ds_5a["active"])
            self.assertEqual(ds_5a["current_index"], 1)
            self.assertEqual(ds_5a["remaining_chunks"], 2)

            # Switch back and resume cleanly
            self._focus_window(self.mock_xid, self.sock_path)
            self.x11.send_key_combo(0, self.kc_return)
            self._wait_until(lambda s: s["buffer"] == c2, desc="5A requeued chunk 2 filled")
            self.x11.send_key_combo(0, self.kc_return)
            self._wait_until(lambda s: s["buffer"] == c3, desc="5A chunk 3 filled")
            self.x11.send_key_combo(0, self.kc_return)
            st_5a_done = self._wait_until(lambda s: s["buffer"] == "" and c3 in s["sent"], desc="5A done")
            self._wait_daemon_status(lambda st: not st["state"]["active"], desc="5A inactive")
            self.assertEqual([m for m in st_5a_done["sent"] if m], [c1, c2, c3])
            self._wait_clipboard(full_text)
        finally:
            self._close_proc(other_proc)
            self._focus_window(self.mock_xid, self.sock_path)

        # 5B: Ctrl+Shift+Return on empty input box preserves clipboard and doesn't hang
        _rpc(self.sock_path, {"cmd": "reset"})
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": "KEEP_EMPTY_MANUAL"})
        time.sleep(0.08)
        self.x11.send_key_combo(ControlMask | ShiftMask, self.kc_return)
        time.sleep(0.55)
        st_5b = _rpc(self.sock_path, {"cmd": "get_state"})
        self.assertEqual(st_5b["buffer"], "")
        self.assertEqual(st_5b["sent"], [])
        self.assertFalse(self._read_daemon_status()["state"]["active"])
        self._wait_clipboard("KEEP_EMPTY_MANUAL")

        # 5C: Ctrl+Shift+Return on short text (NO_SPLIT) keeps text in box and restores clipboard
        _rpc(self.sock_path, {"cmd": "set_buffer", "text": "short manual input"})
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": "KEEP_NOSPLIT_MANUAL"})
        before_5c = _rpc(self.sock_path, {"cmd": "get_state"})["paste_count"]
        time.sleep(0.08)
        self.x11.send_key_combo(ControlMask | ShiftMask, self.kc_return)
        self._wait_until(
            lambda s: s["paste_count"] >= before_5c + 1 and s["buffer"] == "short manual input",
            desc="5C NO_SPLIT restored buffer",
        )
        time.sleep(0.20)
        st_5c = _rpc(self.sock_path, {"cmd": "get_state"})
        self.assertEqual(st_5c["sent"], [])
        self.assertFalse(self._read_daemon_status()["state"]["active"])
        self._wait_clipboard("KEEP_NOSPLIT_MANUAL")

        # 5D: Ctrl+Shift+Return on 3-chunk text relays all 3 chunks and restores original clipboard
        _rpc(self.sock_path, {"cmd": "reset"})
        _rpc(self.sock_path, {"cmd": "set_clipboard", "text": "KEEP_3PART_MANUAL"})
        _rpc(self.sock_path, {"cmd": "set_buffer", "text": full_text})
        time.sleep(0.08)
        self.x11.send_key_combo(ControlMask | ShiftMask, self.kc_return)
        self._wait_until(
            lambda s: s["sent"] == [c1] and s["buffer"] == c2,
            timeout=5.0,
            desc="5D manual split sent 1 and filled 2",
        )
        self.x11.send_key_combo(0, self.kc_return)
        self._wait_until(lambda s: s["sent"] == [c1, c2] and s["buffer"] == c3, desc="5D filled 3")
        self.x11.send_key_combo(0, self.kc_return)
        self._wait_until(lambda s: s["sent"] == [c1, c2, c3] and s["buffer"] == "", desc="5D sent 3")
        self._wait_clipboard("KEEP_3PART_MANUAL")


if __name__ == "__main__":
    unittest.main()
