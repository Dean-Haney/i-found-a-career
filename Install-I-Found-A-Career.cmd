@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-I-Found-A-Career.ps1"
if errorlevel 1 (
  echo.
  echo Installation did not finish. Read the message above.
)
echo.
pause
