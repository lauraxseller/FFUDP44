@echo off
setlocal
title XNF LIVE - Local + Cloudflare
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [setup] creating Python virtual environment...
  python -m venv .venv || goto :error
  ".venv\Scripts\python.exe" -m pip install --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :error
)

".venv\Scripts\python.exe" run_public.py %*
if errorlevel 1 goto :error
goto :eof

:error
echo.
echo [error] startup failed. Check the messages above and web_logs\ links.
pause
exit /b 1
