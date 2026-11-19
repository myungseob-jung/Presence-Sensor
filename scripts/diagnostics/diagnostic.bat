@echo off
setlocal
cd /d "%~dp0..\.." || exit /b 1
title SmartThings Dashboard Diagnostic

echo ============================================================
echo SmartThings Dashboard Diagnostic
echo ============================================================
echo.

echo [Current folder]
cd
echo.

echo [Python launcher]
where py 2>nul && py -3 --version
echo.

echo [Python]
where python 2>nul && python --version
set "PROJECT_PYTHON=.venv\Scripts\python.exe"
if not exist "%PROJECT_PYTHON%" set "PROJECT_PYTHON=runtime\python.exe"
if exist "%PROJECT_PYTHON%" (
  echo Project Python: %PROJECT_PYTHON%
  "%PROJECT_PYTHON%" --version
)
echo.

echo [SmartThings CLI]
if exist ".\smartthings.exe" (
  dir ".\smartthings.exe"
  ".\smartthings.exe" --version
) else (
  where smartthings
  smartthings --version
)
echo.

echo [Dashboard file]
dir "smartthings_sensor_dashboard.py"
echo.

echo [Syntax check]
if exist "%PROJECT_PYTHON%" (
  "%PROJECT_PYTHON%" -m py_compile "smartthings_sensor_dashboard.py"
) else (
  where py >nul 2>&1
  if not errorlevel 1 (
    py -3 -m py_compile "smartthings_sensor_dashboard.py"
  ) else (
    python -m py_compile "smartthings_sensor_dashboard.py"
  )
)
set "CHECK_EXIT=%errorlevel%"

echo.
echo ============================================================
echo Diagnostic finished.
echo ============================================================
pause
exit /b %CHECK_EXIT%
