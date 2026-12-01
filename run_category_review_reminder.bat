@echo off
setlocal

rem Task Scheduler entry point: emails each engineer their IPS issues awaiting category review.
rem SMTP settings come from .env in this folder; a non-empty SMTP_* environment variable overrides it, a blank one does not.
rem Extra arguments are passed through, e.g. --dry-run or --to-override you@intel.com

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%" || (
    echo [ERROR] Failed to change directory to %SCRIPT_DIR%
    exit /b 1
)

set "LOG_DIR=%SCRIPT_DIR%logs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set "TS=%%i"
if "%TS%"=="" set "TS=%DATE:~0,4%%DATE:~5,2%%DATE:~8,2%_%TIME:~0,2%%TIME:~3,2%%TIME:~6,2%"
set "LOG_FILE=%LOG_DIR%\category_review_reminder_%TS%.log"

echo [INFO] ===== Category review reminder start %DATE% %TIME% =====>>"%LOG_FILE%"
echo [INFO] Args: %*>>"%LOG_FILE%"

rem Skip quietly when the VPN is down so the scheduled task does not report a failure.
set "DB_HOST=10-108-27-113.dbaas.intel.com"
ping -n 1 -w 3000 "%DB_HOST%" >nul 2>&1
if errorlevel 1 (
    echo [WARN] Cannot reach %DB_HOST% - VPN may be down. Skipping run.>>"%LOG_FILE%"
    exit /b 0
)

set "PY_EXE=python"
if exist "%SCRIPT_DIR%.venv\Scripts\python.exe" set "PY_EXE=%SCRIPT_DIR%.venv\Scripts\python.exe"

"%PY_EXE%" category_review_reminder.py %* >>"%LOG_FILE%" 2>&1
set "EXIT_CODE=%ERRORLEVEL%"

>>"%LOG_FILE%" echo [INFO] Exit code: %EXIT_CODE%
>>"%LOG_FILE%" echo [INFO] ===== Category review reminder end =====
exit /b %EXIT_CODE%
