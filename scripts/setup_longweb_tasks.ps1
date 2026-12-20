# Register unattended user-level Windows Scheduled Tasks for WebSwinger Long-Web (Multibagger Engine).
# Resolves repo root dynamically — no hardcoded user paths.
# Does NOT modify WebSwinger_MorningWatcher or WebSwinger_EveningDigest.
# Review and run manually in PowerShell after renaming/moving the repo folder:
#   powershell -ExecutionPolicy Bypass -File .\scripts\setup_longweb_tasks.ps1

$ErrorActionPreference = "Stop"

$ProjectDir = (Resolve-Path (Split-Path -Parent $PSScriptRoot)).Path
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"

if (-not (Test-Path $PythonExe)) {
    throw "Python venv not found at $PythonExe"
}

$NightlyCmd = "New-Item -ItemType Directory -Force -Path 'logs' | Out-Null; `$log = 'logs\longweb_nightly_' + (Get-Date -Format 'yyyy-MM-dd') + '.log'; & '$PythonExe' -u 'long_web\mb_scanner.py' --batch-size 40 *>> `$log"
$SundayCmd  = "New-Item -ItemType Directory -Force -Path 'logs' | Out-Null; `$log = 'logs\longweb_sunday_' + (Get-Date -Format 'yyyy-MM-dd') + '.log'; & '$PythonExe' -u 'long_web\mb_scanner.py' --batch-size 20 --send-weekly-digest *>> `$log"

# 1. Nightly Background Rotation: Mon-Sat at 20:30 IST
$NightlySettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

$NightlyAction = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -Command `"$NightlyCmd`"" `
    -WorkingDirectory $ProjectDir

$NightlyTrigger = New-ScheduledTaskTrigger `
    -Weekly `
    -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday, Saturday `
    -At "20:30"

Register-ScheduledTask `
    -TaskName "WebSwinger_LongWeb_Nightly" `
    -Action $NightlyAction `
    -Trigger $NightlyTrigger `
    -Settings $NightlySettings `
    -Description "WebSwinger Long-Web nightly rotating collector & scorer (Mon-Sat 20:30 IST)" `
    -Force | Out-Null

# 2. Sunday Weekly Telegram Dossier: Sunday at 10:00 IST
$SundaySettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)

$SundayAction = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -Command `"$SundayCmd`"" `
    -WorkingDirectory $ProjectDir

$SundayTrigger = New-ScheduledTaskTrigger `
    -Weekly `
    -DaysOfWeek Sunday `
    -At "10:00"

Register-ScheduledTask `
    -TaskName "WebSwinger_LongWeb_SundayDigest" `
    -Action $SundayAction `
    -Trigger $SundayTrigger `
    -Settings $SundaySettings `
    -Description "WebSwinger Long-Web Sunday weekly dossier & Telegram digest (Sun 10:00 IST)" `
    -Force | Out-Null

Write-Host "Registered WebSwinger Long-Web scheduled tasks:"
Get-ScheduledTask -TaskName "WebSwinger_LongWeb_*" -ErrorAction SilentlyContinue | Format-Table TaskName, State -AutoSize
