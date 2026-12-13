@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
set "PY="
py -3.12 -c "import sys" >nul 2>&1 && set "PY=py -3.12"
if not defined PY py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1 && set "PY=python"
if not defined PY (
    echo [!] 64-bit Python 3.10+ not found. Install Python 3.12 from https://www.python.org/ and tick "Add to PATH".
    pause >nul
    exit /b 2
)
echo Using %PY%   (extra options, e.g.  01_install.cmd --source tuna )
%PY% scripts\setup_live.py %*
set "RESULT=%ERRORLEVEL%"
echo.
echo Finished with exit code %RESULT%. Press any key to close this window.
pause >nul
exit /b %RESULT%
