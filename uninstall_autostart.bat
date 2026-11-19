@echo off
setlocal
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
del /f /q "%STARTUP%\SmartThings_Dashboard_AutoStart.cmd" >nul 2>&1
del /f /q "%STARTUP%\SmartThings_Dashboard_Guardian.cmd" >nul 2>&1
del /f /q "%STARTUP%\SmartThings Sensor Dashboard.lnk" >nul 2>&1
del /f /q "%STARTUP%\SmartThings Sensor Dashboard Watchdog.lnk" >nul 2>&1
del /f /q "%STARTUP%\SmartThings Sensor Dashboard WatchdogFix.lnk" >nul 2>&1
echo AutoStart removed.
pause
