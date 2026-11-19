@echo off
setlocal
cd /d "%~dp0..\.." || exit /b 1
title SmartThings Dashboard Check

echo ===== PYTHON =====
set "PROJECT_PYTHON=.venv\Scripts\python.exe"
if not exist "%PROJECT_PYTHON%" set "PROJECT_PYTHON=runtime\python.exe"
if exist "%PROJECT_PYTHON%" (
  echo Project Python: %PROJECT_PYTHON%
  "%PROJECT_PYTHON%" --version
) else (
  where py 2>nul && py -3 --version
  where python 2>nul && python --version
)

echo.
echo ===== PORT 8765 =====
netstat -ano | findstr ":8765"

echo.
echo ===== MANUAL TEST =====
echo If PORT 8765 is empty, run:
echo "%CD%\run_dashboard.bat"
echo.
pause
