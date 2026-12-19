@echo off
setlocal DisableDelayedExpansion
set "mode=-CheckOnly"
if not "%~2"=="" goto usage
if "%~1"=="" goto run
if /i "%~1"=="-CheckOnly" goto run
if /i not "%~1"=="-Flash" goto usage
set "mode=-Flash"
:run
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0Flash-M1-8TO1-PA3.ps1" %mode%
set "result=%errorlevel%"
if /i "%mode%"=="-Flash" pause
exit /b %result%
:usage
echo Usage: Flash-M1-8TO1-PA3.cmd [-CheckOnly ^| -Flash]
exit /b 2
