' Runs a .bat without showing a console window (used by Task Scheduler).
CreateObject("WScript.Shell").Run """" & WScript.Arguments(0) & """", 0, False
