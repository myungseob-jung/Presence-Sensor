# Presence Sensor Dashboard

SmartThings의 조도, 온도, 습도, 재실 이벤트를 조회하는 Windows용 대시보드입니다. 센서별 이력 비교, 시간축 확대, 카메라 기록을 이용한 무인시간 오탐 분석, HTML·CSV 내보내기를 지원합니다.

## Windows에서 실행

1. Python 3.9 이상을 설치하고 `python -m pip install tzdata`를 실행합니다.
2. SmartThings CLI를 설치하고 PATH에 추가하거나 `smartthings.exe`를 이 폴더에 둡니다. [SmartThings CLI 다운로드](https://github.com/SmartThingsCommunity/smartthings-cli/releases)
3. `run_dashboard.bat`을 실행합니다. 브라우저에서 **연결 / 로그인**을 누르고 장소와 Room을 선택한 뒤 리포트를 조회합니다.

접속 주소는 `http://127.0.0.1:8765`입니다. SmartThings 계정 없이 예제 데이터를 보려면 `run_demo.bat`을 실행합니다. Windows 로그인 시 자동 실행 구성은 [AUTOSTART_README.txt](AUTOSTART_README.txt)를 참고하세요.

카메라 연동 설정, 리포트 추가자료와 측정 기록은 실행한 PC에서 관리합니다.
