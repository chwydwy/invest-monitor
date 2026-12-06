# DART-011 병행 실행 — Pi5 배포·운영 절차 (011D에서 이 세션이 SSH로 수행)

v1은 그대로 전송하고, v2는 자기 DB에 결과만 저장한다(전송 없음). 아래 명령은 **사용자가 복사해 실행하는 것이 아니라** 승인 뒤 이 세션이 Windows에서 `ssh pi5 '<명령>'`으로 실행한다. 단계마다 확인과 되돌리기를 붙였다. DART-011C에서는 아무것도 실행하지 않았다.

## 0. 사용자가 할 일 (이것만)

1. **배포 승인** (채팅으로): 아래 1~6단계 실행. 여기에는 `codex/dart-002` 브랜치를 GitHub에 push하는 것이 포함된다(main은 건드리지 않음).
2. **키 전달 방식 선택**: (b) 이 세션이 이 PC의 DPAPI 키를 SSH 표준입력으로 Pi에 씀(권고, 사용자 작업 없음), 또는 (a) 사용자가 Pi에서 직접 키 파일을 만듦. 이미 (a)로 만들어 두었다면 그대로 쓴다(덮어쓰지 않는다).

## 배치

| 항목 | 위치 |
|---|---|
| v1 (변경 없음) | `~/workspace` (main, `deploy_pi.py`가 관리). v2는 여기서 목록 파일만 읽는다 |
| v2 코드 | `~/workspace-v2` (`codex/dart-002` 전용 clone) |
| v2 DB | `~/.local/state/invest-monitor-v2/parallel.sqlite3` (폴더 700) |
| 키 | `~/.config/invest-monitor-v2/gemini.key` (폴더 700, 파일 600) |
| 서비스 | `dart-v2-parallel.service`(oneshot) + `.timer`(평일 08:00–19:50 KST 10분마다) |

`deploy_pi.py`는 바꾸지 않는다. v1 배포는 `~/workspace`에 `origin/main`만 받으므로 v2와 섞이지 않는다.

## 1. 올리기

```sh
# Windows (승인 후): 브랜치만 push
git -C C:/Projects/invest-monitor/.worktrees/dart-002 push origin codex/dart-002
# Pi
ssh pi5 'git -C ~/workspace rev-parse HEAD; git -C ~/workspace status --porcelain | wc -l'      # 전: v1 HEAD 기록
ssh pi5 'url=$(git -C ~/workspace remote get-url origin) && git clone --branch codex/dart-002 --single-branch "$url" ~/workspace-v2'
```

- 확인: `ssh pi5 'git -C ~/workspace-v2 rev-parse HEAD'`가 Windows의 브랜치 커밋과 같다. v1 HEAD와 청결 상태가 전과 같다.
- 이후 갱신: Windows에서 브랜치 push → `ssh pi5 'git -C ~/workspace-v2 pull --ff-only'`. 서비스 재시작은 필요 없다(다음 타이머 실행부터 새 코드).
- 되돌리기: `ssh pi5 'rm -rf ~/workspace-v2'` (v1 영향 없음). GitHub 브랜치는 남겨 두거나 사용자 승인 뒤 삭제.

## 2. 폴더와 키

```sh
ssh pi5 'mkdir -p ~/.local/state/invest-monitor-v2 ~/.config/invest-monitor-v2 && chmod 700 ~/.local/state/invest-monitor-v2 ~/.config/invest-monitor-v2'
# (b) 승인된 경우만. 키는 ssh 표준입력으로만 가고 출력은 "key_push: written" 한 줄
C:/Projects/invest-monitor/stock_monitor/.venv/Scripts/python.exe -X utf8 -B -m dart_v2.key_push --host pi5 --confirm-user-approved
```

- 확인: 3단계 사전 점검의 `key_folder`, `key_file`이 OK.
- 기존 키 파일이 있으면 `exists_not_replaced`로 멈춘다(덮어쓰지 않음).
- 되돌리기: `ssh pi5 'rm -f ~/.config/invest-monitor-v2/gemini.key'`.

## 3. 사전 점검 (읽기 전용)

```sh
ssh pi5 'cd ~/workspace-v2 && python3 -X utf8 -B -m dart_v2.pi_preflight --v1-root ~/workspace'
```

- 확인: 모든 항목 OK, 마지막 줄 `preflight: OK`, 종료 코드 0.
  - 검사 항목: Python 3.11+, sqlite `.backup`, 시간대(Asia/Seoul), 디스크 1 GB 이상, 폴더·키 권한, DB 경로, v1 목록·필터 모듈 일치, 고정값.
  - `v1_root`가 NG(필터 모듈 다름)면 브랜치에 main을 합친 뒤 다시 올린다.
- 선택: `ssh pi5 'cd ~/workspace-v2 && python3 -X utf8 -B -m unittest discover -s dart_v2 -t .'`. 오프라인이고 Windows 전용 시험은 건너뛴다(미검증).

## 4. v1 사본으로 보고서 시험

```sh
ssh pi5 'mkdir -p ~/dart011 && chmod 700 ~/dart011 && python3 -c "import sqlite3,os; h=os.path.expanduser(\"~\"); s=sqlite3.connect(\"file:\"+h+\"/.local/state/invest-monitor/analysis.sqlite3?mode=ro\",uri=True); d=sqlite3.connect(h+\"/dart011/v1-copy.sqlite3\"); s.backup(d); d.close(); s.close()"'
ssh pi5 'cd ~/workspace-v2 && python3 -X utf8 -B -m dart_v2.parallel --db ~/.local/state/invest-monitor-v2/report-check.sqlite3 report --v1-copy ~/dart011/v1-copy.sqlite3 --out ~/dart011/report-check'
```

