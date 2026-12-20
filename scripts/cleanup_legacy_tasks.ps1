# One-off cleanup script to remove legacy SwingEngine_* / SwingEngine-* scheduled tasks
# after migrating to the WebSwinger_* task names.
# Run manually in PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\scripts\cleanup_legacy_tasks.ps1

$ErrorActionPreference = "Continue"

$LegacyNames = @(
    "SwingEngine_MorningWatcher",
    "SwingEngine_EveningDigest",
    "SwingEngine_MB_Nightly",
    "SwingEngine_MB_SundayDigest",
    "SwingEngine-WeekdayEOD",
    "SwingEngine-Weekend"
)

foreach ($TaskName in $LegacyNames) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed legacy task: $TaskName"
    } else {
        Write-Host "Legacy task not found (skipped): $TaskName"
    }
}

Write-Host "Active WebSwinger_* tasks:"
Get-ScheduledTask -TaskName "WebSwinger_*" -ErrorAction SilentlyContinue | Format-Table TaskName, State -AutoSize
