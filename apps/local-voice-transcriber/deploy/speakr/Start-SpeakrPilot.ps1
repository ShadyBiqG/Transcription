#Requires -Version 7.2
[CmdletBinding(DefaultParameterSetName = 'Start')]
param(
    [Parameter(ParameterSetName = 'HuggingFace')]
    [switch] $SetHuggingFaceToken,

    [Parameter(Mandatory, ParameterSetName = 'Kimi')]
    [ValidatePattern('^[a-zA-Z0-9._-]+$')]
    [string] $KimiModel,

    [Parameter(Mandatory, ParameterSetName = 'OpenAI')]
    [ValidatePattern('^[a-zA-Z0-9._-]+$')]
    [string] $OpenAIModel,

    [Parameter(ParameterSetName = 'ShowAdmin')]
    [switch] $ShowAdminPassword
)

$ErrorActionPreference = 'Stop'
$localDirectory = Join-Path $PSScriptRoot '.local'
$nemoArchiveName = 'nemo-speech-0.3.0-linux-x86_64-cpu.tar.gz'
$nemoArchive = Join-Path $PSScriptRoot "asr/$nemoArchiveName"
$nemoArchiveHash = '255f12b722ab15b2a38a51cf125d56e3fa97058b528f7e895b39d6a473deb06e'
$adminPath = Join-Path $localDirectory 'admin.clixml'
$sessionPath = Join-Path $localDirectory 'session.clixml'
$databasePath = Join-Path $localDirectory 'database.clixml'
$hfPath = Join-Path $localDirectory 'huggingface.clixml'
$kimiPath = Join-Path $localDirectory 'kimi.clixml'
$openaiPath = Join-Path $localDirectory 'openai.clixml'

if ($ShowAdminPassword) {
    $admin = Import-Clixml -LiteralPath $adminPath
    Write-Host 'Login email: admin@example.com'
    Write-Host "Password: $($admin.GetNetworkCredential().Password)"
    return
}

New-Item -Path $localDirectory -ItemType Directory -Force | Out-Null
if (!(Test-Path -LiteralPath $nemoArchive)) {
    $cachedArchive = Join-Path $localDirectory "nemotron-linux/$nemoArchiveName"
    if (Test-Path -LiteralPath $cachedArchive) {
        Copy-Item -LiteralPath $cachedArchive -Destination $nemoArchive
    } else {
        $url = "https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v0.3.0/$nemoArchiveName"
        Invoke-WebRequest -Uri $url -OutFile $nemoArchive
    }
}
if ((Get-FileHash -LiteralPath $nemoArchive -Algorithm SHA256).Hash -ne $nemoArchiveHash) {
    throw 'Nemotron runtime archive checksum mismatch. Remove the archive and retry.'
}
if (!(Test-Path -LiteralPath $adminPath)) {
    $password = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(24))
    [PSCredential]::new('admin', (ConvertTo-SecureString $password -AsPlainText -Force)) |
        Export-Clixml -LiteralPath $adminPath
}
foreach ($secretPath in $sessionPath, $databasePath) {
    if (!(Test-Path -LiteralPath $secretPath)) {
        $randomSecret = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
        ConvertTo-SecureString $randomSecret -AsPlainText -Force | Export-Clixml -LiteralPath $secretPath
    }
}

