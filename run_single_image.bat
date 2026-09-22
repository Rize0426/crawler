@echo off
rem 单图生图测试入口；所有成功和失败路径都会停留在窗口中。
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "python_exe=%~dp0.venv\Scripts\python.exe"
set "exit_code=1"

if not exist "%python_exe%" goto missing_python

"%python_exe%" -m app.single_image_generation.cli %*
set "exit_code=%ERRORLEVEL%"
goto finish

:missing_python
echo Missing .venv. Run install.bat first.

:finish
echo.
if not "%exit_code%"=="0" echo Task failed. See fatal_error.json in the latest output folder.
if "%exit_code%"=="0" echo Task finished. See output\single-image for results.
echo Press any key to close this window.
pause
exit /b %exit_code%
