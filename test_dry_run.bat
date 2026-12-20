@echo off
chcp 65001 >nul
cd /d "%~dp0"
python monitor.py --dry-run --limit 3
pause
