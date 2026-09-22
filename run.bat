@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Missing .venv. Run install.bat first.
  exit /b 1
)
call .venv\Scripts\python.exe run_pipeline.py %*
exit /b %errorlevel%
