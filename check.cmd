@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0test-feed.ps1"
if errorlevel 1 exit /b 1
python -B -m py_compile "%~dp0ui.py" "%~dp0round.py" "%~dp0test-ui.py"
if errorlevel 1 exit /b 1
python -B "%~dp0test-ui.py"
if errorlevel 1 exit /b 1
python -B "%~dp0tools\build-test-snapshot.py" --check
if errorlevel 1 exit /b 1
echo OK: check.cmd - все проверки прошли.
exit /b 0
