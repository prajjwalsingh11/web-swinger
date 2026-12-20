# Unregister WebSwinger daily swing scheduled tasks (leaves Long-Web tasks intact).
# Run manually in PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\scripts\remove_web_tasks.ps1

$ErrorActionPreference = "Continue"

foreach ($TaskName in @("WebSwinger_MorningWatcher", "WebSwinger_EveningDigest")) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task: $TaskName"
    } else {
        Write-Host "Task not found (skipped): $TaskName"
    }
}

Write-Host "Remaining WebSwinger_* tasks:"
Get-ScheduledTask -TaskName "WebSwinger_*" -ErrorAction SilentlyContinue | Format-Table TaskName, State -AutoSize
