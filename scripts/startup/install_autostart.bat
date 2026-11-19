@echo off
setlocal
title SmartThings Dashboard AutoStart
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0configure_autostart.ps1"
set "RESULT=%ERRORLEVEL%"
pause
exit /b %RESULT%
