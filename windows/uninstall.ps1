$ErrorActionPreference = "Stop"

$InstallDir = Join-Path $env:LOCALAPPDATA "chat-relay"
$ConfigDir = Join-Path $env:APPDATA "chat-relay"
$RunRegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$RunValueName = "ChatRelay"

Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class ChatRelayCloser {
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern IntPtr FindWindowW(string lpClassName, string lpWindowName);
    [DllImport("user32.dll")]
    public static extern bool PostMessageW(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
}
"@ -ErrorAction SilentlyContinue
$existingHwnd = [ChatRelayCloser]::FindWindowW("ChatRelayHiddenWnd_default", "chat-relay")
if ($existingHwnd -ne [IntPtr]::Zero) {
    [void][ChatRelayCloser]::PostMessageW($existingHwnd, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero)
    Start-Sleep -Milliseconds 400
}
Get-Process -Name "chat-relay" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*win_daemon.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 300

if (Test-Path $RunRegPath) {
    Remove-ItemProperty -Path $RunRegPath -Name $RunValueName -ErrorAction SilentlyContinue
}

$StartMenuShortcut = Join-Path ([Environment]::GetFolderPath("Programs")) "chat-relay.lnk"
if (Test-Path $StartMenuShortcut) {
    Remove-Item -Force $StartMenuShortcut -ErrorAction SilentlyContinue
}

if (Test-Path $InstallDir) {
    Remove-Item -Recurse -Force $InstallDir
}

Write-Host "已卸载 chat-relay 程序并移除开机自启动。"
if (Test-Path $ConfigDir) {
    Write-Host "配置文件已保留在 $ConfigDir，如需一并删除请手动移除。"
}
