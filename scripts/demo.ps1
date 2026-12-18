param([switch]$Stop, [switch]$Live)

$ErrorActionPreference = 'Stop'
$projectDirectory = Split-Path -Parent $PSScriptRoot
$backendDirectory = Join-Path $projectDirectory 'backend'
$frontendDirectory = Join-Path $projectDirectory 'frontend'
$demoDirectory = Join-Path $backendDirectory '.demo'
if ($Live) { $demoDirectory = Join-Path $demoDirectory 'live' }
$processFile = Join-Path $demoDirectory 'processes.json'
$credentialFile = Join-Path $demoDirectory 'credentials.json'
$demoUrl = 'http://127.0.0.1:5173'

function Get-OwnedProcess($entry) {
    $process = Get-Process -Id $entry.id -ErrorAction SilentlyContinue
    if ($null -ne $process -and $process.StartTime.ToUniversalTime().Ticks.ToString() -eq $entry.started) {
        return $process
    }
}

function Stop-DemoProcesses($entries) {
    foreach ($entry in $entries) {
        $process = Get-OwnedProcess $entry
        if ($null -ne $process) { Stop-Process -Id $process.Id }
    }
}

function Show-LoginDetails {
    if ($Live) {
        Write-Output "Live workbench $demoUrl"
        Write-Output 'Administrator credentials are configured in backend/.env.'
        Write-Output 'Use the enrolled Google Authenticator account. First enrollment is available with python -m app.cli enroll-totp from backend.'
        return
    }
    $credentials = Get-Content -LiteralPath $credentialFile -Raw | ConvertFrom-Json
    Write-Output "Local demo $demoUrl"
    Write-Output 'Username: admin'
    Write-Output "Password: $($credentials.password)"
    Write-Output 'After entering the password, enter the current code from Google Authenticator.'
}

$existing = @()
if (Test-Path -LiteralPath $processFile) {
    $existing = @(Get-Content -LiteralPath $processFile -Raw | ConvertFrom-Json)
}
if ($Stop) {
    Stop-DemoProcesses $existing
    Write-Output 'Local workbench stopped.'
    return
}
if ($existing.Count -eq 3 -and @($existing | Where-Object { Get-OwnedProcess $_ }).Count -eq 3) {
    Show-LoginDetails
    return
}
Stop-DemoProcesses $existing

New-Item -ItemType Directory -Force -Path $demoDirectory | Out-Null
$python = Join-Path $backendDirectory '.venv\Scripts\python.exe'
$syncRequired = -not (Test-Path -LiteralPath $python)
if (-not $syncRequired) {
    & $python -c "import importlib.util,sys; sys.exit(not all(importlib.util.find_spec(name) for name in ('pyotp','qrcode')))"
    $syncRequired = $LASTEXITCODE -ne 0
}
if ($syncRequired) {
    Push-Location $backendDirectory
    try { uv sync --locked; if ($LASTEXITCODE -ne 0) { throw 'Python dependency installation failed.' } }
    finally { Pop-Location }
}
if (-not (Test-Path -LiteralPath (Join-Path $frontendDirectory 'node_modules\vite\bin\vite.js'))) {
    Push-Location $frontendDirectory
    try { npm.cmd ci --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed.' } }
    finally { Pop-Location }
}

if ($Live) {
    if (-not (Test-Path -LiteralPath (Join-Path $backendDirectory '.env'))) {
        throw 'Create backend/.env with the local MySQL and Luban settings first.'
    }
} else {
    if (-not (Test-Path -LiteralPath $credentialFile)) {
        & $python -c 'import json,secrets; from cryptography.fernet import Fernet; print(json.dumps(dict(password=secrets.token_urlsafe(18),jwt=secrets.token_urlsafe(32),code=Fernet.generate_key().decode(),totp=Fernet.generate_key().decode())))' |
            Set-Content -LiteralPath $credentialFile -Encoding ascii
        if ($LASTEXITCODE -ne 0) { throw 'Demo credential initialization failed.' }
    }
    $credentials = Get-Content -LiteralPath $credentialFile -Raw | ConvertFrom-Json
    if (-not $credentials.totp) {
        $totpKey = & $python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
        if ($LASTEXITCODE -ne 0 -or -not $totpKey) { throw 'Demo TOTP key initialization failed.' }
        $credentials | Add-Member -MemberType NoteProperty -Name totp -Value $totpKey -Force
        $credentials | ConvertTo-Json -Compress | Set-Content -LiteralPath $credentialFile -Encoding ascii
    }
    $env:SMS_DATABASE_URL = 'sqlite:///./.demo/sky-sms.sqlite3'
    $env:SMS_PROVIDER = 'mock'
    $env:SMS_ADMIN_USERNAME = 'admin'
    $env:SMS_ADMIN_PASSWORD = $credentials.password
    $env:SMS_JWT_SECRET = $credentials.jwt
    $env:SMS_CODE_KEY = $credentials.code
    $env:SMS_TOTP_KEY = $credentials.totp
    $env:SMS_APP_ORIGIN = $demoUrl
    $env:SMS_COOKIE_SECURE = 'false'
    $env:SMS_ENABLE_REUSE = 'true'
}

Push-Location $backendDirectory
try {
    if (-not $Live) {
        & $python -m alembic upgrade head
        if ($LASTEXITCODE -ne 0) { throw 'Database migration failed.' }
    }
    & $python -m app.cli init-admin
    if ($LASTEXITCODE -ne 0) { throw 'Administrator initialization failed.' }
    if (-not $Live) {
        & $python -m app.cli enroll-totp
        if ($LASTEXITCODE -ne 0) { throw 'Demo TOTP enrollment failed.' }
    }
}
finally { Pop-Location }

$started = [System.Collections.Generic.List[object]]::new()
function Start-DemoProcess($label, $file, $processArguments, $directory) {
    $process = Start-Process -FilePath $file -ArgumentList $processArguments -WorkingDirectory $directory -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $demoDirectory "$label.log") -RedirectStandardError (Join-Path $demoDirectory "$label.error.log")
    $started.Add(@{ id = $process.Id; started = $process.StartTime.ToUniversalTime().Ticks.ToString() })
}

try {
    Start-DemoProcess 'api' $python @('-m','uvicorn','app.main:create_app','--factory','--host','127.0.0.1','--port','8000','--no-access-log') $backendDirectory
    Start-DemoProcess 'worker' $python @('-m','app.worker') $backendDirectory
    Start-DemoProcess 'web' (Get-Command node.exe).Source @('node_modules/vite/bin/vite.js') $frontendDirectory
    $ready = $false
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        if (@($started | Where-Object { Get-OwnedProcess $_ }).Count -ne 3) {
            throw "A demo process exited. Check $demoDirectory for logs."
        }
        try {
            $apiHealth = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/health' -TimeoutSec 1
            $webHealth = Invoke-WebRequest -Uri $demoUrl -TimeoutSec 1 -UseBasicParsing
            if ($apiHealth.status -eq 'ok' -and $webHealth.StatusCode -eq 200) {
                $ready = $true
                break
            }
        } catch {}
        Start-Sleep -Milliseconds 250
    }
    if (-not $ready) { throw "Demo startup timed out. Check $demoDirectory for logs." }
    ConvertTo-Json -InputObject @($started.ToArray()) | Set-Content -LiteralPath $processFile -Encoding ascii
}
catch {
    Stop-DemoProcesses $started
    throw
}

Show-LoginDetails