- v1 원본은 `mode=ro`로만 연다.
- 확인: `report.md`, `report.json`, `judging.csv`, `SHA256SUMS.txt`가 생기고 종료 코드 0. v2 자료가 아직 없으므로 비교 0건이 정상이다.
- 되돌리기: `ssh pi5 'rm -rf ~/dart011/report-check ~/.local/state/invest-monitor-v2/report-check.sqlite3'`.

## 5. 첫 실행 (경계만)

```sh
ssh pi5 'cd ~/workspace-v2 && DART_V2_V1_ROOT=~/workspace python3 -X utf8 -B -m dart_v2.parallel run-once --live --key-source file'
```

- 확인: 출력 `collect.initialized: true`, 추가 0, AI 호출 0, GET 1. 이어서 `... parallel status`로 확인한다.
- 되돌리기: `ssh pi5 'rm -f ~/.local/state/invest-monitor-v2/parallel.sqlite3'` (처음부터 다시).

## 6. 서비스·타이머 설치

```sh
ssh pi5 'cd ~/workspace-v2/dart_v2/systemd && sed "s/USER/pi5dart/g" dart-v2-parallel.service.example | sudo tee /etc/systemd/system/dart-v2-parallel.service >/dev/null && sudo cp dart-v2-parallel.timer.example /etc/systemd/system/dart-v2-parallel.timer && sudo systemctl daemon-reload && sudo systemctl enable --now dart-v2-parallel.timer'
```

- 확인:
  - `systemctl list-timers dart-v2-parallel.timer`에 다음 실행 시각이 보인다.
  - 10분 뒤 `journalctl -u dart-v2-parallel.service -n 30`과 `systemctl show dart-v2-parallel.service -p Result -p ExecMainStatus`가 success / 0이다.
  - v1 `systemctl is-active monitor-pipeline@{dart,news,preprocess,ai,deliver}.service`가 전과 같이 active다.
- 되돌리기: `sudo systemctl disable --now dart-v2-parallel.timer && sudo rm /etc/systemd/system/dart-v2-parallel.{service,timer} && sudo systemctl daemon-reload`.

## 7. 첫날 확인 목록

```sh
ssh pi5 'cd ~/workspace-v2 && python3 -X utf8 -B -m dart_v2.parallel status'
ssh pi5 'systemctl show dart-v2-parallel.service -p CPUUsageNSec -p MemoryPeak -p Result; uptime; free -m'
```

`status`의 `last_24h`로 본다.

| 항목 | 기준 | 벗어나면 |
|---|---|---|
| `skipped_no_receipt` | 0 | 중단 표시 후 RSS 링크 형식 보고 |
| `gets_failed` / `gets` | 실패 0에 가깝게. 차단 페이지(`blocked_page`)가 보이면 | 즉시 `stop` 후 타이머 중지, 보고 |
| `http_429`, `pause_until_kst` | 0, 없음 | 원인 확인. 반복되면 보고 |
| `stop` | null | 사유 확인. 해제는 원인 해결 뒤 `stop --clear` |
| `halts` | 없음 또는 `run_cap` | `daily_cap`은 상한 도달(정상 동작) |
| CPU·메모리 | `MemoryPeak` 300M 미만, Pi 부하 평소 수준 | 타이머 간격·`--max-items` 조정 제안 |
| v1 서비스 | 모두 active, 결과 success | 즉시 v2 타이머 중지 후 보고 |

## 8. 중단과 되돌리기

- 호출만 멈춤: `ssh pi5 'cd ~/workspace-v2 && python3 -X utf8 -B -m dart_v2.parallel stop --reason operator'`. 해제는 `stop --clear`.
- 전체 중지: `ssh pi5 'sudo systemctl disable --now dart-v2-parallel.timer'`
- 완전 제거:
  - 6단계 되돌리기를 하고 `rm -rf ~/workspace-v2`를 한다.
  - DB와 키는 기록 보존을 위해 남긴다. 지우려면 사용자 승인이 필요하다.
- 401·403·서비스 등급 이상·Decision 출력 토큰이면 v2가 스스로 중단 표시를 남긴다. 종료 코드 2·3은 자동 재시작하지 않는다.

## 9. 3일차 보고서와 가져오기

```sh
ssh pi5 'python3 -c "<4단계와 같은 .backup 한 줄>"'          # 새 v1 사본 ~/dart011/v1-copy.sqlite3
ssh pi5 'cd ~/workspace-v2 && python3 -X utf8 -B -m dart_v2.parallel report --v1-copy ~/dart011/v1-copy.sqlite3 --out ~/dart011/report-day3'
ssh pi5 'python3 -c "import sqlite3,os; h=os.path.expanduser(\"~\"); s=sqlite3.connect(\"file:\"+h+\"/.local/state/invest-monitor-v2/parallel.sqlite3?mode=ro\",uri=True); d=sqlite3.connect(h+\"/dart011/parallel-day3.sqlite3\"); s.backup(d); d.close(); s.close()"'
scp -r pi5:dart011/report-day3 pi5:dart011/parallel-day3.sqlite3 "%LOCALAPPDATA%/invest-monitor/dart011/from-pi/"
```

- 가져오는 것: 보고서 폴더와 v2 DB 사본뿐이다. v1 사본과 키는 가져오지 않는다.
- 확인: 가져온 `SHA256SUMS.txt`가 파일 해시와 맞다.
- 사용자 판정: `judging.csv`의 마지막 칸(최대 20건).
