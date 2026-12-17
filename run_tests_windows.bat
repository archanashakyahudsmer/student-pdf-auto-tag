@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Run install_windows.bat first.
  pause
  exit /b 1
)
call .venv\Scripts\activate.bat
python -m unittest discover -s tests -v
if errorlevel 1 (
  echo Some tests failed.
  pause
  exit /b 1
)
echo All tests passed.
pause
