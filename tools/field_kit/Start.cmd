@echo off
setlocal DisableDelayedExpansion
set "ERRORLEVEL="
pushd "%~dp0Station" || goto failed
if not exist "CCL-Field.exe" goto incomplete
if not exist "_internal\python3*.dll" goto incomplete
if not exist "_internal\base_library.zip" if not exist "_internal\encodings\__init__.pyc" goto incomplete
if exist "_internal\encodings\__init__.pyc" if exist "_internal\base_library.zip" if not exist "_internal\base_library.zip\" (
    for %%L in ("_internal\base_library.zip") do if not "%%~zL"=="@LIB_BYTES@" (
        ren "%%~fL" "base_library.zip.incomplete-%RANDOM%-%RANDOM%" || goto incomplete
        echo CCL - Incomplete runtime archive preserved. Using the bundled modules.
    )
)
for %%F in (settings.json stations.local.json cmw.local.json) do (
    if not exist "%%F" (
        copy /-Y "defaults\%%F" "%%F" <nul >nul || goto incomplete
    )
)
if "%~1"=="" goto web
if /i "%~1"=="--menu" goto menu
if /i not "%~1"=="--self-test" goto incomplete
".\CCL-Field.exe" --self-test
goto done
:web
echo CCL - Starting local workbench. Please keep this window open.
".\CCL-Field.exe" desk
goto check
:manual
echo CCL - Manual start. Copy the local URL below to your browser.
".\CCL-Field.exe" desk --no-open
goto check
:produce
echo CCL - Starting machine 1 production. Please keep this window open.
".\CCL-Field.exe" desk --produce
goto check
:produce2
echo CCL - Starting machine 2 production. Please keep this window open.
".\CCL-Field.exe" desk --produce --machine 2
goto check
:data
".\CCL-Field.exe" data-folder
goto check
:menu
".\CCL-Field.exe"
:check
set "result=%errorlevel%"
if "%result%"=="0" goto finish
echo CCL exited with code %result%. Please take a photo of this window.
pause
goto finish
:done
set "result=%errorlevel%"
:finish
popd
exit /b %result%
:incomplete
popd
:failed
echo CCL - Missing program files or cannot write settings.
echo Extract the full CCL-Field.zip into a writable folder. Keep Station and _internal together.
if "%~1"=="" pause
exit /b 2
