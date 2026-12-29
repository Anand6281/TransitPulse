@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (echo Run setup_windows.bat first.& pause & exit /b)
echo Getting ready...
.venv\Scripts\python.exe -m pip install -q "psycopg[binary]>=3.2" && .venv\Scripts\python.exe remember.py
pause
