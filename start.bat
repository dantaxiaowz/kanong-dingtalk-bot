@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 启动 51kanong 论坛 -> 钉钉群持续监控（按 Ctrl+C 停止）...
python monitor.py
pause
