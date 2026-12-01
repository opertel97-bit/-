@echo off
rem Once a day: re-reads all scheduled videos (incl. shorts scheduled in Studio) so the 5-minute check knows their times.
cd /d "%~dp0"
python yt.py comment --execute --auto --refresh >> comment_log.txt 2>&1
if errorlevel 3 powershell -NoProfile -Command "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.MessageBox]::Show('YouTube auto comment stopped: Google login expired.' + [Environment]::NewLine + 'Open cmd in the youtube-scheduler folder and run:  python yt.py auth', 'YT auto comment')" >nul
