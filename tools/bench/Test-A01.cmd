@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "PreviousCP="
for /f "tokens=2 delims=:" %%P in ('chcp') do set "PreviousCP=%%P"
chcp 65001 >nul
set "rc=2"
if not [%1]==[] goto extra
set "runner=py -3"
py -3 -B -X utf8 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if "%errorlevel%"=="0" goto run
set "runner=python"
python -B -X utf8 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if "%errorlevel%"=="0" goto run
echo 找不到 Python 3.10 或更高版本，请检查 Python 安装及 PATH。
goto finish
:extra
echo 本菜单不接受命令行参数，已取消。
goto finish
:run
%runner% -B -X utf8 "%~dp0first_test.py"
set "rc=%errorlevel%"
:finish
echo(
echo 按任意键关闭窗口。
pause >nul
if defined PreviousCP chcp %PreviousCP% >nul
exit /b %rc%
