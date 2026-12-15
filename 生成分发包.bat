@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"

set "RUN=runtime\python\python.exe"
if not exist "%RUN%" set "RUN=py -3.11"

"%RUN%" -B -X utf8 pack_release.py
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" (
    echo Press any key to close...
) else (
    echo Packaging failed! Press any key to close...
)
pause >nul
popd
exit /b %RC%