@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [!] .venv not found. Please run 01_install.cmd first.
    pause >nul
    exit /b 2
)
".venv\Scripts\python.exe" -m xhs_research review-menu %*
set "RESULT=%ERRORLEVEL%"
echo.
echo Finished with exit code %RESULT%. Press any key to close this window.
pause >nul
exit /b %RESULT%
