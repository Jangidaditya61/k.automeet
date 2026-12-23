@echo off
rem Stops OBS Auto Record and removes it from start-up.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-AutoRecord.ps1" -Remove
echo.
pause
