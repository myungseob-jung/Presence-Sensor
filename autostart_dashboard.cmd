@echo off
cd /d "%~dp0" || exit /b 1
call "%~dp0run_dashboard_server_only.bat" %*
exit /b %errorlevel%
