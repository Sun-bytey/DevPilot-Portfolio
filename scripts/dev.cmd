@echo off
setlocal
set "PWSH_EXE="
for /f "delims=" %%I in ('where pwsh 2^>nul') do (
    set "PWSH_EXE=%%I"
    goto :run
)
if exist "%ProgramFiles%\PowerShell\7\pwsh.exe" (
    set "PWSH_EXE=%ProgramFiles%\PowerShell\7\pwsh.exe"
    goto :run
)
if exist "%LOCALAPPDATA%\Microsoft\WindowsApps\pwsh.exe" (
    set "PWSH_EXE=%LOCALAPPDATA%\Microsoft\WindowsApps\pwsh.exe"
    goto :run
)
echo PowerShell 7 ^(pwsh^) was not found. Please install PowerShell 7 first. 1>&2
exit /b 1

:run
"%PWSH_EXE%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0dev.ps1" %*
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" pause
exit /b %EXIT_CODE%
