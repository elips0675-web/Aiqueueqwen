@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

if not defined AI_QUEUE_ROOT (
    if exist "D:\ai-queue" (
        set "AI_QUEUE_ROOT=D:\ai-queue"
    ) else (
        set "AI_QUEUE_ROOT=%~dp0"
    )
)
if not defined DIALOG_GOOGLE_CDP_URL set "DIALOG_GOOGLE_CDP_URL=http://127.0.0.1:9222"

curl -fsS --max-time 2 "%DIALOG_GOOGLE_CDP_URL%/json/version" >nul 2>&1
if errorlevel 1 (
    start "" chrome.exe --remote-debugging-port=9222 --user-data-dir="%TEMP%\chrome-aimode"
)

echo AI_QUEUE_ROOT=%AI_QUEUE_ROOT%
echo DIALOG_GOOGLE_CDP_URL=%DIALOG_GOOGLE_CDP_URL%
python "%~dp0ui.py"
endlocal
