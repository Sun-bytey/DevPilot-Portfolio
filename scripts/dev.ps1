param(
    [ValidateSet('local','container')][string]$Mode = 'local',
    [switch]$SkipInfrastructure,
    [switch]$SkipMigrations,
    [switch]$CheckOnly,
    [switch]$Detached
)
. "$PSScriptRoot\_common.ps1"
$processes = @()
$keepProcesses = $false
$managedStateCreated = $false
Push-Location $ProjectRoot
try {
    if (-not (Test-Path -LiteralPath '.env')) { throw 'Run scripts/bootstrap.ps1 first.' }
    if ($Mode -eq 'container' -or -not $SkipInfrastructure) {
        $dockerExe = Get-DockerPath
        & $dockerExe info --format '{{.ServerVersion}}'
        Assert-ExitCode 'Docker engine readiness'
        if ($Mode -eq 'container') {
            & $dockerExe compose up --build -d --wait --wait-timeout 180
            Assert-ExitCode 'Container startup'
            Write-Host 'DevPilot: http://127.0.0.1:5103 (stop with docker compose down)'
            return
        }
        & $dockerExe compose up --build -d --wait --wait-timeout 180 worker-agent worker-index dispatcher
        Assert-ExitCode 'Data services, migration, workers and dispatcher startup'
        $SkipMigrations = $true
    }
    foreach ($port in @(8103,5103)) {
        if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
            throw "Port $port is already in use. Existing processes were not stopped."
        }
    }
    $pythonExe = Join-Path $ProjectRoot 'backend\.venv\Scripts\python.exe'
    if (-not $SkipMigrations) {
        & $pythonExe -m devpilot.cli db upgrade
        Assert-ExitCode 'Apply DevPilot business migrations'
    }
    $nodeExe = (Get-Command node).Source
    $logRoot = Join-Path $ProjectRoot 'var\logs'
    New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
    $processes += Start-Process -FilePath $pythonExe -ArgumentList @('-m','uvicorn','devpilot.main:app','--loop','asyncio:SelectorEventLoop','--host','127.0.0.1','--port','8103') -WorkingDirectory (Join-Path $ProjectRoot 'backend') -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logRoot 'api.stdout.log') -RedirectStandardError (Join-Path $logRoot 'api.stderr.log')
    if ($Detached) {
        Save-DevPilotProcesses $processes
        $managedStateCreated = $true
    }
    $viteFile = Join-Path $ProjectRoot 'frontend\node_modules\vite\bin\vite.js'
    $processes += Start-Process -FilePath $nodeExe -ArgumentList @(('"'+$viteFile+'"'),'--host','127.0.0.1','--port','5103','--strictPort') -WorkingDirectory (Join-Path $ProjectRoot 'frontend') -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logRoot 'web.stdout.log') -RedirectStandardError (Join-Path $logRoot 'web.stderr.log')
    if ($Detached) { Save-DevPilotProcesses $processes }
    $deadline = (Get-Date).AddSeconds(30)
    $started = $false
    while ((Get-Date) -lt $deadline) {
        if ($processes | Where-Object HasExited) { throw "A development process exited. See $logRoot" }
        try {
            $null = Invoke-RestMethod 'http://127.0.0.1:8103/api/v1/health/live' -TimeoutSec 2
            $null = Invoke-WebRequest 'http://127.0.0.1:5103/' -UseBasicParsing -TimeoutSec 2
            $started = $true
            break
        } catch { Start-Sleep -Milliseconds 500 }
    }
    if (-not $started) { throw "Startup timed out. See $logRoot" }
    if ($Detached) { Save-DevPilotProcesses $processes }
    Write-Host 'DevPilot: http://127.0.0.1:5103'
    Write-Host 'API docs: http://127.0.0.1:8103/docs'
    if ($CheckOnly -or $Detached) {
        $readyUri = 'http://127.0.0.1:5103/api/v1/health/ready'
        if ($SkipInfrastructure -and -not $Detached) {
            $result = Invoke-RestMethod 'http://127.0.0.1:5103/api/v1/health/live' -TimeoutSec 5
            if ($result.status -ne 'ok') { throw 'Frontend API proxy check failed.' }
            Write-Warning 'Application startup checked; infrastructure readiness was skipped.'
        } else {
            $result = Invoke-RestMethod $readyUri -TimeoutSec 10
            if ($result.status -ne 'ready') { throw 'Infrastructure readiness check failed.' }
            Write-Host 'Application startup, API proxy and infrastructure readiness passed.'
        }
        if ($Detached -and -not $CheckOnly) {
            Save-DevPilotProcesses $processes -Ready
            $keepProcesses = $true
        }
        return
    }
    Write-Host 'Press Ctrl+C to stop the two development processes. Database containers remain running.'
    while ($true) {
        if ($processes | Where-Object HasExited) { throw 'A development process exited.' }
        Start-Sleep -Seconds 2
    }
} finally {
    if (-not $keepProcesses) {
        if ($managedStateCreated) { Stop-ManagedDevPilotProcesses }
        foreach ($process in $processes) {
            if (-not $process.HasExited) { Stop-Process -Id $process.Id -ErrorAction SilentlyContinue }
        }
        if ($managedStateCreated) { Remove-Item -LiteralPath (Join-Path $ProjectRoot 'var\dev-processes.json') -ErrorAction SilentlyContinue }
    }
    Pop-Location
}
