[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$DataRoot,
    [string]$AppRoot = (Join-Path $PSScriptRoot ".."),
    [string]$UvPath = "uv",
    [ValidateSet("cpu", "cuda")][string]$Device = "cpu",
    [ValidateSet("int8", "float32", "float16", "int8_float16")][string]$ComputeType = "int8"
)

$ErrorActionPreference = "Stop"
$dataDirectory = [IO.Path]::GetFullPath($DataRoot)
$applicationDirectory = [IO.Path]::GetFullPath($AppRoot)
$environmentFile = Join-Path $dataDirectory "candidate.env.ps1"
if (-not (Test-Path -LiteralPath $environmentFile -PathType Leaf)) {
    throw "An existing candidate.env.ps1 is required. Install the base candidate first."
}
if ($Device -eq "cpu" -and $ComputeType -notin @("int8", "float32")) {
    throw "CPU supports int8 or float32; choose a CUDA profile for float16."
}
$runtimeDirectory = Join-Path $dataDirectory "runtimes\whisperx"
$modelsDirectory = Join-Path $dataDirectory "models"
$pythonInstallationDirectory = Join-Path $dataDirectory "python-runtime"
$installer = Join-Path $applicationDirectory "deploy\install-whisperx-models.py"
$assertStopped = Join-Path $applicationDirectory "deploy\assert-candidate-stopped.ps1"
if (-not (Test-Path -LiteralPath (Join-Path $applicationDirectory "uv.lock") -PathType Leaf) -or
    -not (Test-Path -LiteralPath $installer -PathType Leaf) -or
    -not (Test-Path -LiteralPath $assertStopped -PathType Leaf)) {
    throw "The candidate source, lockfile, and WhisperX installer must exist in AppRoot."
}
# Reject both service and manual listeners before changing optional runtime dependencies.
& $assertStopped -EnvironmentFile $environmentFile
# Keep the optional runtime separate from the main service environment. Never clear an environment.
$existingRuntime = Get-Item -LiteralPath $runtimeDirectory -Force -ErrorAction SilentlyContinue
if ($null -ne $existingRuntime -and ($existingRuntime.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw "The optional runtime directory cannot be a link."
}
$savedEnvironment = @{}
foreach ($name in @("UV_PYTHON_INSTALL_DIR", "UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV")) {
    $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
}
try {
    $env:UV_PYTHON_INSTALL_DIR = $pythonInstallationDirectory
    $env:UV_PROJECT_ENVIRONMENT = $runtimeDirectory
    Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue
    Write-Host "Preparing a separate optional WhisperX runtime..."
    & $UvPath python install 3.12 --no-bin --no-registry
    if ($LASTEXITCODE -ne 0) { throw "Could not install the isolated Python runtime." }
    $managedPython = (& $UvPath python find 3.12 --managed-python --system --no-project --no-python-downloads | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $managedPython.StartsWith(
        $pythonInstallationDirectory.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase
    )) {
        throw "uv did not select Python from the candidate runtime directory."
    }
    & $UvPath sync --project $applicationDirectory --frozen --no-dev --no-editable --link-mode copy `
        --extra whisperx --python $managedPython --no-python-downloads
    if ($LASTEXITCODE -ne 0) { throw "Could not install locked optional WhisperX dependencies." }
    $python = Join-Path $runtimeDirectory "Scripts\python.exe"
    $installerArguments = @(
        "-I", "-X", "utf8", "-u", $installer,
        "--models-root", $modelsDirectory, "--device", $Device, "--compute-type", $ComputeType
    )
    $baseManifest = Join-Path $modelsDirectory "asr-pack.json"
    if (Test-Path -LiteralPath $baseManifest -PathType Leaf) {
        $installerArguments += @("--base-manifest", $baseManifest)
    }
    & $python @installerArguments
    if ($LASTEXITCODE -ne 0) { throw "WhisperX model delivery or offline preflight failed." }
}
finally {
    foreach ($name in $savedEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($name, $savedEnvironment[$name], "Process")
    }
}

function ConvertTo-Literal([string]$Value) {
    return "'" + $Value.Replace("'", "''") + "'"
}

$launcher = Join-Path $dataDirectory "launch-whisperx.ps1"
$launcherLines = @(
    '# Optional profile: stop the main candidate service before running this single-process launcher.'
    '$ErrorActionPreference = "Stop"'
    ('& ' + (ConvertTo-Literal $assertStopped) + ' -EnvironmentFile ' + (ConvertTo-Literal $environmentFile))
    ('. ' + (ConvertTo-Literal $environmentFile))
    ('$env:NEXT_MODELS_DIR = ' + (ConvertTo-Literal $modelsDirectory))
    ('$env:NEXT_ASR_MANIFEST = ' + (ConvertTo-Literal (Join-Path $modelsDirectory "whisperx-pack.json")))
    ('$env:NEXT_ASR_DEVICE = ' + (ConvertTo-Literal $Device))
    ('$env:NEXT_ASR_COMPUTE_TYPE = ' + (ConvertTo-Literal $ComputeType))
    ('Set-Location -LiteralPath ' + (ConvertTo-Literal $dataDirectory))
    ('& ' + (ConvertTo-Literal $python) + ' -I -X utf8 -u -m local_voice_transcriber')
    'exit $LASTEXITCODE'
)
$launcherLines | Set-Content -LiteralPath $launcher -Encoding utf8
Write-Host "WhisperX profile prepared and verified. The existing service and settings were not changed."
Write-Host "Optional launcher: $launcher"
Write-Host "Stop the main candidate service before using the optional launcher with the same data root."
