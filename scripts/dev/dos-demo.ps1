# Starts the API with the settings the DoS check needs, runs scripts\check_dos.py against it, stops the API.
#   .\scripts\dev\dos-demo.ps1            # or  -Port 8123
# Independent of your .env for everything it sets (environment variables beat .env). Test accounts: the ones of .env.example.
param([int]$Port = 8765)   # not 8000: that is where your own dev server usually runs
$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..\..").Path
$py = if (Test-Path "$root\.venv\Scripts\python.exe") { "$root\.venv\Scripts\python.exe" } else { "python" }
# The check must talk to THIS script's server. If something already listens on the port, uvicorn fails to start but the
# old server would still answer (with other settings): refuse instead of testing the wrong server.
$busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($busy) {
    $name = (Get-Process -Id $busy.OwningProcess -ErrorAction SilentlyContinue).ProcessName
    throw "Port $Port is already in use by process $($busy.OwningProcess) ($name). Stop it, or run  .\scripts\dev\dos-demo.ps1 -Port <another port>"
}
function Stop-Tree($id) { cmd /c "taskkill /T /F /PID $id >nul 2>&1" }   # cmd swallows the 'process not found' noise
$saved = @{}
$settings = @{
    ENV = "development"; AUTH_PROVIDER = "local"; USER_AUTH_REQUIRED = "true"
    JWT_SECRET = "local-dev-only-secret-change-me-0123456789"
    LOCAL_USERS = "alberto:alberto-local-2026:pro:admin,demo:demo-local-2026:free"
    ENTITLEMENTS_ENABLED = "true"
    RATE_LIMIT = "100000/minute"; RATE_LIMIT_HEAVY = "100000/minute"; AUTH_FAIL_LIMIT = "100000/minute"
    BODY_READ_TIMEOUT_S = "3"; RATE_LIMIT_STORAGE = "memory://"; TRUSTED_PROXY_HOPS = "0"
}
foreach ($k in $settings.Keys) { $saved[$k] = [Environment]::GetEnvironmentVariable($k); Set-Item "Env:$k" $settings[$k] }
$proc = $null
try {
    $proc = Start-Process -PassThru -NoNewWindow -WorkingDirectory $root $py -ArgumentList "-m", "uvicorn", "app.main:app", "--port", $Port, "--no-proxy-headers"
    $up = $false
    foreach ($i in 1..30) {
        Start-Sleep -Milliseconds 500
        if ($proc.HasExited) { throw "The API process exited right after starting (exit code $($proc.ExitCode)). Read the messages above." }
        try { Invoke-WebRequest "http://127.0.0.1:$Port/health" -UseBasicParsing -TimeoutSec 2 | Out-Null; $up = $true; break } catch { }
    }
    if (-not $up) { throw "The API did not start on port $Port (is something else using it? read the messages above)." }
    & $py "$root\scripts\check_dos.py" --api "http://127.0.0.1:$Port" --body-timeout 3
    $code = $LASTEXITCODE
} finally {
    if ($proc) { Stop-Tree $proc.Id }
    # give back the environment exactly as it was (the settings above must not stay in your terminal session)
    foreach ($k in $settings.Keys) { if ($null -eq $saved[$k]) { Remove-Item "Env:$k" -ErrorAction SilentlyContinue } else { Set-Item "Env:$k" $saved[$k] } }
}
exit $code
