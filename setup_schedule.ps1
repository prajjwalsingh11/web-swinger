# Convenience wrapper pointing to scripts\setup_web_tasks.ps1.
# Review and run manually in PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\scripts\setup_web_tasks.ps1

$TargetScript = Join-Path $PSScriptRoot "scripts\setup_web_tasks.ps1"
if (-not (Test-Path $TargetScript)) {
    throw "Expected script not found at $TargetScript"
}
Write-Host "Delegating to $TargetScript ..."
& $TargetScript
