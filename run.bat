@echo off
setlocal
cd /d "%~dp0"
echo Folder: %CD%
if not exist "%~dp0venv\Scripts\python.exe" (
  echo [ERROR] venv not found in %~dp0
  pause
  exit /b 1
)
"%~dp0venv\Scripts\python.exe" "%~dp0bot.py"
echo.
echo Bot stopped. Press any key.
pause