@echo off
rem Removes the tasks created by setup_comment_task.bat (old and new names).
schtasks /Delete /F /TN "YT shorts comment" 2>nul
schtasks /Delete /F /TN "YT shorts comment 1" 2>nul
schtasks /Delete /F /TN "YT shorts comment 2" 2>nul
schtasks /Delete /F /TN "YT shorts comment 3" 2>nul
schtasks /Delete /F /TN "YT shorts comment 4" 2>nul
echo Done. Automatic comments are turned off.