if ($SetHuggingFaceToken) {
    $token = Read-Host 'Hugging Face Read token' -AsSecureString
    if ((ConvertFrom-SecureString $token -AsPlainText) -notmatch '^hf_[a-zA-Z0-9]+$') {
        throw 'Expected a Hugging Face token starting with hf_.'
    }
    $token | Export-Clixml -LiteralPath $hfPath
    Write-Host 'Hugging Face token saved with Windows DPAPI.'
    return
}
if ($KimiModel) {
    if (Test-Path -LiteralPath $openaiPath) {
        throw 'OpenAI credentials are already configured. Remove the saved provider only when intentionally switching.'
    }
    $key = Read-Host 'Moonshot API key' -AsSecureString
    if ($key.Length -eq 0) { throw 'Moonshot API key is empty.' }
    [PSCredential]::new($KimiModel, $key) | Export-Clixml -LiteralPath $kimiPath
}
if ($OpenAIModel) {
    if (Test-Path -LiteralPath $kimiPath) {
        throw 'Kimi credentials are already configured. Remove the saved provider only when intentionally switching.'
    }
    $key = Read-Host 'OpenAI API key' -AsSecureString
    if ($key.Length -eq 0) { throw 'OpenAI API key is empty.' }
    [PSCredential]::new($OpenAIModel, $key) | Export-Clixml -LiteralPath $openaiPath
}

$admin = Import-Clixml -LiteralPath $adminPath
$session = Import-Clixml -LiteralPath $sessionPath
$composeEnvironment = @{
    SPEAKR_PILOT_ADMIN_PASSWORD = $admin.GetNetworkCredential().Password
    SPEAKR_PILOT_SESSION_KEY = ConvertFrom-SecureString $session -AsPlainText
    SPEAKR_PILOT_DATABASE_PASSWORD = ConvertFrom-SecureString (Import-Clixml -LiteralPath $databasePath) -AsPlainText
    SPEAKR_PILOT_HF_TOKEN = $null
    SPEAKR_PILOT_TEXT_URL = $null
    SPEAKR_PILOT_TEXT_MODEL = $null
    SPEAKR_PILOT_TEXT_KEY = $null
    SPEAKR_PILOT_INQUIRE_AGENT = $null
}
if (Test-Path -LiteralPath $hfPath) {
    $composeEnvironment.SPEAKR_PILOT_HF_TOKEN = ConvertFrom-SecureString (Import-Clixml -LiteralPath $hfPath) -AsPlainText
} else {
    Write-Warning 'Hugging Face token is missing. Speaker diarization is pending.'
}
if (Test-Path -LiteralPath $kimiPath) {
    $kimi = Import-Clixml -LiteralPath $kimiPath
    $composeEnvironment.SPEAKR_PILOT_TEXT_URL = 'https://api.moonshot.ai/v1'
    $composeEnvironment.SPEAKR_PILOT_TEXT_MODEL = $kimi.UserName
    $composeEnvironment.SPEAKR_PILOT_TEXT_KEY = $kimi.GetNetworkCredential().Password
    $composeEnvironment.SPEAKR_PILOT_INQUIRE_AGENT = 'true'
}
if (Test-Path -LiteralPath $openaiPath) {
    $openai = Import-Clixml -LiteralPath $openaiPath
    $composeEnvironment.SPEAKR_PILOT_TEXT_URL = 'https://api.openai.com/v1'
    $composeEnvironment.SPEAKR_PILOT_TEXT_MODEL = $openai.UserName
    $composeEnvironment.SPEAKR_PILOT_TEXT_KEY = $openai.GetNetworkCredential().Password
    $composeEnvironment.SPEAKR_PILOT_INQUIRE_AGENT = 'true'
}

$previousEnvironment = @{}
try {
    foreach ($name in $composeEnvironment.Keys) {
        $previousEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $composeEnvironment[$name], 'Process')
    }
    $composePath = Join-Path $PSScriptRoot 'compose.yaml'
    $composeArgs = @('-f', $composePath)
    $lanOverride = Join-Path $localDirectory 'compose.lan.yaml'
    if (Test-Path -LiteralPath $lanOverride -PathType Leaf) {
        $composeArgs += @('-f', $lanOverride)
    }
    docker compose @composeArgs config --quiet
    if ($LASTEXITCODE) { throw 'Invalid Speakr Compose configuration.' }
    docker compose @composeArgs up -d --build --pull never
    if ($LASTEXITCODE) { throw 'Speakr Compose startup failed.' }
} finally {
    foreach ($name in $previousEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previousEnvironment[$name], 'Process')
    }
}
