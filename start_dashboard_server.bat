@echo off
setlocal EnableExtensions
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0dashboard_launcher.ps1" -Mode Background %* >> "%~dp0dashboard_server.log" 2>&1
exit /b %errorlevel%
