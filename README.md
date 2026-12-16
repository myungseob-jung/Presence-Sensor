# SmartThings 재실 센서 모니터

SmartThings의 조도, 온도, 습도, 재실 이벤트를 조회하는 Windows용 대시보드입니다. 센서별 이력 비교, 시간축 확대, 카메라 기록과 주말·공휴일 24시간 옵션을 이용한 무인시간 오탐 분석, 시간대별 오탐 추이와 발생 사례 확인, HTML·CSV 내보내기를 지원합니다.

릴리즈별 변경 사항은 [변경 이력](CHANGELOG.md)에서 확인할 수 있습니다.

## 설치본으로 실행

Windows 10·11 x64 PC에서 `Presence-Sensor-Setup.exe`를 실행합니다. 설치가 끝나면 시작 메뉴에서 **SmartThings 재실 센서 모니터**를 열고 **연결 / 로그인**에서 해당 PC에서 사용할 SmartThings 계정으로 로그인합니다. 설치본에는 대시보드 전용 Python과 SmartThings CLI가 포함됩니다.

최신 설치본을 같은 폴더에 덮어 설치하면 기존 카메라 설정, 저장된 리포트와 `Raw CSV` 이력을 계속 사용할 수 있습니다. 다른 PC에서는 설치 후 설치 폴더의 `raw_archive_config.json`을 열고 `networkPath`에 해당 PC에서 접근 가능한 UNC 공유 경로를 입력하세요. `Y:\...`처럼 매핑한 드라이브보다 `\\서버\공유이름\...` 형식의 UNC 경로를 권장합니다. 설치본은 기존 설정 파일을 업데이트 시 덮어쓰지 않습니다.

설치 마지막 화면에도 경로 설정 안내가 표시되며, 설치 폴더에 포함된 [Raw CSV 설정 안내](RAW_CSV_SETUP.txt)를 참고할 수 있습니다.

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

Raw CSV 경로는 `raw_archive_config.json`에서 설정합니다. `networkPath`에 UNC 경로를 입력하면 해당 네트워크 폴더를 기본 저장소로 사용합니다. 네트워크에 연결할 수 없을 때는 실행 폴더의 `Raw CSV`로 임시 저장하고, 조회 시 네트워크와 로컬 파일을 모두 읽습니다. 네트워크가 복구되면 저장되는 날짜의 로컬 fallback 데이터도 네트워크 CSV에 병합 복사합니다. 기존 로컬 fallback 파일은 자동 삭제하지 않습니다. CSV는 CLI 이력과 유사하게 `time, deviceId, deviceName, component, capability, attribute, value, unit` 순으로 출력하며, `time`은 KST 기준 `YYYY-MM-DD HH:MM:SS`이고 최신 이벤트가 위에 옵니다. `event_identity`와 `raw_json`은 정확한 중복 제거 및 복원용으로 뒤에 보존됩니다.

Windows 통합 설치본은 설치 폴더에 `raw_archive_config.json`을 만들며, 처음 설치할 때만 기본 설정 파일을 생성합니다. 예를 들어 `\\192.168.2.248\공유이름\SmartThings\Presence Sensor\Raw CSV`라면 JSON에서 다음처럼 백슬래시를 두 번 써서 입력합니다.

```json
{
  "networkPath": "\\\\192.168.2.248\\공유이름\\SmartThings\\Presence Sensor\\Raw CSV"
}
```

경로를 수정한 뒤 `run_dashboard.bat`을 다시 실행하면 설정을 반영합니다. 대시보드 상태 표시줄의 **Raw CSV 네트워크 저장** 문구로 적용 여부를 확인할 수 있습니다. 네트워크 경로를 비워 두면 로컬 fallback만 사용합니다.

리포트 조회에 성공하면 원본 History 이벤트를 이벤트 날짜별 `YYYY-MM-DD.csv`에 누적하고, 대시보드가 실행 중이며 리포트를 조회한 상태라면 마지막으로 조회한 Location/Room의 최근 7일 이력도 매일 03:00 이후 자동 보관합니다. CSV에 저장되기 전 이미 유실된 이벤트는 복구할 수 없습니다.

리포트는 현재 시각 기준 최근 7일 구간을 SmartThings History에서 조회하고 보관 CSV와 병합합니다. 테스트 시작일이 7일보다 앞서면 해당 구간은 보관 CSV에서 복원합니다.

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
