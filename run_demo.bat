@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>&1
if %errorlevel%==0 (
  py -3 smartthings_sensor_dashboard.py --demo
  goto :end
)
where python >nul 2>&1
if %errorlevel%==0 (
  python smartthings_sensor_dashboard.py --demo
  goto :end
)
echo Python 3을 찾지 못했습니다.
pause
:end
