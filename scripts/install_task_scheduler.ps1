[CmdletBinding()]
param(
    [string]$Device = "NRF_EPD_7836",
    [int]$IntervalMinutes = 30,
    [string]$Page = "",
    [string]$Image = "",
    [string]$TaskSuffix = "",
    [string]$EpdBin = "",
    [string]$LogFile = "",
    [switch]$NoIfChanged,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$TaskName = if ([string]::IsNullOrWhiteSpace($TaskSuffix)) { "EpdAiQuotaRefresh" } else { "EpdAiQuotaRefresh-$TaskSuffix" }
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$RunnerPy = Join-Path $PSScriptRoot "run_scheduled_refresh.py"
$RunnerScript = Join-Path $PSScriptRoot "run_scheduled_refresh.ps1"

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

if ([string]::IsNullOrWhiteSpace($LogFile)) {
    $LogFile = Join-Path $env:LOCALAPPDATA "epd-ai-quota\logs\$TaskName.log"
}

$PythonWBin = $null
$EpdDir = Split-Path $EpdBin -Parent
if (-not [string]::IsNullOrWhiteSpace($EpdDir)) {
    $Candidate = Join-Path $EpdDir "pythonw.exe"
    if (Test-Path -LiteralPath $Candidate) {
        $PythonWBin = $Candidate
    }
}
if (-not $PythonWBin) {
    $VenvPythonW = Join-Path $RepoDir ".venv\Scripts\pythonw.exe"
    if (Test-Path -LiteralPath $VenvPythonW) {
        $PythonWBin = $VenvPythonW
    }
}
if (-not $PythonWBin) {
    $PythonWBin = (Get-Command "pythonw.exe" -ErrorAction SilentlyContinue).Source
}

function Format-CliToken {
    param([string]$Value)
    $escaped = $Value -replace '"', '\"'
    return "`"$escaped`""
}

$ArgTokens = @("--device", (Format-CliToken $Device))
if (-not [string]::IsNullOrWhiteSpace($Page)) {
    $ArgTokens += @("--page", (Format-CliToken $Page))
} elseif (-not [string]::IsNullOrWhiteSpace($Image)) {
    $ArgTokens += @("--image", (Format-CliToken $Image))
}
if ($NoIfChanged) {
    $ArgTokens += "--no-if-changed"
} else {
    $ArgTokens += "--if-changed"
}

if ((Test-Path -LiteralPath $RunnerPy) -and -not [string]::IsNullOrWhiteSpace($PythonWBin)) {
    $LauncherBin = $PythonWBin
    $RunnerPath = $RunnerPy
    $ActionArgParts = @(
        (Format-CliToken $RunnerPy),
        "--executable", (Format-CliToken $EpdBin),
        "--working-dir", (Format-CliToken $RepoDir),
        "--log-file", (Format-CliToken $LogFile),
        "--"
    ) + $ArgTokens
} else {
    if (-not (Test-Path -LiteralPath $RunnerScript)) {
        throw "Scheduled refresh runner script not found: $RunnerScript"
    }
    $PwshCmd = Get-Command "pwsh" -ErrorAction SilentlyContinue
    $LauncherBin = if ($PwshCmd) {
        $PwshCmd.Source
    } else {
        $WinPsCmd = Get-Command "powershell.exe" -ErrorAction SilentlyContinue
        if ($WinPsCmd) { $WinPsCmd.Source } else { "powershell.exe" }
    }
    $RunnerPath = $RunnerScript
    $ActionArgParts = @(
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle", "Hidden",
        "-ExecutionPolicy", "Bypass",
        "-File", (Format-CliToken $RunnerScript),
        "-Executable", (Format-CliToken $EpdBin),
        "-WorkingDirectory", (Format-CliToken $RepoDir),
        "-LogFile", (Format-CliToken $LogFile),
        "-Arguments"
    ) + $ArgTokens
}
$ActionArguments = $ActionArgParts -join " "

$Action = New-ScheduledTaskAction -Execute $LauncherBin -Argument $ActionArguments -WorkingDirectory $RepoDir
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration ([TimeSpan]::FromDays(3650))
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -Priority 4 `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Host "Installed Scheduled Task '$TaskName'"
Write-Host "  Launcher:   $LauncherBin"
Write-Host "  Runner:     $RunnerPath"
Write-Host "  Executable: $EpdBin"
Write-Host "  Arguments:  $($ArgTokens -join ' ')"
Write-Host "  Log file:   $LogFile"
Write-Host "  Interval:   every $IntervalMinutes minute(s)"
