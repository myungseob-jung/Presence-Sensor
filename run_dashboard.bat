@echo off
setlocal EnableExtensions
title SmartThings Dashboard
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0dashboard_launcher.ps1" -Mode Browser %*
exit /b %errorlevel%
