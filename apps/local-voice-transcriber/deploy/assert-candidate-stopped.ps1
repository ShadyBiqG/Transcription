[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$EnvironmentFile
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path -LiteralPath $EnvironmentFile -PathType Leaf)) {
    throw "The candidate environment file is missing."
}
# Reading the trusted operator configuration must not change the caller's environment.
$savedNextSettings = @{}
Get-ChildItem Env:NEXT_* | ForEach-Object { $savedNextSettings[$_.Name] = $_.Value }
try {
    . $EnvironmentFile
    $service = Get-Service -Name "TranscriptionNextCandidateService" -ErrorAction SilentlyContinue
    if ($null -ne $service -and $service.Status -ne "Stopped") {
        throw "Stop TranscriptionNextCandidateService before preparing or starting the optional profile."
    }
    $port = 8010
    if (-not [string]::IsNullOrWhiteSpace($env:NEXT_PORT)) {
        if (-not [int]::TryParse($env:NEXT_PORT, [ref]$port) -or $port -lt 1 -or $port -gt 65535) {
            throw "The configured candidate port is invalid."
        }
    }
    # Uses .NET instead of Get-NetTCPConnection, which may require elevated CIM access.
    # If listener enumeration is unavailable, its exception aborts preparation/startup.
    $listeners = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    if (@($listeners | Where-Object { $_.Port -eq $port }).Count -ne 0) {
        throw "Candidate port $port is in use. Stop the existing candidate process before continuing."
    }
}
finally {
    $settingNames = @($savedNextSettings.Keys) + @(Get-ChildItem Env:NEXT_* | ForEach-Object { $_.Name })
    foreach ($name in ($settingNames | Select-Object -Unique)) {
        [Environment]::SetEnvironmentVariable($name, $savedNextSettings[$name], "Process")
    }
}
