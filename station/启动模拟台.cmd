@echo off
setlocal
cd /d "%~dp0"
python -B -X utf8 -m ccl ui --open
if errorlevel 1 pause
