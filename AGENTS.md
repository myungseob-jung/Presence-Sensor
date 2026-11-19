# Presence Sensor 작업 안내

대시보드 프로그램이나 배포 구성 파일을 변경하면 Windows 통합 설치본도 함께 갱신한다. 프로젝트 루트에서 아래 명령을 실행한다.

```powershell
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\installer\build-installer.ps1
```

작업을 완료하기 전에 `dist/Presence-Sensor-Setup.exe`가 생성됐는지 확인하고, 설치 파일의 SHA-256을 `dist/installer-manifest.json`의 `installerSha256`과 대조한다. 자동 빌드가 이미 최신 설치본을 생성한 경우 같은 결과를 검증한다.
