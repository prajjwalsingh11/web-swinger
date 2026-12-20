# Register unattended user-level Windows Scheduled Tasks for WebSwinger (Daily Swing Engine).
# Resolves repo root dynamically — no hardcoded user paths.
# Review and run manually in PowerShell after renaming/moving the repo folder:
#   powershell -ExecutionPolicy Bypass -File .\scripts\setup_web_tasks.ps1

$ErrorActionPreference = "Stop"

$ProjectDir = (Resolve-Path (Split-Path -Parent $PSScriptRoot)).Path
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"

if (-not (Test-Path $PythonExe)) {
    throw "Python venv not found at $PythonExe"
}

$WatcherCmd = "New-Item -ItemType Directory -Force -Path 'logs' | Out-Null; `$log = 'logs\watcher_' + (Get-Date -Format 'yyyy-MM-dd') + '.log'; & '$PythonExe' -u 'web_swing\live_watcher.py' *>> `$log"
$DigestCmd  = "New-Item -ItemType Directory -Force -Path 'logs' | Out-Null; `$log = 'logs\digest_' + (Get-Date -Format 'yyyy-MM-dd') + '.log'; & '$PythonExe' -u 'web_digest.py' --days 3 *>> `$log"

# 1. Morning Live Watcher: Mon-Fri at 09:10 IST (sleeps quietly until 09:30 filter, stops after 15:25)
$WatcherSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 7)

$WatcherAction = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -Command `"$WatcherCmd`"" `
    -WorkingDirectory $ProjectDir

$WatcherTrigger = New-ScheduledTaskTrigger `
    -Weekly `
    -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday `
    -At "09:10"

Register-ScheduledTask `
    -TaskName "WebSwinger_MorningWatcher" `
    -Action $WatcherAction `
    -Trigger $WatcherTrigger `
    -Settings $WatcherSettings `
    -Description "WebSwinger live watcher + Telegram command bot (Mon-Fri 09:10-15:25 IST)" `
    -Force | Out-Null

# 2. Evening EOD Digest: Mon-Fri at 20:00 IST
$DigestSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)

$DigestAction = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -Command `"$DigestCmd`"" `
    -WorkingDirectory $ProjectDir

$DigestTrigger = New-ScheduledTaskTrigger `
    -Weekly `
    -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday `
    -At "20:00"

Register-ScheduledTask `
    -TaskName "WebSwinger_EveningDigest" `
    -Action $DigestAction `
    -Trigger $DigestTrigger `
    -Settings $DigestSettings `
    -Description "WebSwinger EOD digest, chart generator & AI grader (Mon-Fri 20:00 IST)" `
    -Force | Out-Null

Write-Host "Registered WebSwinger daily tasks:"
Get-ScheduledTask -TaskName "WebSwinger_*" -ErrorAction SilentlyContinue | Format-Table TaskName, State -AutoSize
