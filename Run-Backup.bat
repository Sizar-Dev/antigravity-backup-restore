@echo off
chcp 65001 >nul
setlocal
set "PYTHONUTF8=1"
set "SCRIPT=%~dp0backup_antigravity.py"

if not exist "%SCRIPT%" (
    echo ERROR: backup_antigravity.py not found next to this launcher.
    pause
    exit /b 1
)

set "PY_CMD="
set "PYW_CMD="

py -3 -c "import sys; raise SystemExit(0 if sys.version_info[0]>=3 else 1)" >nul 2>&1
if %ERRORLEVEL%==0 (
    set "PY_CMD=py -3"
    where pyw >nul 2>&1 && set "PYW_CMD=pyw -3"
) else (
    python -c "import sys; raise SystemExit(0 if sys.version_info[0]>=3 else 1)" >nul 2>&1
    if %ERRORLEVEL%==0 (
        set "PY_CMD=python"
        where pythonw >nul 2>&1 && set "PYW_CMD=pythonw"
    )
)

if "%PY_CMD%"=="" (
    echo ERROR: Python 3 is not installed or not in PATH.
    echo Install Python 3 from https://www.python.org/downloads/ and check "Add Python to PATH".
    pause
    exit /b 1
)

REM Double-click (no arguments): launch large-text GUI cleanly without keeping a console window open
if "%~1"=="" (
    %PY_CMD% -c "import tkinter" >nul 2>&1
    if %ERRORLEVEL%==0 (
        if not "%PYW_CMD%"=="" (
            start "" %PYW_CMD% "%SCRIPT%" --gui
            exit /b 0
        )
    )
)

%PY_CMD% "%SCRIPT%" %*
set "RC=%ERRORLEVEL%"
echo.
if %RC%==0 (
    echo [DONE] Backup finished successfully.
) else if %RC%==3 (
    echo [CANCELLED] Backup stopped because Antigravity was still running or you quit.
) else (
    echo [FAILED] Backup exited with code %RC%. Check backup.log for details.
)
echo.
pause
exit /b %RC%
