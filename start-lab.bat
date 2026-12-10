@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start-lab.ps1" -GenerateSecrets -ReuseContainerCredentials %*
exit /b %errorlevel%
