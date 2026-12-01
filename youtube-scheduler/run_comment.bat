@echo off
rem Hourly full check (also finds shorts scheduled in Studio). Run by Task Scheduler.
cd /d "%~dp0"
python yt.py comment --execute --auto >> comment_log.txt 2>&1
if errorlevel 3 powershell -NoProfile -Command "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.MessageBox]::Show('YouTube auto comment stopped: Google login expired.' + [Environment]::NewLine + 'Open cmd in the youtube-scheduler folder and run:  python yt.py auth', 'YT auto comment')" >nul
