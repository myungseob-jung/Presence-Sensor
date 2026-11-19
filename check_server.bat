@echo off
setlocal
cd /d C:\SmartThings
title SmartThings Dashboard Check

echo ===== PYTHON =====
where py
py -3 --version
where python
python --version

echo.
echo ===== PORT 8765 =====
netstat -ano | findstr ":8765"

echo.
echo ===== MANUAL TEST =====
echo If PORT 8765 is empty, run:
echo C:\SmartThings\run_dashboard.bat
echo.
pause
