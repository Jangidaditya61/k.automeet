@echo off
rem Installs OBS Auto Record for the portable OBS in this Custom OBS folder and starts it.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-AutoRecord.ps1"
echo.
pause
