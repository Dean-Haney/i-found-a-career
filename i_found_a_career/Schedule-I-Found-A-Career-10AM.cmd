@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Register-Daily-Launch.ps1" -At "10:00AM"
if errorlevel 1 (
  echo.
  echo Scheduling failed. Right-click this file and choose Run as administrator.
)
echo.
pause
