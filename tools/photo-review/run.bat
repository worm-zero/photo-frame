@echo off
rem Photo review: sets itself up the first time, then opens in your browser.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Setting up for the first time. This takes a few minutes...
  py -3 -m venv .venv || python -m venv .venv
  .venv\Scripts\python -m pip install --upgrade pip
  .venv\Scripts\pip install -r requirements.txt
  echo.
  choice /c YN /m "Also install the optional 'not interesting' detector (about 1 GB)"
  if errorlevel 2 goto run
  .venv\Scripts\pip install -r requirements-ai.txt
)
:run
.venv\Scripts\python review.py
pause
