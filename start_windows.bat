@echo off
setlocal
cd /d "%~dp0"
echo ============================================
echo   AUTOMATIC PDF TAGGING v0.6.64
echo ============================================
if not exist .venv\Scripts\python.exe (
  echo ERROR: Python environment is missing.
  echo Run install_windows.bat first.
  pause
  exit /b 1
)
call .venv\Scripts\activate.bat
python tools\launch_local.py
if errorlevel 1 (
  echo.
  echo The application did not start. Read the error above.
  pause
  exit /b 1
)
