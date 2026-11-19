@echo off
setlocal
cd /d C:\SmartThings
title SmartThings Dashboard AutoStart

set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"

del /f /q "%STARTUP%\SmartThings_Dashboard_Guardian.cmd" >nul 2>&1
del /f /q "%STARTUP%\SmartThings Sensor Dashboard.lnk" >nul 2>&1
del /f /q "%STARTUP%\SmartThings Sensor Dashboard Watchdog.lnk" >nul 2>&1
del /f /q "%STARTUP%\SmartThings Sensor Dashboard WatchdogFix.lnk" >nul 2>&1
del /f /q "%STARTUP%\SmartThings_Dashboard_AutoStart.cmd" >nul 2>&1

copy /y C:\SmartThings\autostart_dashboard.cmd "%STARTUP%\SmartThings_Dashboard_AutoStart.cmd" >nul
if errorlevel 1 (
  echo ERROR: Could not register Windows Startup.
  pause
  exit /b 1
)

echo AutoStart registered.
echo Starting dashboard server now...

start "SmartThings Dashboard Server" /min C:\SmartThings\run_dashboard_server_only.bat

echo.
echo Wait 5 seconds, then open:
echo http://127.0.0.1:8765
echo.
echo After next Windows login, the server will start automatically.
pause
