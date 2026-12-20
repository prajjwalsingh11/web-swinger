@echo off
setlocal enabledelayedexpansion

cd /d "%~dp0"
if not exist "logs" mkdir "logs"

for /f %%I in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set "LOG_DATE=%%I"
set "LOG_FILE=logs\%LOG_DATE%.log"

set "ARGS=%*"
if "%ARGS%"=="" set "ARGS=--days 3"

echo ================================================== >> "%LOG_FILE%"
echo [%DATE% %TIME%] Running web_digest.py %ARGS% >> "%LOG_FILE%"
echo ================================================== >> "%LOG_FILE%"

".\.venv\Scripts\python.exe" web_digest.py %ARGS% >> "%LOG_FILE%" 2>&1
set "EXIT_CODE=%ERRORLEVEL%"

echo [%DATE% %TIME%] Finished with exit code %EXIT_CODE% >> "%LOG_FILE%"
exit /b %EXIT_CODE%
