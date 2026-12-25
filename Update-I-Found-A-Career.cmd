@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Update-I-Found-A-Career.ps1"
if errorlevel 1 (
  echo.
  echo Update failed. Close I FOUND A CAREER, then try again.
)
echo.
pause
