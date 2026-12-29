@echo off
cd /d "%~dp0"
where py >nul 2>nul && (py -3 setup_claude.py) || (python setup_claude.py)
pause
