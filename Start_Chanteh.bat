@echo off
cd /d "%~dp0"
if not exist ".env" copy ".env.example" ".env" >nul
venv\Scripts\python.exe main.py
if errorlevel 1 (
    echo.
    echo [Chanteh] Bot stopped with an error. See messages above / logs\chanteh.log
    pause
)
