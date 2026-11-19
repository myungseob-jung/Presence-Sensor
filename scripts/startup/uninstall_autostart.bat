@echo off
setlocal
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0configure_autostart.ps1" -Uninstall
set "RESULT=%ERRORLEVEL%"
pause
exit /b %RESULT%
