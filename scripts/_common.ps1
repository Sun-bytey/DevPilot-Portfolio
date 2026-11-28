$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$env:PROJECT_ROOT = $ProjectRoot
$env:UV_PYTHON_INSTALL_DIR = Join-Path $ProjectRoot '.tools\python'
$env:UV_PYTHON_BIN_DIR = Join-Path $ProjectRoot '.tools\bin'
$env:UV_CACHE_DIR = Join-Path $ProjectRoot 'var\cache\uv'
$env:npm_config_cache = Join-Path $ProjectRoot 'var\cache\npm'
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $ProjectRoot '.tools\playwright'

function Get-UvPath {
    $localUv = Join-Path $ProjectRoot '.tools\bootstrap\Scripts\uv.exe'
    if (Test-Path -LiteralPath $localUv) { return $localUv }
    $command = Get-Command uv -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    throw 'uv is missing. Run scripts/bootstrap.ps1 first.'
}

function Get-DockerPath {
    $command = Get-Command docker -ErrorAction SilentlyContinue
    if ($command) {
        $env:Path = (Split-Path -Parent $command.Source) + ';' + $env:Path
        return $command.Source
    }
    foreach ($candidate in @(
        "$env:LOCALAPPDATA\Programs\DockerDesktop\resources\bin\docker.exe",
        "$env:ProgramFiles\Docker\Docker\resources\bin\docker.exe"
    )) {
        if (Test-Path -LiteralPath $candidate) {
            $env:Path = (Split-Path -Parent $candidate) + ';' + $env:Path
            return $candidate
        }
    }
    throw 'Docker Desktop is missing. See docs/development.md.'
}

function Assert-ExitCode([string]$Action) {
    if ($LASTEXITCODE -ne 0) { throw "$Action failed with exit code $LASTEXITCODE" }
}

function Get-DevPilotProcessState {
    $statePath = Join-Path $ProjectRoot 'var\dev-processes.json'
    if (-not (Test-Path -LiteralPath $statePath)) { return $null }
    $state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
    if ($state.projectRoot -ne $ProjectRoot) { throw 'Process state belongs to a different project directory.' }
    return $state
}

function Get-ManagedDevPilotProcess($Record) {
    $candidate = Get-Process -Id $Record.id -ErrorAction SilentlyContinue
    if (-not $candidate) { return $null }
    if ($candidate.StartTime.ToUniversalTime().Ticks -ne $Record.startTicks -or $candidate.Path -ne $Record.executable) { return $null }
    $metadata = Get-CimInstance Win32_Process -Filter "ProcessId = $($candidate.Id)"
    if ($metadata.CommandLine -ne $Record.commandLine) { return $null }
    $isBackend = $candidate.Path.StartsWith($ProjectRoot + '\', [StringComparison]::OrdinalIgnoreCase) -and $metadata.CommandLine.Contains('devpilot.main:app')
    $isFrontend = $metadata.CommandLine.Contains((Join-Path $ProjectRoot 'frontend\node_modules\vite\bin\vite.js'))
    if (-not ($isBackend -or $isFrontend)) { return $null }
    return $candidate
}

function Save-DevPilotProcesses($Processes, [switch]$Ready) {
    $trackedProcesses = @($Processes)
    foreach ($rootProcess in $Processes) {
        # Windows virtual-environment launchers can delegate Uvicorn to a child Python process.
        $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $($rootProcess.Id)")
        foreach ($child in $children) {
            if ($child.ExecutablePath -and $child.ExecutablePath.StartsWith($ProjectRoot + '\', [StringComparison]::OrdinalIgnoreCase) -and $child.CommandLine.Contains('devpilot.main:app')) {
                $trackedProcesses += Get-Process -Id $child.ProcessId -ErrorAction Stop
            }
        }
    }
    $records = @($trackedProcesses | Sort-Object Id -Unique | ForEach-Object {
        $metadata = Get-CimInstance Win32_Process -Filter "ProcessId = $($_.Id)"
        if (-not $metadata) { throw 'A development process exited before its identity could be recorded.' }
        @{
            id = $_.Id
            startTicks = $_.StartTime.ToUniversalTime().Ticks
            executable = $_.Path
            commandLine = $metadata.CommandLine
        }
    })
    @{ projectRoot = $ProjectRoot; ready = [bool]$Ready; processes = $records } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $ProjectRoot 'var\dev-processes.json') -Encoding utf8
}

function Stop-ManagedDevPilotProcesses {
    $state = Get-DevPilotProcessState
    if (-not $state) { return }
    foreach ($record in $state.processes) {
        $ownedProcess = Get-ManagedDevPilotProcess $record
        if ($ownedProcess) {
            $ownedProcess.Kill()
            if (-not $ownedProcess.WaitForExit(10000)) { throw 'A DevPilot process did not stop.' }
        } else {
            Write-Host "Recorded PID $($record.id) is absent or its identity changed; it was not stopped."
        }
    }
    Remove-Item -LiteralPath (Join-Path $ProjectRoot 'var\dev-processes.json')
}
