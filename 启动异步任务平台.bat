@echo off
setlocal
pushd "%~dp0" || exit /b 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0frontend\start.ps1" %*
set "DEMO_EXIT=%ERRORLEVEL%"
popd
if not "%DEMO_EXIT%"=="0" if /i "%DEMO_NO_PAUSE%" neq "1" pause
exit /b %DEMO_EXIT%
