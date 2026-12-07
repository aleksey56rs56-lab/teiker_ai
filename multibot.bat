@echo off
setlocal
cd /d "%~dp0"
echo Multi-bot launcher
if not exist "%~dp0venv\Scripts\python.exe" (
  echo [ERROR] venv not found
  pause
  exit /b 1
)
"%~dp0venv\Scripts\python.exe" "%~dp0multibot.py"
pause