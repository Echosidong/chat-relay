#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/chat-relay"
BIN_PATH="$HOME/.local/bin/chat-relay"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/chat-relay"
SERVICE_PATH="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/chat-relay.service"

if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    systemctl --user disable --now chat-relay.service >/dev/null 2>&1 || true
fi

rm -f "$SERVICE_PATH" "$BIN_PATH"
rm -rf "$DATA_DIR"

if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    systemctl --user daemon-reload || true
fi

echo "已卸载 chat-relay 程序与 systemd 用户服务。"
if [ -d "$CONFIG_DIR" ]; then
    echo "配置文件已保留在 $CONFIG_DIR，如需一并删除请手动移除。"
fi
