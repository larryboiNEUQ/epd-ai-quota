[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Executable,

    [Parameter(Mandatory = $true)]
    [string]$WorkingDirectory,

    [Parameter(Mandatory = $true)]
    [string]$LogFile,

    [string[]]$Arguments = @(),

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArguments = @()
)

$ErrorActionPreference = "Stop"

$AllArguments = @($Arguments) + @($ExtraArguments)
$LogFile = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($LogFile)

$LogDir = Split-Path -Path $LogFile -Parent
if (-not [string]::IsNullOrWhiteSpace($LogDir) -and -not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

if (Test-Path -LiteralPath $LogFile) {
    $LogItem = Get-Item -LiteralPath $LogFile
    if ($LogItem.Length -gt 1048576) {
        Move-Item -LiteralPath $LogFile -Destination "$LogFile.1" -Force
    }
}

$StartTime = Get-Date
$StartIso = $StartTime.ToString("o")
$CmdPreview = if ($AllArguments.Count -gt 0) {
    "$Executable $($AllArguments -join ' ')"
} else {
    $Executable
}
"[$StartIso] START $CmdPreview" | Out-File -LiteralPath $LogFile -Append -Encoding utf8

$ExitCode = 1
$DidPush = $false
$PrevPreference = $ErrorActionPreference
try {
    Push-Location -LiteralPath $WorkingDirectory
    $DidPush = $true
    $ErrorActionPreference = "Continue"
    $global:LASTEXITCODE = $null
    & $Executable @AllArguments 2>&1 | Out-File -LiteralPath $LogFile -Append -Encoding utf8
    if ($null -ne $LASTEXITCODE) {
        $ExitCode = [int]$LASTEXITCODE
    } elseif ($?) {
        $ExitCode = 0
    } else {
        $ExitCode = 1
    }
} catch {
    "[$((Get-Date).ToString('o'))] LAUNCH_ERROR $($_.Exception.Message)" | Out-File -LiteralPath $LogFile -Append -Encoding utf8
    $ExitCode = 1
} finally {
    $ErrorActionPreference = $PrevPreference
    if ($DidPush) {
        Pop-Location
    }
}

$EndTime = Get-Date
$EndIso = $EndTime.ToString("o")
$ElapsedSeconds = ($EndTime - $StartTime).TotalSeconds
$ElapsedText = [string]::Format([System.Globalization.CultureInfo]::InvariantCulture, "{0:F1}s", $ElapsedSeconds)
"[$EndIso] END exit=$ExitCode elapsed=$ElapsedText" | Out-File -LiteralPath $LogFile -Append -Encoding utf8

exit $ExitCode
