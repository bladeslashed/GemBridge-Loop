@echo off
cd /d "%~dp0"
python --version >nul 2>nul
if %errorlevel%==0 (
    python bridge_server.py
) else (
    py -3 bridge_server.py
)
pause
