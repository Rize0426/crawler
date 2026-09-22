@echo off
setlocal
cd /d "%~dp0"
where python >nul 2>nul || (
  echo Python was not found on PATH. Install Python 3.12 or newer first.
  exit /b 1
)
python -m venv --clear .venv || exit /b 1
call .venv\Scripts\python.exe -m pip install --upgrade pip || exit /b 1
call .venv\Scripts\python.exe -m pip install -r requirements.txt || exit /b 1
call .venv\Scripts\playwright.exe install chromium || exit /b 1
echo Environment installation completed.
