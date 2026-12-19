@echo off
setlocal EnableExtensions DisableDelayedExpansion
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0Test-8TO1.ps1"
set "status=%ERRORLEVEL%"
echo.
pause
exit /b %status%
