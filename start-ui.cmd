@echo off
setlocal
chcp 65001 >nul
rem Запуск локального интерфейса из каталога самого скрипта: раньше скрипт
rem жёстко cd /d D:\ai-queue и python D:\ai-queue\ui.py, поэтому из копии
rem проекта (и вообще вне D:\ai-queue) он падал с «не указан путь».
cd /d "%~dp0"

rem Корень очереди: уже заданная переменная окружения, затем D:\ai-queue,
rem затем каталог скрипта (самодостаточная локальная копия; runtime-каталоги
rem из него входят в .gitignore).
if defined AI_QUEUE_ROOT goto :run
if exist "D:\ai-queue" (
    set "AI_QUEUE_ROOT=D:\ai-queue"
) else (
    set "AI_QUEUE_ROOT=%~dp0"
)
:run
echo AI_QUEUE_ROOT=%AI_QUEUE_ROOT%
python "%~dp0ui.py"
endlocal
