[CmdletBinding()]
param(
    [string]$Device = "NRF_EPD_7836",
    [int]$IntervalMinutes = 10,
    [string]$Page = "",
    [string]$Image = "",
    [string]$TaskSuffix = "",
    [string]$EpdBin = "",
    [switch]$NoIfChanged,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$TaskName = if ([string]::IsNullOrWhiteSpace($TaskSuffix)) { "EpdAiQuotaRefresh" } else { "EpdAiQuotaRefresh-$TaskSuffix" }
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed Scheduled Task: $TaskName"
    exit 0
}

if (-not [string]::IsNullOrWhiteSpace($Page) -and -not [string]::IsNullOrWhiteSpace($Image)) {
    throw "Cannot specify both -Page and -Image."
}

if ($IntervalMinutes -le 0) {
    throw "IntervalMinutes must be positive."
}

if ([string]::IsNullOrWhiteSpace($EpdBin)) {
    $VenvScreen = Join-Path $RepoDir ".venv\Scripts\epd-screen.exe"
    $VenvQuota = Join-Path $RepoDir ".venv\Scripts\epd-quota.exe"
    if (Test-Path $VenvScreen) {
        $EpdBin = $VenvScreen
    } elseif (Test-Path $VenvQuota) {
        $EpdBin = $VenvQuota
    } else {
        $Cmd = Get-Command "epd-screen" -ErrorAction SilentlyContinue
        if (-not $Cmd) {
            $Cmd = Get-Command "epd-quota" -ErrorAction SilentlyContinue
        }
        if ($Cmd) {
            $EpdBin = $Cmd.Source
        } else {
            throw "epd-quota / epd-screen executable not found. Create .venv and run: pip install -e ."
        }
    }
}

$ArgParts = @("--device", "`"$Device`"")
if (-not [string]::IsNullOrWhiteSpace($Page)) {
    $ArgParts += @("--page", "`"$Page`"")
} elseif (-not [string]::IsNullOrWhiteSpace($Image)) {
    $ArgParts += @("--image", "`"$Image`"")
}
if ($NoIfChanged) {
    $ArgParts += "--no-if-changed"
} else {
    $ArgParts += "--if-changed"
}
$Arguments = $ArgParts -join " "

$Action = New-ScheduledTaskAction -Execute $EpdBin -Argument $Arguments -WorkingDirectory $RepoDir
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration ([TimeSpan]::FromDays(3650))
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Host "Installed Scheduled Task '$TaskName'"
Write-Host "  Executable: $EpdBin"
Write-Host "  Arguments:  $Arguments"
Write-Host "  Interval:   every $IntervalMinutes minute(s)"
