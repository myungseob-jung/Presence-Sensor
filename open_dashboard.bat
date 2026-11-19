@echo off
setlocal EnableExtensions
call "%~dp0run_dashboard.bat" %*
exit /b %errorlevel%
