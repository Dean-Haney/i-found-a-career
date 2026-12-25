@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-I-Found-A-Career.ps1"
if errorlevel 1 pause
