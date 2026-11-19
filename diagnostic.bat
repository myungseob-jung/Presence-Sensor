@echo off
setlocal
cd /d "%~dp0"
title SmartThings Dashboard Diagnostic

echo ============================================================
echo SmartThings Dashboard Diagnostic
echo ============================================================
echo.

echo [Current folder]
cd
echo.

echo [Python launcher]
where py
py -3 --version
echo.

echo [Python]
where python
python --version
echo.

echo [SmartThings CLI]
if exist "C:\SmartThings\smartthings.exe" (
  dir "C:\SmartThings\smartthings.exe"
  "C:\SmartThings\smartthings.exe" --version
) else (
  where smartthings
  smartthings --version
)
echo.

echo [Dashboard file]
dir "%~dp0smartthings_sensor_dashboard.py"
echo.

echo [Syntax check]
where py >nul 2>&1
if not errorlevel 1 (
  py -3 -m py_compile "%~dp0smartthings_sensor_dashboard.py"
) else (
  python -m py_compile "%~dp0smartthings_sensor_dashboard.py"
)

echo.
echo ============================================================
echo Diagnostic finished.
echo ============================================================
pause
