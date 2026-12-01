@echo off
rem Photo review: sets itself up the first time, then opens in your browser.
cd /d "%~dp0"
if exist .venv\ready.txt goto run
echo Setting up. This takes a few minutes the first time...
if not exist .venv\Scripts\python.exe (
  py -3 -m venv .venv || python -m venv .venv
)
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\python -m pip install -r requirements.txt
if errorlevel 1 goto failed
echo.
choice /c YN /m "Also install the optional 'not interesting' detector (about 1 GB)"
if errorlevel 2 goto done
.venv\Scripts\python -m pip install -r requirements-ai.txt
if errorlevel 1 echo The optional detector didn't install. The tool works without it; run this again later to retry.
:done
echo ok> .venv\ready.txt
:run
.venv\Scripts\python review.py
pause
goto :eof
:failed
echo.
echo Setup didn't finish (often a dropped internet connection). Run this again to carry on.
pause
