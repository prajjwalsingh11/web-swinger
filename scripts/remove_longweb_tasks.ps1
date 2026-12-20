# Unregister WebSwinger Long-Web scheduled tasks (leaves daily swing tasks intact).
# Run manually in PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\scripts\remove_longweb_tasks.ps1

$ErrorActionPreference = "Continue"

foreach ($TaskName in @("WebSwinger_LongWeb_Nightly", "WebSwinger_LongWeb_SundayDigest")) {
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
