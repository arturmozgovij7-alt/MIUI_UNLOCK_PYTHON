@echo off
chcp 65001 >nul
cd /d "%~dp0"
python unlock_console.py %*
echo.
pause
