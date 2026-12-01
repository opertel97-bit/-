@echo off
rem Registers the automatic short-comment tasks (no console window pops up):
rem   every 5 minutes  - comment right after a short goes public (no quota used when nothing is due)
rem   every hour       - full check, also finds shorts scheduled directly in Studio
rem   daily 06:40      - refresh scheduled times of all videos
rem Missed runs (PC off) start right after the PC turns on. Each short gets the comment only once.
cd /d "%~dp0"
for %%n in ("YT shorts comment 1" "YT shorts comment 2" "YT shorts comment 3" "YT shorts comment 4") do schtasks /Delete /F /TN %%n >nul 2>&1
schtasks /Create /F /TN "YT shorts comment quick" /SC MINUTE /MO 5 /TR "wscript.exe \"%~dp0run_hidden.vbs\" \"%~dp0run_comment_quick.bat\""
schtasks /Create /F /TN "YT shorts comment" /SC HOURLY /MO 1 /ST 07:10 /TR "wscript.exe \"%~dp0run_hidden.vbs\" \"%~dp0run_comment.bat\""
schtasks /Create /F /TN "YT shorts refresh" /SC DAILY /ST 06:40 /TR "wscript.exe \"%~dp0run_hidden.vbs\" \"%~dp0run_comment_refresh.bat\""
powershell -NoProfile -Command "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew; foreach ($n in 'YT shorts comment quick','YT shorts comment','YT shorts refresh') { Set-ScheduledTask -TaskName $n -Settings $s | Out-Null }"
echo.
echo Done. Shorts get the channel comment within about 5 minutes of going public (while this PC is on).
echo Log: comment_log.txt
