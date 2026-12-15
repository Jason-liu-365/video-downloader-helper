@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || (echo Please move this folder to a writable local drive. & pause & exit /b 1)
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONPATH="
set "PYTHONHOME="

if exist "runtime\python\python.exe" (
    set "RUN=runtime\python\python.exe"
    goto run
)

set "RUN=py -3.11"
%RUN% -c "import sys;assert sys.version_info >= (3,10)" >nul 2>&1 && goto run
set "RUN=py -3"
%RUN% -c "import sys;assert sys.version_info >= (3,10)" >nul 2>&1 && goto run
set "RUN=python"
%RUN% -c "import sys;assert sys.version_info >= (3,10)" >nul 2>&1 && goto run

echo [Tip] Python 3.10+ is required (Python 3.11 x64 recommended).
echo Download: https://www.python.org/downloads/windows/
echo Check "Add python.exe to PATH" during installation, then run this BAT again.
if /i "%~1"=="--check" exit /b 2
if /i "%~1"=="--no-open" exit /b 2
start "" "https://www.python.org/downloads/windows/"
pause
exit /b 2

:run
set "MODE="
if /i "%~1"=="--no-open" set "MODE=--no-open"
if /i "%~1"=="--check" set "MODE=--check"
if "%MODE%"=="" (
    "%RUN%" -B -X utf8 app.py --ensure-deps
)
"%RUN%" -B -X utf8 app.py %MODE%
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" if "%MODE%"=="" pause
popd
exit /b %RC%