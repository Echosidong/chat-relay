# chat-relay：微信 / QQ 过长消息自动分段接力工具

[![CI](https://github.com/Echosidong/chat-relay/actions/workflows/ci.yml/badge.svg)](https://github.com/Echosidong/chat-relay/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Echosidong/chat-relay)](https://github.com/Echosidong/chat-relay/releases/latest)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20%7C%20Linux%20X11-blue)](#该下载哪个版本windows-vs-linux)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

适用于 **Windows 10 / 11** 与 **Ubuntu (Linux X11)** 的轻量静默后台工具，解决微信、QQ 单条消息超长发不出去或被截断的问题。

平时在后台几乎零存在感，仅在焦点位于微信或 QQ 时生效：
- **粘贴触发**：按 `Ctrl+V` 粘贴超长纯文本时，自动按段落、换行、句末标点、分句标点、空格的优先级自然切分，先填入第 1 段；短文本、图片、文件原样放行。
- **回车接力**：你按一次 `Enter` 发出当前段，稍顿后下一段自动填进输入框，顺手继续按 `Enter` 即可（不做无确认的自动连发；`Shift+Enter` 换行不误触发）。
- **手打保底**：在输入框里手打超长时，按 `Ctrl+Shift+Enter` 现场拆分，自动先发第 1 段并将第 2 段填好等你继续发。
- **随时取消 & 剪贴板保护**：接力中途按 `Esc` 立刻终止剩余队列（且不关聊天窗口）；发完或取消后自动恢复原剪贴板，若中途你从外部复制了新内容则绝不覆盖。

---

## 该下载哪个版本？（Windows vs Linux）

| 你的系统 | 下载什么 | 依赖要求 | 默认支持客户端 | 详细说明 |
| :--- | :--- | :--- | :--- | :--- |
| **Windows 10 / 11 (x64)** | 前往 [**Releases 最新版本**](https://github.com/Echosidong/chat-relay/releases/latest) 下载 **`chat-relay-windows-x64.zip`**（推荐）<br>或克隆本仓库运行源码 | 打包版：**无任何依赖，解压双击即用**<br>源码版：Python 3.10+（零 `pip` 三方包） | 微信 4.0（`Weixin.exe`）、微信 3.x（`WeChat.exe`）、QQNT（`QQ.exe`）、TIM（`TIM.exe`） | [Windows 详细指南](windows/README.md) |
| **Linux (X11)**<br><sub>已实测：Ubuntu 24.04 LTS</sub> | `git clone` 本仓库，或从 [**Releases**](https://github.com/Echosidong/chat-relay/releases/latest) 下载 **`chat-relay-linux-x11.tar.gz`** | Python 3.10+、GTK 3 (`PyGObject`)、X11（暂不支持 Wayland）；其他主流发行版 X11 桌面通用 | Linux 原生微信、Linux QQ (QQNT) | 见下方 Linux 章节 |

---

## 一、Windows 10 / 11 安装与使用

### 方式 A：下载开箱即用包（推荐，免装 Python）

1. 打开 [**Releases 页面**](https://github.com/Echosidong/chat-relay/releases/latest) 下载 **`chat-relay-windows-x64.zip`** 并解压。
2. 直接双击 **`chat-relay.exe`** 启动：程序无控制台黑框，静默驻留在任务栏右下角托盘。
3. 右键托盘图标即可：**暂停/恢复**、**打开配置**、**热重载配置**、**查看日志目录**、**一键开关开机自启动**、**退出**。
4. 如希望将程序固定安装到 `%LOCALAPPDATA%\chat-relay` 并注册自启动，可在解压目录运行：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```

> 首次运行未签名的 `.exe` 若触发 Windows SmartScreen 提示，点「更多信息 → 仍要运行」即可；或直接改用下方源码方式零依赖运行。

### 方式 B：直接运行源码（零三方包）

```powershell
git clone https://github.com/Echosidong/chat-relay.git
cd chat-relay
```

- 直接启动（无黑框）：双击 `windows\start.bat`
- 安装并设置开机自启：`powershell -ExecutionPolicy Bypass -File .\windows\install.ps1`
- 卸载：`powershell -ExecutionPolicy Bypass -File .\windows\uninstall.ps1`

### Windows 电脑安全试跑（不给好友发测试消息）

先用系统记事本验证完整切分与回车接力手感：

```powershell
# 打包版
.\chat-relay.exe --instance-name test --extra-process notepad.exe:80:180

# 或源码版（带详细日志）
python src\win_daemon.py --instance-name test --extra-process notepad.exe:80:180 -v
```

打开记事本，复制超过 80 字的多段文本测试 `Ctrl+V` / `Enter` / `Shift+Enter` / `Esc` / `Ctrl+Shift+Enter`。确认没问题后，再切到微信「文件传输助手」或 QQ「我的电脑」里验证真实上限即可。更多细节见 [windows/README.md](windows/README.md)。

---

## 二、Linux (X11) 安装与使用

### 系统兼容性与环境要求

- **已完整实测环境**：**Ubuntu 24.04 LTS (GNOME X11)**（真机与 GitHub Actions CI 均已通过完整集成测试）。
- **其他 Linux 发行版**：核心代码不绑定 Ubuntu 私有接口，只要满足 **X11 桌面 + Python 3.10+ + GTK 3 (`PyGObject`) + `libX11`/`libXi`/`libXtst`**，Ubuntu 22.04 / Debian 12+ / Linux Mint / Arch / Fedora 等主流发行版的 X11 会话均可使用。
- **显示协议要求**：仅支持 **X11**（终端运行 `echo "$XDG_SESSION_TYPE"` 应输出 `x11`），暂不支持 Wayland；若 Ubuntu/Fedora 默认进入 Wayland，请在登录界面右下角齿轮切换为 `Xorg` / `X11` 会话。
- **安装运行依赖**：
  - **Ubuntu / Debian / Mint**：
    ```bash
    sudo apt update
    sudo apt install -y python3 python3-gi gir1.2-gtk-3.0 libx11-6 libxi6 libxtst6
    ```
  - **Arch Linux / Manjaro**：
    ```bash
    sudo pacman -S --needed python python-gobject gtk3 libx11 libxi libxtst
    ```
  - **Fedora**：
    ```bash
    sudo dnf install -y python3 python3-gobject gtk3 libX11 libXi libXtst
    ```
- **桌面自启说明**：`install.sh` 通过 `systemd --user` 的 `graphical-session.target` 注册自启动（GNOME / KDE / Xfce 等完整桌面开箱可用）；若使用 i3 / Openbox 等不含 `graphical-session.target` 的轻量窗口管理器，可将 `chat-relay run` 加入对应窗口管理器的启动脚本。
- **隔离集成测试额外依赖**（可选，以 Ubuntu/Debian 为例）：`sudo apt install -y xvfb openbox xdotool`

### 安装与卸载

从 GitHub 克隆（或解压 `chat-relay-linux-x11.tar.gz`）后执行：

```bash
git clone https://github.com/Echosidong/chat-relay.git
cd chat-relay
chmod +x install.sh uninstall.sh
./install.sh
```

脚本会将核心代码安装至 `~/.local/share/chat-relay/`，命令安装至 `~/.local/bin/chat-relay`，初始化配置 `~/.config/chat-relay/config.json`，并注册自启动用户服务 `chat-relay.service`。

卸载（保留配置文件）：

```bash
./uninstall.sh
```

### Linux 常用命令

```bash
chat-relay status                 # 查看服务状态、应用配置与当前队列
chat-relay start                  # 启动后台服务
chat-relay stop                   # 停止后台服务
chat-relay restart                # 修改配置后重启服务
chat-relay logs -n 50             # 查看运行日志
chat-relay config                 # 查看配置文件路径与内容
chat-relay test-split --app qq    # 从标准输入预览分段效果
```

---

### 如何升级到新版本（自动保留配置）

- **Windows 10 / 11**：下载最新 `chat-relay-windows-x64.zip` 解压，直接重新运行 `install.ps1`（或先从托盘右键退出旧程序再覆盖 `chat-relay.exe`）。脚本会自动停止旧进程并保留 `%APPDATA%\chat-relay\config.json`。
- **Linux (Ubuntu X11)**：拉取最新代码（或解压最新 `chat-relay-linux-x11.tar.gz`）后重新执行 `./install.sh`，会自动覆盖程序文件、保留 `~/.config/chat-relay/config.json` 并重启用户服务。

---

## 三、统一配置说明（双端通用）

- **Windows 配置路径**：`%APPDATA%\chat-relay\config.json`（托盘右键可直接打开，改完右键「重新加载配置」即生效）
- **Linux 配置路径**：`~/.config/chat-relay/config.json`（改完执行 `chat-relay restart` 生效）

默认配置（[config.example.json](config.example.json)）：

```json
{
  "apps": {
    "wechat": {
      "wm_classes": ["wechat", "weixin"],
      "process_names": ["weixin.exe", "wechat.exe"],
      "window_classes": [],
      "max_chars": 1800,
      "max_bytes": 4000
    },
    "qq": {
      "wm_classes": ["qq", "linuxqq"],
      "process_names": ["qq.exe", "tim.exe"],
      "window_classes": [],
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

字段说明：
- `wm_classes`：Linux X11 下精确匹配的窗口 `WM_CLASS`（可通过 `xprop WM_CLASS` 查看）。
- `process_names` / `window_classes`：Windows 下匹配的前台进程名（不区分大小写）或 Win32 窗口类名。
- `max_chars` / `max_bytes`：单段最大字符数与最大 UTF-8 字节数，任一超限即触发切分；如某版本客户端限制更严，可按需调低。
- `send_key`：聊天软件发送键，支持 `enter` 或 `ctrl+enter`。
- `relay_delay_ms`：发出当前段后自动填入下一段前的等待时间（毫秒）。
- `queue_timeout_sec`：队列空闲超时自动清空时间（秒）。
- `restore_clipboard`：接力完成或取消后是否恢复原始剪贴板内容。
- `notify`：是否展示轻量提示（Linux 为可替换 D-Bus 通知，Windows 为静音托盘气泡）。
- `manual_split_hotkey`：对输入框现有超长文本执行现场切分的快捷键。

---

## 四、项目结构与双端版本管理

Linux 与 Windows 共用同一套核心切分算法、接力状态机与配置模型，仅在系统底层事件与剪贴板层各自采用原生实现：

```text
chat-relay/
├── src/
│   ├── config.py             # [共用] 跨平台配置加载与目标窗口匹配
│   ├── splitter.py           # [共用] 字符 + UTF-8 字节边界自然分段器
│   ├── state.py              # [共用] 无平台依赖的接力队列状态机
│   ├── x11_backend.py        # [Linux] X11 / XI2 / XTest 底层封装
│   ├── daemon.py             # [Linux] GLib + GTK3 守护进程
│   ├── win32_backend.py      # [Windows] Win32 键盘钩子 / 剪贴板 / SendInput / 托盘封装
│   └── win_daemon.py         # [Windows] Windows 10/11 无黑框守护进程与系统托盘
├── bin/chat-relay            # [Linux] CLI 管理入口
├── systemd/                  # [Linux] systemd --user 服务单元
├── install.sh / uninstall.sh # [Linux] 一键安装与卸载脚本
├── windows/                  # [Windows] install.ps1 / uninstall.ps1 / start.bat / PyInstaller spec / 图标与文档
├── tests/                    # 跨平台单元测试 + Linux Xvfb 集成测试 + Windows Win32 冒烟测试
└── .github/workflows/        # CI（双平台自动测试）与 Release（打 tag 自动构建发布双端发行包）
```

---

## 五、测试与自动化构建

在仓库根目录运行全量测试（会自动按当前操作系统跳过另一平台的专属测试）：

```bash
# Linux
python3 -m unittest discover -s tests -v

# Windows
python -m unittest discover -s tests -v
```

每次推送 `main` 分支都会触发 GitHub Actions 在 `ubuntu-latest` 和 `windows-latest` 上同步跑测试并验证 Windows `.exe` 打包；推送 `v*` 标签（如 `v0.2.0`）会自动生成并发布双端发行包到 GitHub Releases。

---

## 六、已知边界

- **Linux**：仅支持 X11，暂不支持 Wayland；如果宿主机有 `barriers` 等跨机键鼠工具在切到远端屏幕时独占 X11 键盘，本地窗口本身不接收按键，切回本地后即恢复正常。
- **Windows**：如果微信或 QQ 是以“管理员身份”启动的，普通用户权限运行的 `chat-relay` 会受 Windows UIPI 安全隔离限制而无法向其发送粘贴按键，正常普通权限运行微信/QQ 即可；支持 Barrier / Synergy 等远程键鼠输入。
- **输入法预编辑**：正在用中文输入法组词未上屏时，建议先完成选词上屏后再按回车接力，以免误触发送。
- **客户端兼容性**：不注入客户端进程，不依赖 Hook 微信/QQ 内部接口，因此极低风险；若极个别客户端版本对超长单段限制更严，适当调低 `config.json` 中对应应用的 `max_chars` / `max_bytes` 即可。

## License

[MIT](LICENSE)
