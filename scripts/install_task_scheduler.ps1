[CmdletBinding()]
param(
    [string]$Device = "NRF_EPD_7836",
    [int]$IntervalMinutes = 30,
    [string]$EpdBin = "",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$TaskName = "EpdAiQuotaRefresh"
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed Scheduled Task: $TaskName"
    exit 0
}

if ($IntervalMinutes -le 0) {
    throw "IntervalMinutes must be positive."
}

if ([string]::IsNullOrWhiteSpace($EpdBin)) {
    $VenvExe = Join-Path $RepoDir ".venv\Scripts\epd-quota.exe"
    if (Test-Path $VenvExe) {
        $EpdBin = $VenvExe
    } else {
        $Cmd = Get-Command "epd-quota" -ErrorAction SilentlyContinue
        if ($Cmd) {
            $EpdBin = $Cmd.Source
        } else {
            throw "epd-quota executable not found. Create .venv and run: pip install -e ."
        }
    }
}

$Action = New-ScheduledTaskAction -Execute $EpdBin -Argument "--device $Device" -WorkingDirectory $RepoDir
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration ([TimeSpan]::FromDays(3650))
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Host "Installed Scheduled Task '$TaskName'"
Write-Host "  Executable: $EpdBin"
Write-Host "  Device:     $Device"
Write-Host "  Interval:   every $IntervalMinutes minute(s)"
