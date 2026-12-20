@echo off
chcp 65001 >nul
set "BOT_DIR=%~dp0"
echo ========== 24小时后台任务状态 ==========
powershell -NoProfile -Command "Get-ScheduledTask -TaskName 'KanongDingTalkMonitor' -ErrorAction SilentlyContinue | Select-Object TaskName, State | Format-Table -AutoSize; $info = Get-ScheduledTaskInfo -TaskName 'KanongDingTalkMonitor' -ErrorAction SilentlyContinue; if ($info) { Write-Output ('上次启动时间: ' + $info.LastRunTime) }; $script = Join-Path $env:BOT_DIR 'monitor.py'; $procs = Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and ($_.CommandLine -like ('*' + $script + '*') -or $_.CommandLine -like '*kanong-dingtalk-bot*monitor.py*') }; if ($procs) { $procs | Select-Object ProcessId, Name, CreationDate | Format-Table -AutoSize } else { Write-Output '当前未检测到正在运行的 monitor.py 进程' }"
echo ========== 最近 15 条运行日志 ==========
powershell -NoProfile -Command "$log = Join-Path $env:BOT_DIR 'logs\monitor.log'; if (Test-Path $log) { Get-Content $log -Tail 15 -Encoding UTF8 } else { Write-Output '暂无日志文件' }"
pause
