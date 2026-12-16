# SmartThings 재실 센서 모니터

## 서버 PC에서 계정별 자동 수집 (V0.1.42)

기본 화면은 기존 계정 1입니다. 추가 계정이 필요하면 서버 PC에서 [계정 2](http://127.0.0.1:8765/accounts/2/) 또는 [계정 3](http://127.0.0.1:8765/accounts/3/)을 선택하고 **연결 / 로그인**을 누르세요. 한 번에 하나씩 Samsung 계정을 확인해 인증하고 장소와 센서 목록을 확인하세요. 브라우저에서 계정 탭을 바꾸거나 창을 닫아도 등록된 계정은 각각 수집합니다. **로그아웃**은 현재 계정만 수집과 자동 복원을 중지합니다.

계정 1의 경로는 그대로입니다. 계정 2와 3은 설치 폴더의 `accounts/2`, `accounts/3` 아래에 SQLite, 로컬 CSV, 설정, 리포트와 복원 표시를 분리합니다. 네트워크 CSV도 설정된 경로 아래 같은 하위 폴더를 사용합니다. 저장 영역은 슬롯 기준이므로 다른 사람의 계정으로 기존 슬롯을 재사용하지 마세요. 추가 CLI 설정은 Windows 사용자별 `%LOCALAPPDATA%\PresenceSensor` 아래 설치 경로별로 나뉩니다. 설치 위치를 옮기면 다시 인증해야 합니다.

서버 시작 시 계정 1부터 복원을 시도하며 2와 3은 각각 10초와 20초 뒤에 시작합니다. 로그인하지 않은 슬롯은 수집하지 않습니다. 복원에 실패하면 해당 계정에서 다시 연결하세요. LAN 조회는 기존 계정 1만 제공합니다.

## 사내망 접속

기본 대역 밖의 PC나 모바일은 `.lan/config.json`의 `allowedClients` 배열에 개별 사설 IPv4 주소로 추가할 수 있습니다. 변경 후 관리자 PowerShell에서 `.\presence-lan.ps1 -Action Firewall`을 실행하고 `.\presence-lan.ps1`로 프록시 설정을 다시 적용합니다. IP 주소를 기준으로 허용하므로 주소가 바뀌면 같은 주소를 배정받은 다른 기기에도 권한이 넘어갑니다. 가능하면 사내 DHCP에서 기기별 주소를 예약하세요.

서버 PC에서 `run_dashboard.bat`을 실행하고 [로컬 화면](http://127.0.0.1:8765/)에서 SmartThings에 연결합니다.
허용한 사내망의 PC와 모바일에서 `http://서버IP:포트/`를 엽니다. 실제 주소는 실행기가 표시하며 `.lan/config.json`의 serverIp와 webPort로 정합니다.
목록이 비어 있으면 서버에서 연결을 마친 뒤 **서버 목록 새로고침**을 누릅니다.
서버가 실행 중이어야 합니다. 게스트 Wi-Fi, 다른 VLAN, 무선 단말 격리 환경에서는 접속이 제한됩니다.

별도 인증과 TLS 없이 허용 대역 전체에서 센서 이력, 카메라 이벤트, 보고서와 첨부 내용을 열람하고 내려받을 수 있습니다.
신뢰하는 사내망에서만 사용합니다. 브라우저 세션 쿠키는 조회 작업 분리용이며 마지막 사용 후 30분 동안 유지됩니다.
리포트 조회 시작 시 세션을 만들며 최대 32개를 지원합니다. 한 세션에서 완료한 최근 10개 작업의 결과를 보관합니다. 새 조회와 분석은 최신 CSV를 사용하고 작업별 CSV 다운로드는 조회 시점 결과를 유지합니다. LAN의 HTML 보고서는 서버에 파일로 남기지 않습니다. 저장 및 계정 관리는 로컬에서 수행합니다.

설치본은 전용 `nginx/nginx.exe`와 라이선스를 포함합니다. 설치 업데이트 시 기존 `.lan/config.json`은 유지됩니다.
서버 주소는 고정하거나 DHCP 예약을 권장합니다. 다음은 서버 PC에서 처음 공유할 때의 절차입니다.

1. 설치 폴더에 `.lan` 폴더를 만들고 `lan-config.example.json`을 `.lan/config.json`으로 복사합니다. serverIp, webPort, allowedNetwork(사설 IPv4 CIDR), interfaceAlias(Windows 어댑터 이름)를 설정합니다. nginxPath는 설치 폴더 기준 상대 경로입니다. `powershell.exe -ExecutionPolicy Bypass -File .\presence-lan.ps1 -Action Test`로 설정을 검사합니다.
2. 설치 폴더의 관리자 PowerShell에서 `powershell.exe -ExecutionPolicy Bypass -File .\presence-lan.ps1 -Action Firewall`을 실행합니다.
3. 일반 PowerShell에서 `New-Item -ItemType File -Force .lan\enabled`를 실행하고 `run_dashboard.bat`을 시작합니다. 로컬 실행기에서 프록시를 함께 시작합니다.
4. 공유를 중단하려면 `.lan\enabled`를 지우고 `powershell.exe -ExecutionPolicy Bypass -File .\presence-lan.ps1 -Action Stop`을 실행합니다. 관리자 PowerShell에서 같은 명령의 동작을 `RemoveFirewall`로 바꿔 규칙을 제거합니다.

주소나 프로그램 경로를 바꿀 때는 기존 설정으로 Stop을 실행한 후 설정을 바꾸고 Test, Firewall, Start 순서로 적용합니다.
LAN에서는 IP별로 보고서 생성과 HTML 합계 초당 1회, 오탐 분석과 카메라 이벤트 합계 초당 5회를 기준으로 짧은 연속 요청을 허용합니다. 초과하면 HTTP 429를 반환합니다.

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

서버 PC에서 **자동로그인**으로 기존 CLI 세션을 연결합니다. 최초 로그인은 서버 PC에서 완료합니다. 연결하면 브라우저나 방 선택과 관계없이 장치 목록 전체의 최근 7일 이력을 수집하고 이후 각 수집 완료 5분 뒤에 다음 수집을 시작합니다. 장치별로 마지막 성공 시점에서 2분을 겹쳐 조회하고 이벤트를 중복 제거해 KST 기준 `YYYY-MM-DD.csv`에 병합합니다. 실패한 장치는 이전 성공 시점부터 다시 시도합니다. CLI 보관 기간을 지난 누락 기록은 복구할 수 없습니다.

서버 PC 상태 표시줄에서 수집 시각과 성공 장치 수를 확인합니다. 브라우저를 닫아도 서버가 실행 중이면 계속 수집합니다. 서버 종료, 절전 및 로그아웃 중에는 중단됩니다. 연결 성공 시 빈 파일 `.resume-smartthings`를 남겨 다음 서버 시작 시 CLI 세션을 한 번 복원합니다. 명시적으로 로그아웃하면 이 파일을 지웁니다. 로그인 정보는 이 파일에 저장하지 않습니다. 자동 복원 실패 시 서버 PC에서 다시 연결하세요. 장치를 추가한 경우 서버 PC에서 **자동로그인**으로 목록을 갱신하세요.

리포트는 CLI 이력과 CSV를 합칩니다. 장치 목록이 로드된 상태에서 CLI 이력 조회가 실패하면 저장된 기록이 있는 범위만 경고와 함께 표시합니다. 대시보드의 표시 건수 상한은 자동 수집을 제한하지 않습니다.

### 장기 조회

조회 범위는 최대 31일입니다. 기준은 서버의 현재 시각에서 7일 전입니다. 이보다 오래된 구간은 날짜별 CSV에서 가져옵니다. 최근 7일은 CLI 이력과 보관된 이벤트를 합쳐 중복을 제거합니다. 현재까지 10일, 20일, 30일을 조회하면 앞 3일, 13일, 23일은 각각 CSV 구간입니다. 종료 시각도 기준보다 과거라면 전체를 CSV에서 조회합니다.

장치별 상한은 CLI 조회에만 적용합니다. 요청한 기간 안에서 선택한 장치의 CSV 기록과 CLI 조회 구간을 합치고 중복 이벤트를 제거합니다. 20일을 요청해도 최근 15일치 CSV에 CLI 7일이 포함되면 실제 집계는 15일입니다. 앞 5일은 날짜별 집계와 Report CSV에 **0건 · 탐지기록 없음**으로 표시합니다. 중간에 보관 기록이 없는 날도 같은 방식으로 표시합니다. CLI 조회에 성공했지만 이벤트가 없는 날은 **0건 · 조회 완료**로 구분합니다. 날짜별 표는 한국 시간 자정에 날짜를 나누므로 시간 단위 조회에서는 양쪽 끝의 일부 날짜가 각각 포함됩니다. 원본 CSV에는 표시용 이벤트를 추가하지 않습니다.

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
