@echo off
setlocal
title Presence Sensor - Live Monitor
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0dashboard_monitor.ps1" %*
if errorlevel 1 (
    echo Unable to start the dashboard monitor.
    pause
    exit /b 1
)
