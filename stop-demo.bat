@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop-platform.ps1" -Instance dashboard
exit /b %errorlevel%
