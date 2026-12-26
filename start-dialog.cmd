@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "CDP_PORT=9222"
set "CDP_PROFILE=%TEMP%\chrome-aimode"
set "DIALOG_GOOGLE_CDP_URL=http://127.0.0.1:%CDP_PORT%"
if not defined DIALOG_CLI_ORDER set "DIALOG_CLI_ORDER=google,ollama"
if not defined DIALOG_CLI_TURNS set "DIALOG_CLI_TURNS=4"

rem Проверяем, отвечает ли уже CDP на 127.0.0.1:9222
powershell -NoProfile -Command "try { Invoke-WebRequest -Uri 'http://127.0.0.1:%CDP_PORT%/json/version' -UseBasicParsing -TimeoutSec 1 | Out-Null; exit 0 } catch { exit 1 }"
if %errorlevel%==0 goto :after_chrome

set "CHROME_EXE="
for %%P in (
    "chrome.exe"
    "%ProgramFiles%\Google\Chrome\Application\chrome.exe"
    "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
    "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
) do (
    if not defined CHROME_EXE (
        if exist %%P set "CHROME_EXE=%%~P"
    )
)
if not defined CHROME_EXE (
    for /f "delims=" %%I in ('where chrome.exe 2^>nul') do (
        if not defined CHROME_EXE set "CHROME_EXE=%%I"
    )
)
if not defined CHROME_EXE (
    echo Не найден chrome.exe. Запустите Chrome вручную с --remote-debugging-port=%CDP_PORT% --user-data-dir="%CDP_PROFILE%".
    pause
    exit /b 1
)

if not exist "%CDP_PROFILE%" mkdir "%CDP_PROFILE%"
start "" "%CHROME_EXE%" --remote-debugging-port=%CDP_PORT% --user-data-dir="%CDP_PROFILE%"

rem Ждём готовности порта CDP (до 10 с)
powershell -NoProfile -Command "for ($i=0; $i -lt 20; $i++) { try { Invoke-WebRequest -Uri 'http://127.0.0.1:%CDP_PORT%/json/version' -UseBasicParsing -TimeoutSec 1 | Out-Null; exit 0 } catch { Start-Sleep -Milliseconds 500 } }; exit 1"

:after_chrome
echo DIALOG_GOOGLE_CDP_URL=%DIALOG_GOOGLE_CDP_URL%
if "%~1"=="" goto :start_ui

set "DLG_QUESTION=%~1"
shift
set "EXTRA_ARGS="
:collect_args
if "%~1"=="" goto :run_cli
set "EXTRA_ARGS=%EXTRA_ARGS% %1"
shift
goto :collect_args

:run_cli
if defined AI_QUEUE_ROOT (
    set "DLG_ROOT=%AI_QUEUE_ROOT%"
) else if exist "D:\ai-queue" (
    set "DLG_ROOT=D:\ai-queue"
) else (
    set "DLG_ROOT=%~dp0."
)
python -B "%~dp0round.py" --root "%DLG_ROOT%" dialog --question "%DLG_QUESTION%" --order "%DIALOG_CLI_ORDER%" --max-turns "%DIALOG_CLI_TURNS%"%EXTRA_ARGS%
exit /b %errorlevel%

:start_ui
call "%~dp0start-ui.cmd"
endlocal
