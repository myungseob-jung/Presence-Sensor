@echo off
setlocal EnableExtensions
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\..\dashboard_launcher.ps1" -Mode Verify %*
set "VERIFY_EXIT=%errorlevel%"
pause
exit /b %VERIFY_EXIT%
