# chat-relay：Ubuntu 微信 / QQ 过长消息分段发送工具

适用于 Ubuntu X11 桌面的静默长消息自动分段接力工具，面向 Linux 微信、QQ 等存在单条消息长度限制的聊天客户端。

在目标聊天窗口内粘贴超长纯文本时，`chat-relay` 会按自然段落与标点边界切分内容，先填入第 1 段；之后每按一次回车发送当前段，程序会自动将下一段填入输入框，全部发完后静默恢复原有剪贴板。不依赖客户端插件，也不做无确认的自动连发。

## 工作方式

- 仅在活动窗口的 `WM_CLASS` 匹配目标应用时生效，其余软件完全无感。
- 粘贴触发：在微信或 QQ 输入框按 `Ctrl+V`，若剪贴板纯文本超过该应用的字符或 UTF-8 字节上限，则按段落、换行、句末标点、分句标点、空格的优先级自然切分，并先填入第 1 段。
- 回车接力：用户按回车发出当前段后，延迟短暂间隔自动填入下一段；`Shift+Enter` 换行和 `Ctrl+Enter` 均不误触发接力。
- 手动切分：如果长文本是手打或通过右键粘贴进输入框的，直接按 `Ctrl+Shift+Enter` 即可现场切分，自动发出第 1 段并将第 2 段填回输入框。
- 随时取消：接力进行中按 `Esc` 立即终止队列，不会把 `Esc` 透传给聊天窗口。
- 剪贴板保护：图片（`image/*`）、文件列表（`text/uri-list`）直接放行且不破坏现有队列；含 `text/html` 与纯文本的富文本按纯文本正常切分；接力途中若用户从外部复制了新内容，结束或取消时不会覆盖新剪贴板。

## 环境要求

- 操作系统：Ubuntu（GNOME X11 或其他支持 EWMH 的 X11 桌面环境）
- 显示协议：仅支持 X11（`echo "$XDG_SESSION_TYPE"` 应输出 `x11`），暂不支持 Wayland
- 运行依赖：Python 3.10+、PyGObject（GTK 3）、libX11、libXi（XInput2）、libXtst（XTest）

安装运行依赖：

```bash
sudo apt update
sudo apt install -y python3 python3-gi gir1.2-gtk-3.0 libx11-6 libxi6 libxtst6
```

如需运行完整隔离集成测试，另需安装：

```bash
sudo apt install -y xvfb openbox xdotool
```

## 安装与卸载

安装程序、CLI 与 `systemd` 用户服务：

```bash
git clone https://github.com/Echosidong/chat-relay.git
cd chat-relay
chmod +x install.sh uninstall.sh
./install.sh
```

脚本会将核心代码放入 `~/.local/share/chat-relay/`，将命令安装至 `~/.local/bin/chat-relay`，首次安装时生成默认配置 `~/.config/chat-relay/config.json`，并注册自启动服务 `chat-relay.service`。

卸载：

```bash
./uninstall.sh
```

卸载会移除程序文件与用户服务，默认保留 `~/.config/chat-relay/config.json`。

## 常用命令

```bash
chat-relay status                 # 查看服务状态、应用配置与当前队列
chat-relay start                  # 启动后台服务
chat-relay stop                   # 停止后台服务
chat-relay restart                # 修改配置后重启服务
chat-relay logs -n 50             # 查看运行日志
chat-relay config                 # 查看配置文件路径与内容
chat-relay test-split --app qq    # 从标准输入预览分段效果
```

前台调试运行（不影响默认实例）：

```bash
chat-relay run --instance-name debug --no-notify -v
```

## 配置说明

配置文件位于 `~/.config/chat-relay/config.json`，修改后执行 `chat-relay restart` 生效。默认配置如下：

```json
{
  "apps": {
    "wechat": {
      "wm_classes": ["wechat", "weixin"],
      "max_chars": 1800,
      "max_bytes": 4000
    },
    "qq": {
      "wm_classes": ["qq", "linuxqq"],
      "max_chars": 2500,
      "max_bytes": 7500
    }
  },
  "send_key": "enter",
  "relay_delay_ms": 150,
  "queue_timeout_sec": 180,
  "restore_clipboard": true,
  "notify": true,
  "manual_split_hotkey": "ctrl+shift+return"
}
```

主要字段含义：

- `apps.<name>.wm_classes`：目标窗口的 X11 `WM_CLASS` 名称列表（不区分大小写，可通过 `xprop WM_CLASS` 查看）。
- `apps.<name>.max_chars` / `max_bytes`：单段最大字符数与最大 UTF-8 字节数，任一超限即触发切分。如果特定版本的 QQ 报字数超限，可适当调低 `qq` 下的阈值（例如改为 `1500` / `4200`）。
- `send_key`：聊天软件的发送键，支持 `enter` 或 `ctrl+enter`。
- `relay_delay_ms`：发送当前段后自动填入下一段前的等待时间（毫秒）。
- `queue_timeout_sec`：队列空闲超时自动清空时间（秒）。
- `restore_clipboard`：接力完成或取消后是否恢复原始剪贴板内容。
- `notify`：是否发送轻量桌面提示通知。
- `manual_split_hotkey`：对输入框现有超长文本执行手动切分的快捷键。

## 测试

项目包含 18 项纯逻辑单元测试（分段器与状态机）以及 9 项隔离 X11 集成测试（在独立 `Xvfb` + `openbox` 会话中针对模拟窗口运行，不会触碰桌面真实聊天软件）：

```bash
python3 -m unittest discover -s tests -v
```

## 已知边界

- 仅支持 X11 会话，不适用于 Wayland 原生会话。
- 自动切分通过拦截 `Ctrl+V` 按键触发；使用鼠标右键菜单粘贴不会经过按键抓取，可在粘贴后按 `Ctrl+Shift+Enter` 手动切分。
- 恢复剪贴板仅针对纯文本场景，多媒体剪贴板原样放行不做接管。

## 协议

本项目基于 MIT 协议开源，详见 [LICENSE](LICENSE)。
