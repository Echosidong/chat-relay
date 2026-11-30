#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/chat-relay"
BIN_DIR="$HOME/.local/bin"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/chat-relay"
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

if ! command -v python3 >/dev/null 2>&1; then
    echo "缺少 python3，请先执行: sudo apt install python3"
    exit 1
fi

if ! python3 -c "import gi; gi.require_version('Gtk', '3.0'); gi.require_version('Gdk', '3.0'); from gi.repository import Gtk, Gdk, Gio, GLib" >/dev/null 2>&1; then
    echo "缺少 PyGObject / GTK3 依赖，请先执行:"
    echo "  sudo apt update && sudo apt install -y python3-gi gir1.2-gtk-3.0 libx11-6 libxi6 libxtst6"
    exit 1
fi

mkdir -p "$DATA_DIR" "$BIN_DIR" "$CONFIG_DIR" "$SYSTEMD_DIR"

install -m 644 "$REPO_DIR/src/config.py" "$DATA_DIR/config.py"
install -m 644 "$REPO_DIR/src/splitter.py" "$DATA_DIR/splitter.py"
install -m 644 "$REPO_DIR/src/state.py" "$DATA_DIR/state.py"
install -m 644 "$REPO_DIR/src/x11_backend.py" "$DATA_DIR/x11_backend.py"
install -m 755 "$REPO_DIR/src/daemon.py" "$DATA_DIR/daemon.py"

install -m 755 "$REPO_DIR/bin/chat-relay" "$BIN_DIR/chat-relay"
install -m 644 "$REPO_DIR/systemd/chat-relay.service" "$SYSTEMD_DIR/chat-relay.service"

if [ ! -f "$CONFIG_DIR/config.json" ]; then
    install -m 644 "$REPO_DIR/config.example.json" "$CONFIG_DIR/config.json"
    echo "已写入默认配置: $CONFIG_DIR/config.json"
else
    echo "保留已有配置: $CONFIG_DIR/config.json"
fi

if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    systemctl --user daemon-reload
    systemctl --user enable --now chat-relay.service
    echo "已启用并启动用户服务: chat-relay.service"
else
    echo "未检测到活动的 systemd 用户会话，可手动运行: $BIN_DIR/chat-relay run"
fi

case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *)
        echo "提示: $BIN_DIR 尚未加入 PATH，请将下面一行加入 ~/.bashrc 或 ~/.zshrc:"
        echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
        ;;
esac

echo "安装完成，可运行 chat-relay status 查看状态。"
