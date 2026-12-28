@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
set "FAILS=0"
if not defined AI_QUEUE_ROOT (
    if exist "D:\ai-queue" (
        set "AI_QUEUE_ROOT=D:\ai-queue"
    ) else (
        set "AI_QUEUE_ROOT=%~dp0"
    )
)
if not defined DIALOG_GOOGLE_CDP_URL set "DIALOG_GOOGLE_CDP_URL=http://127.0.0.1:9222"

for %%F in (feed.ps1 agent-prompt.txt opencode.jsonc ui.py round.py) do (
    if exist "%AI_QUEUE_ROOT%\%%F" (
        echo [OK] %%F
    ) else (
        echo [FAIL] missing %%F in %AI_QUEUE_ROOT%
        set /a FAILS+=1
    )
)
for %%T in (python node opencode) do (
    where %%T >nul 2>&1
    if errorlevel 1 (
        echo [FAIL] %%T not found in PATH
        set /a FAILS+=1
    ) else (
        echo [OK] %%T found
    )
)
if exist "%TEMP%\chrome-aimode" (
    echo [OK] Chrome profile %TEMP%\chrome-aimode
) else (
    echo [WARN] Chrome profile %TEMP%\chrome-aimode not created yet
)
curl -fsS --max-time 2 "%DIALOG_GOOGLE_CDP_URL%/json/version" >nul 2>&1
if errorlevel 1 (
    echo [WARN] CDP %DIALOG_GOOGLE_CDP_URL% unreachable
) else (
    echo [OK] CDP %DIALOG_GOOGLE_CDP_URL% reachable
)
if !FAILS! gtr 0 exit /b 1
exit /b 0
