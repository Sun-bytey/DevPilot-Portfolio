$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$logRoot = Join-Path $ProjectRoot 'var\logs'
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
Start-Transcript -Path (Join-Path $logRoot 'wsl-install.log') -Force
try {
    $principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Administrator rights are required to install WSL.'
    }
    winget install --id Microsoft.WSL --exact --version 2.7.13 --source winget --accept-package-agreements --accept-source-agreements --silent --disable-interactivity
    if ($LASTEXITCODE -ne 0) { throw "WSL installer exit code: $LASTEXITCODE" }
    'Installed' | Set-Content -LiteralPath (Join-Path $logRoot 'wsl-install.status') -Encoding ASCII
} catch {
    $_ | Out-String | Set-Content -LiteralPath (Join-Path $logRoot 'wsl-install.status')
    throw
} finally { Stop-Transcript }
