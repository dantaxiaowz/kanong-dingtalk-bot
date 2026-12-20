@echo off
chcp 65001 >nul
set "BOT_DIR=%~dp0"
echo 正在停止并暂停 24 小时后台推送任务...
powershell -NoProfile -Command "Stop-ScheduledTask -TaskName 'KanongDingTalkMonitor' -ErrorAction SilentlyContinue; Disable-ScheduledTask -TaskName 'KanongDingTalkMonitor' -ErrorAction SilentlyContinue | Out-Null; $script = Join-Path $env:BOT_DIR 'monitor.py'; Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and ($_.CommandLine -like ('*' + $script + '*') -or $_.CommandLine -like '*kanong-dingtalk-bot*monitor.py*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo 已停止 24 小时推送任务（随时可双击 24h_start.bat 重新开启）。
pause
