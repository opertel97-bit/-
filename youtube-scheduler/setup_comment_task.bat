@echo off
rem Registers ONE Windows task that runs run_comment.bat every hour (at :10), and also right after the PC turns on
rem if a run was missed. Old fixed-time tasks are removed. Comments are posted once per short, so hourly is safe.
cd /d "%~dp0"
schtasks /Delete /F /TN "YT shorts comment 1" >nul 2>&1
schtasks /Delete /F /TN "YT shorts comment 2" >nul 2>&1
schtasks /Delete /F /TN "YT shorts comment 3" >nul 2>&1
schtasks /Delete /F /TN "YT shorts comment 4" >nul 2>&1
schtasks /Create /F /TN "YT shorts comment" /SC HOURLY /MO 1 /ST 07:10 /TR "\"%~dp0run_comment.bat\""
powershell -NoProfile -Command "Set-ScheduledTask -TaskName 'YT shorts comment' -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries) | Out-Null"
echo.
echo Done. Every hour (and right after the PC turns on) newly published shorts get the channel comment.
echo Log: comment_log.txt
