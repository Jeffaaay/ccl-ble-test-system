@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "check="
if not [%2]==[] goto invalid
if [%1]==[] goto run
if /i not "%~1"=="-CheckOnly" goto invalid
set "check=-CheckOnly"
:run
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0Flash-8TO1.ps1" %check%
set "status=%ERRORLEVEL%"
goto finish
:invalid
echo Usage: Flash-8TO1.cmd [-CheckOnly]
set "status=2"
:finish
echo.
pause
exit /b %status%
