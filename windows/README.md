# chat-relay Windows 10 / 11 使用说明

适用于 Windows 10 / 11 的微信与 QQ 过长消息自动分段接力工具。纯原生 Win32 API 实现，无后台黑框，托盘常驻，零三方依赖。

默认自动识别以下客户端（普通权限运行即可）：
- 微信 4.0+（`Weixin.exe`）与 微信 3.x（`WeChat.exe`），自动避开小程序容器 `WeChatAppEx.exe`
- QQNT（`QQ.exe`）与 TIM（`TIM.exe`）

---

## 方式一：免装 Python，直接下载打包版（推荐）

1. 打开项目的 [GitHub Releases 最新版本](https://github.com/Echosidong/chat-relay/releases/latest)，下载 **`chat-relay-windows-x64.zip`** 并解压。
2. 直接双击 **`chat-relay.exe`** 启动，任务栏右下角会出现青绿色小图标（可能收纳在 `^` 折叠托盘里）。
3. **如需安装到固定目录并开机自启**：右键包内 `install.ps1` → 选择“使用 PowerShell 运行”，或在 PowerShell 中执行：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```
   也可以不跑脚本，直接在右下角托盘图标上右键勾选 **「开机自动启动」**。

> **关于 Windows SmartScreen 提示**：由于独立 `.exe` 没有购买商业代码签名证书，首次双击时 Windows 可能弹出“Windows 已保护你的电脑”，点击 **「更多信息」→「仍要运行」** 即可。如果你更倾向完全透明运行，直接用下面的方式二源码启动即可。

---

## 方式二：源码直接运行（需 Python 3.10+，无需 `pip install`）

Windows 版完全基于 Python 标准库与系统自带 Win32 DLL，不需要安装任何第三方 Python 包：

```powershell
git clone https://github.com/Echosidong/chat-relay.git
cd chat-relay
```

- 临时试跑（无黑框）：双击 `windows\start.bat`
- 安装到 `%LOCALAPPDATA%\chat-relay` 并注册开机自启：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\windows\install.ps1
  ```
- 卸载（保留配置文件）：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\windows\uninstall.ps1
  ```

---

## 怎么用

1. 在微信或 QQ 聊天输入框里正常按 **`Ctrl+V`** 粘贴超长文本：
   - 没超过上限的短消息、图片、文件：直接原样放行，无任何感知。
   - 超过上限的纯文本：自动按段落/换行/标点拆成多段，先填入第 1 段。
2. 按 **`Enter`** 发送第 1 段，约 150ms 后第 2 段会自动填进输入框；继续按 **`Enter`** 直到全部发完，最后自动恢复你原本复制的剪贴板。
   - `Shift+Enter` 换行和 `Ctrl+Enter` 不会误触发下一段。
   - 中途想停：按 **`Esc`** 立刻取消剩余分段（不会关闭微信/QQ 窗口）。
3. 如果长文本是自己在输入框里手打的，直接按 **`Ctrl+Shift+Enter`** 现场切分：自动先发第 1 段并把第 2 段填好。

### 托盘右键菜单

在右下角 `chat-relay` 图标上右键可以：
- 查看当前运行/接力状态
- 暂停监听 / 恢复监听
- 打开配置文件（`%APPDATA%\chat-relay\config.json`）
- 修改配置后免重启热加载（「重新加载配置」）
- 打开日志目录（`%LOCALAPPDATA%\chat-relay\chat-relay.log`）
- 开关开机自动启动
- 退出程序

---

## 安全测试方法（不用给好友发测试消息）

拿到 Windows 电脑上首次测试时，建议先用系统记事本 `notepad.exe` 设一个很小的阈值验证完整流程：

- 打包版：
  ```powershell
  .\chat-relay.exe --instance-name test --extra-process notepad.exe:80:180
  ```
- 源码版（带控制台调试日志）：
  ```powershell
  python src\win_daemon.py --instance-name test --extra-process notepad.exe:80:180 -v
  ```

打开记事本，复制一段超过 80 字的多段长文本，在记事本里按 `Ctrl+V` → `Enter` → `Shift+Enter` → `Enter` → `Esc` → `Ctrl+Shift+Enter` 验证手感。确认无误后，再到微信的「文件传输助手」或 QQ 的「我的电脑」里测试真实长文即可。

---

## 常见问题

- **在微信/QQ 里粘贴长文本没反应？**
  1. 检查微信或 QQ 是不是“以管理员身份运行”的。受 Windows UIPI 安全机制限制，普通权限运行的 `chat-relay` 无法向管理员权限窗口发送粘贴按键，正常普通权限启动微信/QQ 即可。
  2. 如果微信或 QQ 使用了非默认进程名，打开 `%APPDATA%\chat-relay\config.json` 将对应进程名加入 `process_names`，然后在托盘右键点击「重新加载配置」。
- **跨机键鼠共享（如 Barrier / Synergy）能用吗？**
  可以。Windows 版仅跳过自身 `SendInput` 打标（`dwExtraInfo`）的合成按键，不会误拦 Barrier / 远程桌面注入的键盘事件。
- **如何调整分段字数上限？**
  双击托盘图标（或右键点「打开配置文件」）修改 `wechat` / `qq` 下的 `max_chars` 与 `max_bytes`，保存后右键「重新加载配置」立即生效。
