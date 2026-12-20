@echo off
setlocal enabledelayedexpansion

cd /d "%~dp0"
if not exist "logs" mkdir "logs"

echo [WEBSWINGER] Starting live_watcher.py %*
".\.venv\Scripts\python.exe" -u web_swing\live_watcher.py %*
exit /b %ERRORLEVEL%
