@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Stop-I-Found-A-Career.ps1"
if errorlevel 1 pause
