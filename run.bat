@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Запуск бота...
"%~dp0venv\Scripts\python.exe" bot.py
echo.
echo Бот остановлен. Нажми любую клавишу.
pause >nul
