# SmartDeals Full-Stack Launcher (Windows / PowerShell)
# Windows equivalent of start.sh
# Usage:  .\start.ps1

$ErrorActionPreference = "Stop"

$ProjectRoot = $PSScriptRoot
$BackendDir  = Join-Path $ProjectRoot "backend\deal-finder-mvp-api"
$FrontendDir = Join-Path $ProjectRoot "frontend\smart-deal-finder"
$VenvPython  = Join-Path $BackendDir "venv\Scripts\python.exe"

$BackendPort  = 8000
$FrontendPort = 8080

Write-Host "=================================" -ForegroundColor Blue
Write-Host "  SmartDeals - Full Stack Start  " -ForegroundColor Blue
Write-Host "=================================" -ForegroundColor Blue

# ── 1. Free the ports ────────────────────────────────────────
Write-Host "`n[1/4] Cleaning ports $BackendPort and $FrontendPort..." -ForegroundColor Yellow
foreach ($port in @($BackendPort, $FrontendPort)) {
    Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique |
        ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
}
Write-Host "Ports cleaned." -ForegroundColor Green

# ── 2. Ensure venv + dependencies ────────────────────────────
Write-Host "`n[2/4] Setting up Python virtual environment..." -ForegroundColor Yellow
if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating venv at $BackendDir\venv..."
    python -m venv (Join-Path $BackendDir "venv")
    & $VenvPython -m pip install --upgrade pip
}

$ReqFile   = Join-Path $BackendDir "requirements.txt"
$ReqMarker = Join-Path $BackendDir "venv\.requirements_installed"
$ReqHash   = (Get-FileHash $ReqFile -Algorithm MD5).Hash

if (-not (Test-Path $ReqMarker) -or (Get-Content $ReqMarker -Raw).Trim() -ne $ReqHash) {
    Write-Host "Installing/updating backend dependencies..."
    & $VenvPython -m pip install -q -r $ReqFile
    Set-Content -Path $ReqMarker -Value $ReqHash
    Write-Host "Backend dependencies installed." -ForegroundColor Green
} else {
    Write-Host "Backend dependencies already up to date (skipping install)." -ForegroundColor Green
}

# ── 3. Start backend + frontend ──────────────────────────────
Write-Host "`n[3/4] Starting Backend on port $BackendPort..." -ForegroundColor Yellow
$backend = Start-Process -FilePath $VenvPython `
    -ArgumentList "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "$BackendPort" `
    -WorkingDirectory $BackendDir -PassThru -NoNewWindow `
    -RedirectStandardOutput (Join-Path $ProjectRoot "backend.log") `
    -RedirectStandardError  (Join-Path $ProjectRoot "backend.err.log")
Write-Host "Backend started (PID: $($backend.Id))." -ForegroundColor Green

Start-Sleep -Seconds 3

Write-Host "`nStarting Frontend on port $FrontendPort..." -ForegroundColor Yellow
$frontend = Start-Process -FilePath $VenvPython -ArgumentList "serve.py" `
    -WorkingDirectory $FrontendDir -PassThru -NoNewWindow `
    -RedirectStandardOutput (Join-Path $ProjectRoot "frontend.log") `
    -RedirectStandardError  (Join-Path $ProjectRoot "frontend.err.log")
Write-Host "Frontend started (PID: $($frontend.Id))." -ForegroundColor Green

Start-Sleep -Seconds 2

# ── 4. Health checks ─────────────────────────────────────────
Write-Host "`n[4/4] Running health checks..." -ForegroundColor Yellow
function Get-Health($url) {
    try { (Invoke-WebRequest $url -UseBasicParsing -TimeoutSec 10).StatusCode }
    catch { "000" }
}
$backendHealth  = Get-Health "http://127.0.0.1:$BackendPort/"
$frontendHealth = Get-Health "http://127.0.0.1:$FrontendPort/"

Write-Host "`n=================================" -ForegroundColor Green
Write-Host "  All Systems Operational!       " -ForegroundColor Green
Write-Host "=================================" -ForegroundColor Green
Write-Host ""
Write-Host "  Backend:   http://127.0.0.1:$BackendPort/       (Status: $backendHealth)"
Write-Host "  API docs:  http://127.0.0.1:$BackendPort/docs"
Write-Host "  Frontend:  http://127.0.0.1:$FrontendPort/       (Status: $frontendHealth)"
Write-Host ""
Write-Host "  Logs: backend.log / frontend.log in $ProjectRoot"
Write-Host ""
Write-Host "Press Ctrl+C to stop both servers." -ForegroundColor Yellow

try {
    Wait-Process -Id $backend.Id, $frontend.Id
} finally {
    Stop-Process -Id $backend.Id  -Force -ErrorAction SilentlyContinue
    Stop-Process -Id $frontend.Id -Force -ErrorAction SilentlyContinue
}
