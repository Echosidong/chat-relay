@echo off
chcp 65001 >nul
setlocal
set "SCRIPT_DIR=%~dp0"
set "DAEMON=%SCRIPT_DIR%..\src\win_daemon.py"

where pythonw.exe >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw.exe "%DAEMON%" %*
    exit /b 0
)

where pyw.exe >nul 2>&1
if %errorlevel%==0 (
    start "" pyw.exe -3 "%DAEMON%" %*
    exit /b 0
)

echo [chat-relay] 未找到 Python 3 (pythonw.exe / pyw.exe)。
echo 如不想安装 Python，请前往 GitHub Releases 下载免安装版 chat-relay-windows-x64.zip。
pause
exit /b 1
