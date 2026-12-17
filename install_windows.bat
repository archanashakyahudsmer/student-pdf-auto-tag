@echo off
setlocal
cd /d "%~dp0"
echo ============================================
echo   AUTOMATIC PDF TAGGING - INSTALLER v0.6.64
echo ============================================
where py >nul 2>nul
if %errorlevel%==0 (
  py -3.11 --version >nul 2>nul
  if %errorlevel%==0 (py -3.11 -m venv .venv) else (py -3 -m venv .venv)
) else (
  python -m venv .venv
)
if not exist .venv\Scripts\python.exe (
  echo ERROR: Python 3.11 or newer was not found.
  echo Install Python 3.11+ and run this file again.
  pause
  exit /b 1
)
.venv\Scripts\python.exe -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
  echo ERROR: This project requires Python 3.11 or newer.
  pause
  exit /b 1
)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
if errorlevel 1 goto :failed
python -m pip install -r requirements.txt
if errorlevel 1 goto :failed
echo.
echo Installation complete. Run start_windows.bat to launch the application.
pause
exit /b 0
:failed
echo Installation failed. Check the error above.
pause
exit /b 1
