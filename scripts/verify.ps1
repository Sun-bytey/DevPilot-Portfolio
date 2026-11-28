param([ValidateSet('deterministic')][string]$Suite = 'deterministic')
. "$PSScriptRoot\_common.ps1"
$uvExe = Get-UvPath

Push-Location $ProjectRoot
try {
    & $uvExe lock --project backend --check
    Assert-ExitCode 'Verify Python lock'
    & $uvExe run --project backend ruff check backend/src backend/tests scripts
    Assert-ExitCode 'Python lint'
    & $uvExe run --project backend ruff format --check backend/src backend/tests scripts
    Assert-ExitCode 'Python formatting'
    & $uvExe run --project backend ruff check --config backend/pyproject.toml evals
    Assert-ExitCode 'Evaluation lint'
    & $uvExe run --project backend ruff format --config backend/pyproject.toml --check evals
    Assert-ExitCode 'Evaluation formatting'
    & $uvExe run --project backend mypy --config-file backend/pyproject.toml backend/src/devpilot
    Assert-ExitCode 'Python type check'
    & $uvExe run --project backend python scripts/export_openapi.py
    Assert-ExitCode 'Export API schema'
    Push-Location frontend
    try {
        npm.cmd run generate:api
        Assert-ExitCode 'Generate API types'
        npm.cmd run lint
        Assert-ExitCode 'Frontend lint'
        npm.cmd run format:check
        Assert-ExitCode 'Frontend formatting'
        npm.cmd run build
        Assert-ExitCode 'Frontend build'
        npm.cmd run test
        Assert-ExitCode 'Frontend unit tests'
    } finally { Pop-Location }
    & $uvExe run --project backend pytest backend/tests --cov --cov-config=backend/pyproject.toml --cov-report=term
    Assert-ExitCode 'Backend unit, contract and real-component tests'
    Write-Host 'Deterministic checks passed. Real-model probes have a separate explicit entrypoint.'
} finally { Pop-Location }
