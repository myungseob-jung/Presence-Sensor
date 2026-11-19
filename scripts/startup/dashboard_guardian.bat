@echo off
setlocal EnableExtensions
cd /d "%~dp0..\.." || exit /b 1
title SmartThings Dashboard Guardian

:LOOP
powershell.exe -NoProfile -Command "try{$r=Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 'http://127.0.0.1:8765/api/health';if($r.StatusCode -eq 200){exit 0}else{exit 1}}catch{exit 1}"
if errorlevel 1 (
  echo [%date% %time%] Health DOWN - start server >> "%CD%\dashboard_guardian.log"
  call "%CD%\start_dashboard_server.bat"
  if errorlevel 1 echo [%date% %time%] Server start FAILED >> "%CD%\dashboard_guardian.log"
)
timeout /t 5 /nobreak >nul
goto LOOP
