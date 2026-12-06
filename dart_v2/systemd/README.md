# DART-011 병행 실행 (Pi5) 초안

이 폴더의 두 파일은 **초안**이다. DART-011C 승인 전에는 설치하지 않는다. v1은 그대로 전송하고, v2는 자기 DB에 결과만 저장한다(전송 없음).

## 필요한 것

- Python 3.11 이상(Raspberry Pi OS bookworm 기본 `python3`). 표준 라이브러리만 쓴다. pip 설치 없음, tzdata 불필요.
- 배포된 저장소 checkout(`/home/USER/workspace`). v2는 같은 checkout의 `dart_monitor` 목록 파일과 순수 필터 함수만 읽는다.
- Gemini 키 파일 `~/.config/invest-monitor-v2/gemini.key` (소유자만 읽기, `chmod 600`). v1 설정 폴더에 두지 않는다. 환경변수 `DART_V2_GEMINI_API_KEY`도 되지만 unit 파일에 키를 적지 않는다.
- DB 폴더 `~/.local/state/invest-monitor-v2/` (`chmod 700`). v1 폴더(`~/.local/state/invest-monitor`)와 다르다.

## 설치 (승인 후, 사용자가 실행)

```sh
mkdir -p ~/.local/state/invest-monitor-v2 ~/.config/invest-monitor-v2
chmod 700 ~/.local/state/invest-monitor-v2 ~/.config/invest-monitor-v2
# 키 파일은 편집기로 만들고 셸 기록에 남기지 않는다
chmod 600 ~/.config/invest-monitor-v2/gemini.key
cd ~/workspace && python3 -X utf8 -B -m dart_v2.parallel status
sudo cp dart_v2/systemd/dart-v2-parallel.service.example /etc/systemd/system/dart-v2-parallel.service
sudo cp dart_v2/systemd/dart-v2-parallel.timer.example /etc/systemd/system/dart-v2-parallel.timer
sudo sed -i 's/USER/<계정>/g' /etc/systemd/system/dart-v2-parallel.service
sudo systemctl daemon-reload
sudo systemctl enable --now dart-v2-parallel.timer
```

## 확인과 중지

```sh
systemctl list-timers dart-v2-parallel.timer
journalctl -u dart-v2-parallel.service -n 50
cd ~/workspace && python3 -X utf8 -B -m dart_v2.parallel status
# 호출만 멈춤(수집은 계속): 중단 표시
python3 -X utf8 -B -m dart_v2.parallel stop --reason operator
# 중단 표시 해제
python3 -X utf8 -B -m dart_v2.parallel stop --clear
# 전체 중지
sudo systemctl disable --now dart-v2-parallel.timer
```

401·403·서비스 등급 이상·Decision 출력 토큰이 나오면 v2가 스스로 중단 표시를 남기고 이후 호출을 하지 않는다. 원인을 확인한 뒤에만 `stop --clear`로 푼다. 종료 코드 2(설정·경로 오류)와 3(중단)은 자동 재시작하지 않는다.

## 비교 보고서 (Pi에서 만들고 결과만 가져온다)

```sh
# v1 DB는 직접 열지 않고 .backup으로 사본을 만든다 (v1 실행 중에도 안전)
sqlite3 ~/.local/state/invest-monitor/analysis.sqlite3 ".backup '/home/<계정>/dart011-v1-copy.sqlite3'"
# sqlite3 명령이 없으면 같은 일을 Python으로 (원본은 읽기 전용으로 연다)
python3 -c "import sqlite3,os; h=os.path.expanduser('~'); s=sqlite3.connect('file:'+h+'/.local/state/invest-monitor/analysis.sqlite3?mode=ro',uri=True); d=sqlite3.connect(h+'/dart011-v1-copy.sqlite3'); s.backup(d); d.close(); s.close()"
cd ~/workspace && python3 -X utf8 -B -m dart_v2.parallel report \
  --v1-copy ~/dart011-v1-copy.sqlite3 --out ~/dart011-report
```

가져올 것: `~/dart011-report/`(report.md, report.json, judging.csv, SHA256SUMS.txt)와 `~/.local/state/invest-monitor-v2/parallel.sqlite3`. v1 사본과 키 파일은 가져오지 않는다. v1 DB 경로는 Pi 설정에 따라 다를 수 있으니 사본 전에 확인한다.

## 배포 도구 대응 (바꾸지 않음, 목록만)

`deploy_pi.py`는 현재 `dart_v2/*.py` 변경을 "unmapped service"로 막는다. 병행 배포에는 다음 변경이 필요하다(DART-011C에서 별도 승인).

1. `validate_service_scope`: `dart_v2/` 경로를 허용한다.
2. `required_restarts`: `dart_v2/` 변경은 v1 서비스를 재시작하지 않는다. 필요하면 `dart-v2-parallel.timer`만 다룬다.
3. 원격 점검: `dart-v2-parallel.service`/`.timer`의 존재·상태를 보고에 넣는다(설치는 수동).
4. `SECRET_SUFFIXES`에 이미 `.sqlite3`·`.key`가 있어 DB와 키는 배포 대상에서 빠진다(변경 불필요).
