# Presence Sensor Dashboard

SmartThings의 조도, 온도, 습도, 재실 이벤트를 조회하는 Windows용 대시보드입니다. 센서별 이력 비교, 시간축 확대, 카메라 기록을 이용한 무인시간 오탐 분석, HTML·CSV 내보내기를 지원합니다.

릴리즈별 변경 사항은 [변경 이력](CHANGELOG.md)에서 확인할 수 있습니다.

## 설치본으로 실행

Windows 10·11 x64 PC에서 `Presence-Sensor-Setup.exe`를 실행합니다. 설치가 끝나면 시작 메뉴에서 **Presence Sensor Dashboard**를 열고 **연결 / 로그인**에서 해당 PC에서 사용할 SmartThings 계정으로 로그인합니다. 설치본에는 대시보드 전용 Python과 SmartThings CLI가 포함됩니다.

최신 설치본을 같은 폴더에 덮어 설치하면 기존 카메라 설정과 저장된 리포트를 계속 사용할 수 있습니다.

## 소스 폴더에서 실행

1. Python 3.9 이상을 설치하고 이 폴더에서 가상환경을 준비합니다.

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. SmartThings CLI를 설치하고 PATH에 추가하거나 `smartthings.exe`를 이 폴더에 둡니다. [SmartThings CLI 다운로드](https://github.com/SmartThingsCommunity/smartthings-cli/releases)
3. `run_dashboard.bat`을 실행합니다. 브라우저에서 **연결 / 로그인**을 누르고 장소와 Room을 선택한 뒤 리포트를 조회합니다.

실행 스크립트는 폴더의 `.venv`를 자동으로 사용합니다. `run_dashboard.bat`은 `SMARTTHINGS_PYTHON`을 지정하면 해당 Python을 우선 사용합니다.

접속 주소는 `http://127.0.0.1:8765`입니다. SmartThings 계정 없이 예제 데이터를 보려면 `run_demo.bat`을 실행합니다. Windows 로그인 시 자동 실행 구성은 [AUTOSTART_README.txt](AUTOSTART_README.txt)를 참고하세요.

카메라 연동 설정, 리포트 추가자료와 측정 기록은 실행한 PC에서 관리합니다.

## 배치 파일

| 용도 | 위치 | 파일 |
| --- | --- | --- |
| 일반 실행 | 프로젝트 루트 | `run_dashboard.bat`, `open_dashboard.bat` |
| 데모 실행 | 프로젝트 루트 | `run_demo.bat` |
| 서버 실행 | 프로젝트 루트 | `run_dashboard_server_only.bat`는 콘솔에 서버를 띄우고, `start_dashboard_server.bat`은 백그라운드로 실행합니다. |
| 진단 | `scripts/diagnostics/` | `check_server.bat`은 Python과 포트를, `diagnostic.bat`은 CLI와 Python 문법을, `VERIFY_VERSION.bat`은 실행 중인 코드 버전을 확인합니다. |
| 자동 시작·감시 | `scripts/startup/` | `install_autostart.bat`으로 등록하고 `uninstall_autostart.bat`으로 해제합니다. `dashboard_guardian.bat`은 실행 중에 서버 응답을 주기적으로 확인합니다. |

이 PC의 이전 버전 적용·복원 배치는 `Backup data/legacy-bat/`에 보관합니다.

## 설치본 빌드

Inno Setup 7이 있는 빌드 PC에서 다음 명령을 실행합니다. 기본 경로 외에 설치한 Inno Setup은 `-CompilerPath`로 `ISCC.exe` 경로를 지정할 수 있습니다.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\installer\build-installer.ps1
```

설치본은 `dist/Presence-Sensor-Setup.exe`에 생성됩니다. `dist/installer-manifest.json`에는 대시보드 버전과 설치본 SHA-256이 기록됩니다.

`-Watch`로 실행하면 대시보드와 배포 구성 파일이 바뀔 때 같은 설치 파일을 다시 만듭니다. 이 빌드 PC에서는 Windows 작업 스케줄러의 **Presence Sensor Installer Builder**가 로그인할 때 감시를 시작합니다. 빌드 로그는 `.installer-cache/installer-watch.log`에 남습니다.
