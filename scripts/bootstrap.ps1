. "$PSScriptRoot\_common.ps1"

Push-Location $ProjectRoot
try {
    $localPython = Join-Path $ProjectRoot '.tools\bootstrap\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $localPython)) {
        python -m venv (Join-Path $ProjectRoot '.tools\bootstrap')
        Assert-ExitCode 'Create uv bootstrap environment'
    }
    if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot '.tools\bootstrap\Scripts\uv.exe'))) {
        & $localPython -m pip install uv==0.13.1
        Assert-ExitCode 'Install uv'
    }
    $uvExe = Get-UvPath
    & $uvExe python install 3.12.15
    Assert-ExitCode 'Install Python'
    & $uvExe sync --project backend --frozen
    Assert-ExitCode 'Install backend dependencies'
    Push-Location frontend
    try {
        npm.cmd ci
        Assert-ExitCode 'Install frontend dependencies'
        npx.cmd playwright install chromium
        Assert-ExitCode 'Install Chromium'
    } finally { Pop-Location }
    if (-not (Test-Path -LiteralPath '.env')) {
        & $uvExe run --project backend python scripts/init_local_env.py
        Assert-ExitCode 'Create local configuration'
    }
    Write-Host 'Dependency installation completed. Run scripts/verify.ps1.'
} finally { Pop-Location }
