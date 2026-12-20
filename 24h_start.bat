@echo off
chcp 65001 >nul
echo 正在启用并启动 24 小时后台推送任务...
powershell -NoProfile -Command "Enable-ScheduledTask -TaskName 'KanongDingTalkMonitor' | Out-Null; Start-ScheduledTask -TaskName 'KanongDingTalkMonitor'"
timeout /t 2 >nul
call "%~dp024h_status.bat"
