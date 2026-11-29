# Shows R7 (counters shared between instances) and R8 (spoofed X-Forwarded-For) on your machine.
#   .\scripts\dev\limits-demo.ps1 -Storage memory   # R7 FAILS: each instance counts alone (about 2x the budget)
#   .\scripts\dev\limits-demo.ps1 -Storage redis    # R7 PASSES: one shared counter
# -Storage redis needs a Redis server. By default (-Redis auto) it uses Docker if installed, otherwise a Redis-compatible
# server written in Python (scripts\dev\fake_redis.py; needs: pip install -e ".[dev]"). -Redis external:redis://host:6379/0
# uses one you already run (Memurai, WSL, ...).
param(
    [ValidateSet("memory", "redis")][string]$Storage = "redis",
    [string]$Redis = "auto"   # auto | docker | fake | external:<url>
)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..\..").Path
$py = if (Test-Path "$root\.venv\Scripts\python.exe") { "$root\.venv\Scripts\python.exe" } else { "python" }
$started = @()   # process ids to stop at the end (whole trees: the venv python.exe is a launcher)
$dockerStarted = $false
function Stop-Tree($id) { cmd /c "taskkill /T /F /PID $id >nul 2>&1" }   # cmd swallows the "process not found" noise
try {
    $uri = "memory://"
    if ($Storage -eq "redis") {
        $mode = $Redis
        if ($mode -eq "auto") { $mode = if (Get-Command docker -ErrorAction SilentlyContinue) { "docker" } else { "fake" } }
        if ($mode -like "external:*") {
            $uri = $mode.Substring("external:".Length)
        } elseif ($mode -eq "docker") {
            docker rm -f diy-redis 2>$null | Out-Null
            docker run -d --name diy-redis -p 6379:6379 redis:7-alpine | Out-Null
            $dockerStarted = $true; $uri = "redis://localhost:6379/0"
        } elseif ($mode -eq "fake") {
            & $py -c "import fakeredis, lupa" 2>$null
            if ($LASTEXITCODE -ne 0) { throw "No Docker and no fake Redis: run  pip install -e `".[dev]`"  (installs fakeredis[lua]), or pass -Redis external:redis://host:6379/0" }
            $p = Start-Process -PassThru -NoNewWindow -WorkingDirectory $root $py -ArgumentList "scripts\dev\fake_redis.py", "6379"
            $started += $p.Id; $uri = "redis://127.0.0.1:6379/0"
            Start-Sleep -Seconds 2
        } else { throw "Unknown -Redis value '$Redis'" }
        Write-Host "Redis for the counters: $uri ($mode)"
    }
    $env:ENV = "development"; $env:RATE_LIMIT = "5/10 second"; $env:RATE_LIMIT_STORAGE = $uri; $env:TRUSTED_PROXY_HOPS = "0"
    foreach ($port in 8010, 8011) {
        $p = Start-Process -PassThru -NoNewWindow -WorkingDirectory $root $py -ArgumentList "-m", "uvicorn", "app.main:app", "--port", $port, "--no-proxy-headers"
        $started += $p.Id
    }
    Start-Sleep -Seconds 7
    & $py "$root\scripts\check_limits.py" --a http://localhost:8010 --b http://localhost:8011 --limit 5 --window-s 10
    $code = $LASTEXITCODE
} finally {
    foreach ($id in $started) { Stop-Tree $id }
    if ($dockerStarted) { docker rm -f diy-redis | Out-Null }
}
exit $code
