@echo off
chcp 65001 >nul
echo 正在停止并暂停 24 小时后台推送任务...
powershell -NoProfile -Command "Stop-ScheduledTask -TaskName 'KanongDingTalkMonitor' -ErrorAction SilentlyContinue; Disable-ScheduledTask -TaskName 'KanongDingTalkMonitor' -ErrorAction SilentlyContinue | Out-Null; Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*kanong-dingtalk-bot*monitor.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo 已停止 24 小时推送任务（随时可双击 24h_start.bat 重新开启）。
pause
