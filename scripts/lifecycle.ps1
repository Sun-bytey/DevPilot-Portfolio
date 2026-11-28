param([Parameter(Mandatory)][ValidateSet('start','stop')][string]$Action)

if ($PSVersionTable.PSVersion.Major -ne 7) { throw 'PowerShell 7 is required.' }
. "$PSScriptRoot\_common.ps1"
$dockerExe = Get-DockerPath
$env:DOCKER_CONTEXT = 'desktop-linux'
$composeArgs = @('--context','desktop-linux','compose','--project-name','devpilot','--project-directory',$ProjectRoot,'--file',(Join-Path $ProjectRoot 'compose.yaml'),'--profile','workers')
New-Item -ItemType Directory -Path (Join-Path $ProjectRoot 'var') -Force | Out-Null

function Test-DockerEngine {
    $info = [Diagnostics.ProcessStartInfo]::new($dockerExe)
    $info.Arguments = '--context desktop-linux info --format "{{.ServerVersion}}"'
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $probe = [Diagnostics.Process]::Start($info)
    try {
        $null = $probe.StandardOutput.ReadToEndAsync()
        $null = $probe.StandardError.ReadToEndAsync()
        if (-not $probe.WaitForExit(5000)) {
            $probe.Kill()
            $probe.WaitForExit()
            return $false
        }
        return $probe.ExitCode -eq 0
    } finally { $probe.Dispose() }
}

function Assert-ComposeOwnership {
    $containerIds = @(& $dockerExe --context desktop-linux ps -aq --filter 'label=com.docker.compose.project=devpilot')
    Assert-ExitCode 'Read DevPilot containers'
    foreach ($containerId in $containerIds) {
        $labels = & $dockerExe --context desktop-linux inspect --format '{{json .Config.Labels}}' $containerId | ConvertFrom-Json
        Assert-ExitCode 'Read container ownership'
        if ($labels.'com.docker.compose.project.working_dir' -ne $ProjectRoot) {
            throw 'The Compose project name devpilot is already used by another directory; its containers were preserved.'
        }
    }
}

$operationLock = $null
$lockDeadline = (Get-Date).AddSeconds(240)
Write-Host 'Waiting for any other DevPilot start/stop operation...'
while (-not $operationLock -and (Get-Date) -lt $lockDeadline) {
    try { $operationLock = [IO.File]::Open((Join-Path $ProjectRoot 'var\lifecycle.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
    catch [IO.IOException] { Start-Sleep -Milliseconds 500 }
}
if (-not $operationLock) { throw 'Another DevPilot start/stop operation is still running. Try again after it finishes.' }

try {
    if ($Action -eq 'stop') {
        Stop-ManagedDevPilotProcesses
        if (Test-DockerEngine) {
            Assert-ComposeOwnership
            & $dockerExe @composeArgs stop --timeout 30
            Assert-ExitCode 'Stop DevPilot containers'
        } else {
            Write-Warning 'Local applications stopped. Docker engine is unavailable; container state could not be confirmed. No container commands were sent.'
            return
        }
        Write-Host 'DevPilot stopped. Database volumes, Docker Desktop and other projects are preserved.'
        return
    }

    $state = Get-DevPilotProcessState
    $ownedProcesses = @()
    if ($state) {
        $ownedProcesses = @($state.processes | ForEach-Object { Get-ManagedDevPilotProcess $_ })
        if (-not $state.ready -or $ownedProcesses.Count -lt 2 -or $ownedProcesses.Count -ne $state.processes.Count) {
            Stop-ManagedDevPilotProcesses
            $ownedProcesses = @()
        }
    }
    if ($ownedProcesses.Count -eq 0) {
        foreach ($port in @(8103,5103)) {
            if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
                throw "Port $port is occupied. The existing process was preserved."
            }
        }
    }
    foreach ($requiredFile in @('.env','backend\.venv\Scripts\python.exe','frontend\node_modules\vite\bin\vite.js')) {
        if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot $requiredFile))) { throw "Missing $requiredFile. Run scripts/bootstrap.ps1 first." }
    }
    Write-Host 'Starting Docker Desktop (WSL is managed by Docker)...'
    & $dockerExe desktop start --timeout 120
    Assert-ExitCode 'Start Docker Desktop'
    $engineDeadline = (Get-Date).AddSeconds(90)
    while (-not (Test-DockerEngine)) {
        if ((Get-Date) -ge $engineDeadline) { throw 'Docker Linux engine did not become ready.' }
        Start-Sleep -Seconds 2
    }
    Assert-ComposeOwnership
    Write-Host 'Starting DevPilot databases and Linux workers...'
    & $dockerExe @composeArgs up -d --wait --wait-timeout 90 postgres redis
    Assert-ExitCode 'Start DevPilot data services'
    & $dockerExe @composeArgs up -d --wait --wait-timeout 180 worker-agent worker-index dispatcher
    Assert-ExitCode 'Start DevPilot infrastructure'
    $workerIds = @(& $dockerExe @composeArgs ps -q worker-agent worker-index)
    Assert-ExitCode 'Find DevPilot workers'
    $workerHosts = @(& $dockerExe --context desktop-linux inspect --format '{{.Config.Hostname}}' @workerIds)
    Assert-ExitCode 'Read worker hostnames'
    $destinations = ($workerHosts | ForEach-Object { "celery@$_" }) -join ','
    $workerDeadline = (Get-Date).AddSeconds(30)
    do {
        $pingOutput = & $dockerExe @composeArgs exec -T worker-agent /app/backend/.venv/bin/celery -A devpilot.worker:app inspect ping --destination $destinations --timeout 2 --json 2>$null
        $workersReady = $false
        if ($LASTEXITCODE -eq 0) {
            $responses = ($pingOutput -join "`n") | ConvertFrom-Json -AsHashtable
            $workersReady = $workerHosts.Count -eq 2 -and @($responses.Values | Where-Object { $_.ok -eq 'pong' }).Count -eq 2
        }
        if (-not $workersReady) {
            if ((Get-Date) -ge $workerDeadline) { throw 'Both DevPilot workers did not become ready.' }
            Start-Sleep -Seconds 1
        }
    } until ($workersReady)
    if ($ownedProcesses.Count -eq 0) {
        & "$PSScriptRoot\dev.ps1" -SkipInfrastructure -SkipMigrations -Detached
    } else {
        $existingReady = $false
        try {
            $ready = Invoke-RestMethod 'http://127.0.0.1:5103/api/v1/health/ready' -TimeoutSec 15
            $existingReady = $ready.status -eq 'ready' -and $ready.checks.migration -eq 'ok'
        } catch { $existingReady = $false }
        if (-not $existingReady) {
            Stop-ManagedDevPilotProcesses
            & "$PSScriptRoot\dev.ps1" -SkipInfrastructure -SkipMigrations -Detached
        }
    }
    Write-Host 'DevPilot is ready: http://127.0.0.1:5103'
    Write-Host 'You may close this window. Use the project stop launcher to stop DevPilot.'
} finally { $operationLock.Dispose() }
