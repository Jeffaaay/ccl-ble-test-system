@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0Station" || goto failed
if not exist "CCL-Field.exe" goto failed
for %%F in (settings.json stations.local.json cmw.local.json) do (
    if not exist "%%F" (
        copy /-Y "defaults\%%F" "%%F" <nul >nul || goto failed
    )
)
if "%~1"=="" goto menu
if /i not "%~1"=="--self-test" goto failed
".\CCL-Field.exe" --self-test
goto done
:menu
".\CCL-Field.exe"
:done
set "result=%errorlevel%"
popd
exit /b %result%
:failed
echo Incomplete or read-only folder. Extract the full CCL-Field.zip into a writable location.
if "%~1"=="" pause
exit /b 2
