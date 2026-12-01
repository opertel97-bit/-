@echo off
rem Removes all automatic short-comment tasks (old and new names).
for %%n in ("YT shorts comment quick" "YT shorts comment" "YT shorts refresh" "YT shorts comment 1" "YT shorts comment 2" "YT shorts comment 3" "YT shorts comment 4") do schtasks /Delete /F /TN %%n >nul 2>&1
echo Done. Automatic comments are turned off.
