@echo off
setlocal EnableExtensions
title SmartThings Dashboard Server
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0dashboard_launcher.ps1" -Mode Server %*
exit /b %errorlevel%
