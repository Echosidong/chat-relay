param(
    [switch]$NoAutostart,
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$InstallDir = Join-Path $env:LOCALAPPDATA "chat-relay"
$ConfigDir = Join-Path $env:APPDATA "chat-relay"
$ConfigPath = Join-Path $ConfigDir "config.json"
$RunRegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$RunValueName = "ChatRelay"

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null

# Stop any existing chat-relay instance gracefully first (cleans tray icon & _MEI temp dir)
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

$ExeCandidates = @(
    (Join-Path $ScriptDir "chat-relay.exe"),
    (Join-Path (Split-Path -Parent $ScriptDir) "dist\chat-relay.exe")
)
$SourceExe = $ExeCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1

$RepoRoot = Split-Path -Parent $ScriptDir
$ExampleConfigCandidates = @(
    (Join-Path $ScriptDir "config.example.json"),
    (Join-Path $RepoRoot "config.example.json")
)
$ExampleConfig = $ExampleConfigCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not (Test-Path $ConfigPath) -and $ExampleConfig) {
    Copy-Item -Force $ExampleConfig $ConfigPath
    Write-Host "已生成默认配置: $ConfigPath"
} else {
    Write-Host "保留已有配置: $ConfigPath"
}

$IconSource = Join-Path $ScriptDir "chat-relay.ico"
if (Test-Path $IconSource) {
    Copy-Item -Force $IconSource (Join-Path $InstallDir "chat-relay.ico")
}

if ($SourceExe) {
    $TargetExe = Join-Path $InstallDir "chat-relay.exe"
    Copy-Item -Force $SourceExe $TargetExe
    $AutostartCmd = "`"$TargetExe`""
    Write-Host "已安装独立程序: $TargetExe"
} else {
    $SrcDir = Join-Path $RepoRoot "src"
    if (-not (Test-Path (Join-Path $SrcDir "win_daemon.py"))) {
        throw "未找到 chat-relay.exe 或 src\win_daemon.py，请确认在解压包或仓库目录内运行。"
    }
    $PythonwCmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if (-not $PythonwCmd) {
        $PythonCmd = Get-Command python.exe -ErrorAction SilentlyContinue
        if (-not $PythonCmd) {
            throw "未检测到 Python 3。请从 GitHub Releases 下载免装 Python 的 chat-relay-windows-x64.zip，或先安装 Python 3.10+。"
        }
        $Runner = $PythonCmd.Source
    } else {
        $Runner = $PythonwCmd.Source
    }

    foreach ($f in @("config.py", "splitter.py", "state.py", "win32_backend.py", "win_daemon.py")) {
        Copy-Item -Force (Join-Path $SrcDir $f) (Join-Path $InstallDir $f)
    }
    $TargetScript = Join-Path $InstallDir "win_daemon.py"
    $AutostartCmd = "`"$Runner`" `"$TargetScript`""
    Write-Host "已安装源码运行环境: $InstallDir"
}

if (-not $NoAutostart) {
    if (-not (Test-Path $RunRegPath)) {
        New-Item -Path $RunRegPath -Force | Out-Null
    }
    Set-ItemProperty -Path $RunRegPath -Name $RunValueName -Value $AutostartCmd
    Write-Host "已注册当前用户开机自启动: $RunValueName"
}

# Create Start Menu shortcut so Windows Search can find and launch chat-relay
try {
    $StartMenuPrograms = [Environment]::GetFolderPath("Programs")
    $ShortcutPath = Join-Path $StartMenuPrograms "chat-relay.lnk"
    $WshShell = New-Object -ComObject WScript.Shell
    $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
    if ($SourceExe) {
        $Shortcut.TargetPath = Join-Path $InstallDir "chat-relay.exe"
        $Shortcut.Arguments = ""
    } else {
        $Shortcut.TargetPath = $Runner
        $Shortcut.Arguments = "`"$(Join-Path $InstallDir 'win_daemon.py')`""
    }
    $Shortcut.WorkingDirectory = $InstallDir
    $Shortcut.Description = "chat-relay 微信/QQ 过长消息自动分段接力"
    $InstalledIcon = Join-Path $InstallDir "chat-relay.ico"
    if (Test-Path $InstalledIcon) {
        $Shortcut.IconLocation = "$InstalledIcon,0"
    }
    $Shortcut.Save()
    Write-Host "已创建开始菜单快捷方式: $ShortcutPath"
} catch {
    Write-Warning "创建开始菜单快捷方式失败: $_"
}

if (-not $NoStart) {
    if ($SourceExe) {
        Start-Process -FilePath (Join-Path $InstallDir "chat-relay.exe")
    } else {
        Start-Process -FilePath $Runner -ArgumentList "`"$(Join-Path $InstallDir 'win_daemon.py')`""
    }
    Write-Host "chat-relay 已在后台启动（可在任务栏右下角托盘右键管理）。"
}
