@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 (
    echo ERROR: Python Launcher was not found. Install Python 3.11 or newer.
    exit /b 1
)

if not exist ".venv-phase2\Scripts\python.exe" (
    echo Creating isolated Phase 2.1 virtual environment...
    py -3.11 -m venv .venv-phase2
    if errorlevel 1 exit /b 1
)

set "PY=.venv-phase2\Scripts\python.exe"
"%PY%" -m pip install --upgrade pip
if errorlevel 1 exit /b 1
echo.
echo STEP 1: Install PaddlePaddle CPU or GPU into this dedicated environment.
echo Choose the wheel for your Windows GPU driver and CUDA version using:
echo https://www.paddlepaddle.org.cn/en/install/quick
echo.
echo Open a SECOND Command Prompt in this project folder. In that window,
echo run the PaddlePaddle install command using this Python executable:
echo .venv-phase2\Scripts\python.exe -m pip install [selected PaddlePaddle wheel]
echo.
echo After installation succeeds, return to this window and press a key.
pause >nul

"%PY%" -m pip install -r requirements-phase2-layout.txt
if errorlevel 1 exit /b 1

echo.
echo Phase 2.1 optional dependencies installed in .venv-phase2.
echo Verify PaddlePaddle and PaddleOCR imports using the commands in:
echo docs\PHASE_2_1_PPDOC_LAYOUT_V3.md
echo.
echo Then run the PP-DocLayoutV3 benchmark command from that guide.
echo The normal application environment and tagging workflow were not changed.
endlocal
