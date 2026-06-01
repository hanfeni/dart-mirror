# DART Mirror

한국 금융감독원 **OpenDART**(전자공시) 데이터를 본인의 로컬 PC로 안전하게 미러링하는 배치 도구.
상장사 전체(약 3,967곳)의 **기업개황·공시목록·재무제표·지분** 데이터를 일일 호출 한도 안에서
며칠에 걸쳐 적재합니다. 중간에 끊겨도 받은 곳부터 이어받고(resume), 같은 데이터를 두 번 받지 않습니다(멱등).

> ⚠️ **본인 키 필요**: 이 리포에는 데이터가 포함되어 있지 않습니다. OpenDART에서 **무료 인증키**를 직접 발급받아
> 본인 디스크에 적재합니다. 데이터를 공유하는 것이 아니라 "받는 방법(코드)"을 공유하는 셀프 호스팅 도구입니다.

---

## 🤖 Agent Quickstart (코딩 에이전트 전용 — 이대로 끝까지 실행)

> **코딩 에이전트(Claude Code 등)에게**: "이 리포 클론하고 README대로 진행" 같은 지시를 받았다면,
> **아래 6단계를 순서대로 끝까지 자율 수행**하세요. 중간에 멈추는 유일한 지점은 **API 키**(아래 ②) 하나입니다.
> 키가 프롬프트/환경에 주어졌으면 멈추지 말고 ⑥까지 완주하고, 없으면 ②에서 사용자에게 키를 요청하세요.
>
> 💾 **데이터 저장 위치 = 클론한 폴더 안**입니다. 모든 데이터(`db/`·`raw/`·`parquet/`)가 리포 루트 하위에 쌓이며,
> 전체 적재 완료 시 **약 7~9GB**를 씁니다(`raw/` 5~6GB + `db/dart.sqlite` ~2GB + `parquet/` 수백MB).
> 따라서 **디스크 여유가 넉넉한 위치에 클론**하세요. 클론 직후 `df -h .`로 **최소 10GB 이상** 여유를 확인하고 시작합니다.

1. **클론 + 설치 + 디스크 확인** — `git clone`, `python3 -m venv venv`, `./venv/bin/pip install -r requirements.txt`, 그리고 `df -h .`로 **10GB+ 여유 확인**(부족하면 여유 있는 위치로 클론 이동 후 사용자에게 알림) → [상세](#2-설치)
2. **🔑 키 주입 (유일한 사람 개입 지점)** — `.env`에 `DART_API_KEY` 작성. **키 값은 사람만 발급 가능**(OpenDART 이메일 인증).
   - 키가 **주어졌으면**: `printf 'DART_API_KEY=%s\n' "받은키" > .env` 후 진행.
   - 키가 **없으면**: 여기서 멈추고 사용자에게 "OpenDART 40자리 키를 달라"고 요청 → 받으면 재개. → [상세](#2-1-env-생성--키-삽입-필수)
3. **동작 확인** — `./venv/bin/python -m pytest tests/ -q` (키 불필요, 전부 목킹) → 전체 GREEN 확인 → [상세](#3-동작-확인-키-불필요--전부-목킹)
4. **스케줄러 등록** — macOS면 **launchd**, Linux면 **cron**. placeholder를 직접 고치지 말고 `$(pwd)` 자동화 절차를 그대로 따르세요 → [상세](#5-자동화-매일-1턴--이-도구의-정상-동작-경로)
5. **즉시 1회 실행 + 검증** — `launchctl start`(또는 수동 1회) 후 **`logs/launchd.log`(cron은 `logs/cron.log`)에 KST 타임스탬프 로그가 쌓이는지 반드시 확인**. 로그가 비면 등록만 된 것이고 실행은 실패 — ②키·PATH·디스크접근 순으로 점검.
6. **완주 보고** — 사용자에게: 키 주입 여부 / pytest 결과 / 스케줄러 등록 OK / 첫 실행 로그 마지막 줄(진행률)을 요약.

> ⛔ **코드는 수정하지 마세요.** 이 도구의 불변식(멱등·write-ahead·row_idx PK 등)은 의도된 설계입니다.
> 코드를 고쳐야 할 상황이면 먼저 [LLM·기여자 가이드](#-llm기여자를-위한-가이드-코드-수정-전-필독)를 읽고 사용자 승인을 받으세요.

---

## 무엇을 받나

| 종류 | 엔드포인트 | 저장 |
|---|---|---|
| 고유번호 마스터 | corpCode | SQLite `corp` |
| 기업개황 | company | SQLite `company` |
| 공시목록 | list | SQLite `disclosure_meta` → Parquet |
| 재무제표(전체명세) | fnlttSinglAcntAll (CFS·OFS) | SQLite `financials_stage` → Parquet |
| 지분(대량보유·임원주주) | majorstock / elestock | SQLite `*_stage` |

규모: 전체 약 **108,000 API 콜** ≈ 하루 1턴(19,500콜)씩 **약 6일**.

---

## 빠른 시작 (5분)

### 1. 인증키 발급 (무료)
[opendart.fss.or.kr](https://opendart.fss.or.kr/) → **인증키 신청/관리** → 이메일 인증 → 40자리 키 발급.

### 2. 설치
```bash
git clone <this-repo> dart-mirror
cd dart-mirror

python3 -m venv venv
./venv/bin/pip install -r requirements.txt   # requests, pandas, pyarrow, pytest
```

### 2-1. `.env` 생성 + 키 삽입 (필수)

이 도구는 키를 **`.env` 파일에서 직접 읽습니다** (환경변수 `export`나 셸 변수로는 주입되지 않음 —
`os.environ`을 보지 않고 프로젝트 루트의 `.env` 파일 한 줄을 파싱합니다).
따라서 **루트에 `.env` 파일이 반드시 존재**해야 하고, 그 안에 키가 채워져 있어야 합니다.

```bash
cp .env.example .env          # 템플릿을 복사
```

복사한 `.env`를 열어 `DART_API_KEY=` 뒤의 placeholder를 **발급받은 40자리 키로 교체**하세요:

```diff
- DART_API_KEY=여기에_발급받은_40자리_인증키를_입력
+ DART_API_KEY=발급받은40자리16진수키를여기에붙여넣기
```

> ⚠️ **placeholder를 안 바꾸면** 코드가 그 안내 문구를 "키"로 알고 API에 보내 인증 실패합니다.
> 에러가 모호하게 나면 가장 먼저 `.env`의 키가 실제 발급키로 교체됐는지 확인하세요.

한 줄로 채우는 방법 (셸):
```bash
# 본인 키로 .env를 한 번에 작성 (YOUR_40_HEX_KEY 자리에 실제 키)
printf 'DART_API_KEY=%s\n' "YOUR_40_HEX_KEY" > .env

# 채워졌는지 확인 (placeholder가 안 보이고 40자리가 보이면 OK)
grep DART_API_KEY .env
```

`.env`는 `.gitignore`에 포함되어 **절대 커밋되지 않습니다**(키 유출 방지). 배포에는 `.env.example`만 올라갑니다.

### 3. 동작 확인 (키 불필요 — 전부 목킹)
```bash
./venv/bin/python -m pytest tests/ -q      # 전체 테스트 통과 확인 (모두 목킹 — 실제 API 호출 안 함)
```

### 4. 실행
```bash
# 하루 1턴 실행 (한도 19,500콜 소진 후 자동 정지 → 다음 실행이 이어받음)
DART_PYTHON="$(pwd)/venv/bin/python" ./run-dart-mirror.sh full

# 매일 한 번씩 위 명령을 ~6일 반복하면 전체 완료.
```

### 5. 자동화 (매일 1턴 — 이 도구의 정상 동작 경로)

전체 적재는 **하루 1턴(19,500콜)씩 약 6일**에 걸쳐 이뤄집니다.
매일 손으로 실행해도 되지만(4번 명령 반복), **스케줄러에 등록해 무인으로 돌리는 것을 권장**합니다.
한 턴은 한도 소진 시 자동 정지(exit 0)하고, 다음 날 턴이 이어받으므로 — 매일 같은 명령을 반복해도 안전합니다.

> 📅 **언제 돌릴까**: OpenDART 일일 한도는 **KST 자정에 리셋**됩니다. 리셋 직후(예: 00:10 KST)에 돌리면
> 그날 한도를 가장 일찍 확보합니다. 한 턴은 분당 500콜 × 19,500콜 ≈ **40분**이면 끝납니다.

아래 둘 중 본인 OS에 맞는 것을 쓰세요. **이 PC(macOS)는 launchd를 권장합니다.**

<details>
<summary><b>▶ macOS — launchd (권장)</b></summary>

cron보다 launchd가 macOS 정석입니다. **PC가 슬립이었어도 깨어나는 즉시 놓친 1회를 보정 실행**하므로
(cron은 슬립 중 놓친 잡을 버림) 노트북처럼 자주 잠드는 PC의 6일 배치에 안전합니다.

> 🤖 **코딩 에이전트(Claude Code 등)가 이 절차를 실행할 때 — 이대로 따르세요.**
> 아래 블록은 **placeholder를 직접 손으로 바꾸지 말고**, 리포 루트에서 `pwd`로 절대경로를 잡아
> heredoc으로 plist를 *생성*하도록 만들어졌습니다. 경로를 추측하거나 `~`/상대경로를 쓰지 마세요.
> **반드시 리포 루트(`run-dart-mirror.sh`가 있는 폴더)에서 실행**하고, 각 단계의 성공 기준을 확인한 뒤 다음으로 넘어가세요.

**1단계 — 리포 루트 확인 (여기가 기준점):**
```bash
# run-dart-mirror.sh 가 보여야 함. 안 보이면 cd 로 리포 루트로 이동한 뒤 다시.
ls run-dart-mirror.sh && REPO="$(pwd)" && echo "REPO=$REPO"
mkdir -p logs                      # 로그 폴더 선생성 (gitignore라 클론 직후 없음)
```

> ✅ 성공 기준: `REPO=/Users/.../dart-mirror` 처럼 **절대경로**가 출력된다.

**2단계 — plist 생성 (placeholder 없음 — `$REPO`가 자동 치환됨):**
```bash
PLIST="$HOME/Library/LaunchAgents/com.dartmirror.daily.plist"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>             <string>com.dartmirror.daily</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>-lc</string>
    <string>cd "$REPO" && DART_PYTHON="$REPO/venv/bin/python" PATH="/usr/bin:/bin:/usr/sbin:/sbin:\$PATH" ./run-dart-mirror.sh full</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>    <integer>0</integer>
    <key>Minute</key> <integer>10</integer>
  </dict>
  <key>StandardOutPath</key>   <string>$REPO/logs/launchd.log</string>
  <key>StandardErrorPath</key> <string>$REPO/logs/launchd.log</string>
  <key>RunAtLoad</key>         <false/>
</dict>
</plist>
PLISTEOF
echo "wrote $PLIST"
```

> ⚠️ **PATH를 plist에 명시한 이유**: launchd는 로그인 셸의 PATH를 물려받지 않습니다. 명시 안 하면
> `run-dart-mirror.sh` 안에서 호출하는 `python3`(패키지 체크)·`git`·`pkill` 등을 못 찾아 **조용히 실패**합니다.
> heredoc 안의 `\$PATH`는 plist 생성 시점이 아니라 실행 시점에 평가되도록 일부러 escape한 것입니다 — 그대로 두세요.

**3단계 — 등록 + 즉시 1회 테스트:**
```bash
launchctl unload "$PLIST" 2>/dev/null   # 이미 있으면 먼저 내림(재등록 안전)
launchctl load   "$PLIST"               # 등록
launchctl start  com.dartmirror.daily   # 스케줄을 기다리지 말고 지금 1회 실행
```

**4단계 — 성공 검증 (★ 여기까지 확인해야 "됐다"입니다):**
```bash
launchctl list | grep dartmirror        # (1) 등록 확인: 한 줄 나오면 OK
sleep 8 && tail -n 20 logs/launchd.log   # (2) 실제 실행 확인
```

> ✅ **진짜 성공 기준** — `logs/launchd.log`에 `[YYYY-MM-DD HH:MM:SS KST]` 타임스탬프 로그가 쌓이고
> "본 배치 실행: mode=full" 또는 콜 진행 라인이 보여야 합니다.
> ❌ 로그가 비어 있거나 "command not found"/"DART_API_KEY 없음"이 보이면 — 등록만 됐고 **실행은 실패**입니다.
> 이때: `.env` 키 확인(2-1) → PATH(2단계 ⚠️) → 아래 전체 디스크 접근 순으로 점검하세요.

**해제(자동화 끄기):**
```bash
launchctl unload "$HOME/Library/LaunchAgents/com.dartmirror.daily.plist"
```

> 💡 첫 실행이 로그도 안 남기고 조용히 실패하면 macOS 권한 문제일 수 있습니다.
> **시스템 설정 → 개인정보 보호 및 보안 → 전체 디스크 접근**에서 `/bin/bash`(또는 터미널)를 허용하세요.

</details>

<details>
<summary><b>▶ Linux — cron</b></summary>

> 🤖 **코딩 에이전트가 실행할 때**: cron 라인 안의 `$(pwd)`는 cron 환경에서 신뢰할 수 없습니다
> (cron의 작업 디렉토리는 보통 `$HOME`). 따라서 **리포 루트에서 `pwd`로 절대경로를 먼저 구한 뒤,
> 그 값을 cron 라인의 `cd` 대상에 *박아넣으세요***. placeholder를 그대로 두지 마세요.

**1단계 — 절대경로 확보 (리포 루트에서):**

```bash
ls run-dart-mirror.sh && REPO="$(pwd)" && mkdir -p logs && echo "REPO=$REPO"
```

**2단계 — crontab에 한 줄 추가** (`crontab -e` 후, 아래의 `$REPO` 두 곳을 1단계 출력값으로 치환):

```bash
# 매일 00:10 KST 실행. 예: REPO=/home/me/dart-mirror 이면 그 절대경로를 박아넣는다.
10 0 * * * cd $REPO && DART_PYTHON="$REPO/venv/bin/python" ./run-dart-mirror.sh full >> $REPO/logs/cron.log 2>&1
```

> ✅ 검증: cron엔 launchd 같은 즉시 테스트가 없으니, **수동으로 한 번** `cd $REPO && ./run-dart-mirror.sh full`을
> 돌려 `logs/`에 로그가 쌓이는지 먼저 확인한 뒤 cron에 맡기세요.
> ⚠️ cron은 슬립/전원 꺼짐 중 놓친 실행을 보정하지 않습니다. 서버처럼 항상 켜진 환경에 적합합니다.
> 데스크톱/노트북이면 `anacron`이나 systemd timer의 `Persistent=true`를 고려하세요.
> cron은 PATH가 최소(`/usr/bin:/bin`)라, `python3` 등을 못 찾으면 라인 맨 앞에 `PATH=/usr/local/bin:/usr/bin:/bin` 를 더하세요.

</details>

> 🔁 **중복 실행 걱정 없음**: `run-dart-mirror.sh`는 PID 락으로 단일 인스턴스를 보장하고(이전 턴이
> 안 끝났으면 skip), 적재는 멱등(checkpoint resume)이라 — 손 실행과 스케줄 실행이 겹쳐도 데이터는 안전합니다.

---

## 실행 옵션

```bash
./run-dart-mirror.sh full              # 전체 적재(기본)
./run-dart-mirror.sh incremental       # 증분(최신 공시·신규 보고서만) — 전체 완료 후 사용
./run-dart-mirror.sh smoke 00126380,00369657   # 특정 기업만(쉼표 구분 corp_code)

# 직접 호출도 가능
./venv/bin/python scripts/02_run_batch.py --mode full --daily-cap 19500
./venv/bin/python scripts/03_smoke_sample.py --pct 1     # 상장사 1% 실호출 검증
```

---

## 진행 상황 확인

```bash
# 오늘 콜 수 / 완료 단위
./venv/bin/python -c "import sys; sys.path.insert(0,'scripts'); import storage; from pathlib import Path; \
p=storage.progress(storage.connect(Path('db/dart.sqlite'))); \
print(f'오늘콜 {p[\"today_calls\"]:,} / done {p[\"done\"]:,} / total {p[\"total\"]:,}')"

# 실행 로그
tail -f logs/run-$(date +%Y%m%d).log
```

---

## 적재 후 데이터 조회

```bash
# SQLite 직접 조회
sqlite3 db/dart.sqlite "SELECT corp_name, ceo_nm FROM company LIMIT 5;"

# Parquet (재무·공시 — 배치 완료/정지 시 빌드됨)
./venv/bin/python -c "import pandas as pd; \
print(pd.read_parquet('parquet/financials').head())"
```

저장 위치 — **전부 클론한 리포 폴더(`<리포>/`) 안**에 쌓입니다 (코드가 스크립트 위치 기준 `ROOT`로 경로를 잡음 → 외부로 새지 않음):

- `<리포>/raw/` — API 원본 JSON (ELT 보존, 재처리용). **가장 큼 ~5~6GB**
- `<리포>/db/dart.sqlite` — 정제 데이터 + 진행상태(`job_checkpoint`) + 호출로그(`api_call_log`). ~2GB±
- `<리포>/parquet/` — 대용량 시계열(재무·공시), `year=` 파티션. **SQLite에서 재생성되는 산출물**. 수백MB

> 📦 **전체 완료 시 총 약 7~9GB.** 리포를 통째로 옮기면 데이터도 함께 따라갑니다(경로가 상대 기준).
> 데이터를 다른 디스크에 두려면 리포 자체를 그 디스크에 클론하세요 (현재 데이터 경로는 코드 고정 — 환경변수 미지원).

---

## 동작 원리

### 호출 한도 준수
- **분당 셀프캡 500** (OpenDART 분당 한도 대비 50% 마진 → 차단 위험 0)
- **일일 캡 19,500** 도달 시 정상 종료(exit 0). 다음 실행이 이어받음.
- 모든 호출은 단일 게이트웨이(`dart_client.py`)를 경유 — 한도 초과 응답(020/021)을 자동 처리.

### Resume (이어받기) — 같은 작업 반복 안 함
- 모든 적재 단위의 상태를 `job_checkpoint`(7축 자연키)에 기록.
- 매 실행 시 `done`/`skipped` 단위를 큐에서 제외 → **안 받은 것만** 처리.
- 받다 중단된 단위는 raw 파일이 있으면 **API 재호출 없이** 디스크에서 재처리.
- 멱등 UPSERT(PK 기반)로 중복 행 0. → 매일 돌려도, 실수로 두 번 돌려도 안전.

### 데이터 무결성
- write-ahead 4단계(checkpoint→raw 원자쓰기→staging UPSERT→done)로 crash 복구 보장.
- 재무는 응답 행순번(`row_idx`)을 PK로 사용 — DART 재무 행은 계정코드가 중복되어 자연 유일키가 없음.

---

## 프로젝트 구조

```
scripts/
  dart_client.py     API 게이트웨이 (분당캡·status 분기·backoff)
  storage.py         SQLite DDL·staging·원자쓰기·KST 한도·Parquet 빌드·큐
  loaders.py         엔드포인트별 적재(company/list/financials/stock)
  batch.py           오케스트레이터 run_batch (status 분기·graceful stop)
  00_fetch_corpcode.py  corpCode 분모 다운로드
  02_run_batch.py    본 배치 CLI 진입점
  03_smoke_sample.py 1% 실호출 검증
run-dart-mirror.sh   실행 쉘(단일인스턴스 락·캐시정리·버전체크)
tests/               전체 테스트 (전부 목킹, 키 불필요)
docs/                PRD·use case·QA·구현 계획
```

---

## 요구사항

- Python 3.10+ (개발·검증: 3.13)
- `requests`, `pandas`, `pyarrow` (requirements.txt)
- OS: macOS / Linux (실행 쉘은 둘 다 호환)

## 🤖 LLM·기여자를 위한 가이드 (코드 수정 전 필독)

이 리포는 AI 코딩 에이전트(Claude Code 등)가 이어서 수정하는 것을 전제로 작성됐습니다.
**아래 불변식(invariant)은 "왜 이렇게 짰는가"의 답이자, 무심코 단순화하면 데이터가 깨지는 지점입니다.**
코드만 보면 과해 보이지만, 전부 실측 결함(probe/TDD/1% 라이브)에서 역으로 도출된 안전장치입니다.

### ⛔ 부수면 안 되는 불변식 5가지

| # | 불변식 | 어기면 | 어디 |
| --- | --- | --- | --- |
| 1 | **Parquet은 append 금지 — SQLite staging이 SSOT, Parquet은 재생성물** | 재실행마다 재무 행 중복 (Parquet append는 비멱등) | `storage.build_parquet()`는 항상 SQLite에서 다시 만듦 |
| 2 | **재무 PK는 응답 행순번 `row_idx`** (계정코드는 유일하지 않음) | "이상한 PK"라고 자연키로 바꾸면 행 손실 (예: 삼성 자본변동표가 같은 계정 8회 반복) | `loaders.parse_financials` → `storage.upsert_financials` |
| 3 | **write-ahead 4단계 순서**: checkpoint in_progress → raw 원자쓰기(`os.replace`) → staging UPSERT → done | 순서를 바꾸거나 단계를 빼면 crash 시 중복/유실 | `storage.write_raw_atomic` + `checkpoint_*` |
| 4 | **skip은 status=013(데이터없음)만** — 그 외 비정상은 예외→failed→재시도 | "에러 나면 skip"으로 단순화하면 데이터 영구 누락 (skip=큐 영구제외) | `loaders._check_status` / `TransientLoadError` |
| 5 | **모든 호출은 `DartClient` 게이트웨이 경유** (분당 셀프캡·status 분기) | 직접 `requests`로 우회하면 한도 초과로 그날 차단 | `dart_client.DartClient` |

> 위 5가지는 옵시디언 작업로그 기준 "아키텍트가 코드 전에 막은 구조 결함 3건 + TDD가 잡은 실데이터 결함 2건"과 1:1로 대응합니다.

### 🗺️ 코드 지도 (호출 흐름)

작업 진입점을 빠르게 찾기 위한 call flow:

```
02_run_batch.py (CLI)
  └─ batch.run_batch(con, client, ...)        # 오케스트레이터: 큐 순회 + graceful stop
       ├─ storage.build_queue(con, mode)      # 큐 생성 (done/skipped 제외 = resume의 핵심)
       └─ batch._dispatch(con, client, unit)  # unit.endpoint 별로 loader 호출
            ├─ loaders.load_company_unit       → storage.upsert_company
            ├─ loaders.load_list_window        → storage.upsert_disclosure   (날짜창 8분할)
            ├─ loaders.load_financials_unit    → storage.upsert_financials    (CFS·OFS 둘 다, row_idx PK)
            └─ loaders.load_stock_unit         → storage.upsert_major_stock / upsert_elestock
```

자주 찾는 지점:
- **키 읽는 곳**: `dart_client.load_api_key(root)` — `.env` 파일을 직접 파싱 (os.environ 안 봄)
- **한도 카운트**: `storage.today_call_count_kst(con, now)` — KST 당일 [0시,24시) 호출 수
- **재진입(resume) 판정**: `loaders._already_settled` / `_should_reprocess`
- **crash 복구**: `storage.recover_unit` (in_progress로 남은 unit을 raw에서 재처리)

### ✅ 변경 후 반드시

```bash
./venv/bin/python -m pytest tests/ -q     # 전부 목킹 — 키 없이 전체 GREEN 확인
```

테스트는 전부 목 기반이라 **실제 API·키 없이** 돌아갑니다. loader/storage를 고쳤다면 해당 `test_*.py`가
실데이터에서 검증된 가정(특히 위 불변식)을 지키는지 확인하세요. 새 동작은 테스트부터 추가(TDD)합니다.

### ⚠️ 운영 중 주의

- **이 리포 코드를 수정할 때 배치가 백그라운드로 돌고 있을 수 있습니다** — `loaders.py`/`storage.py`는
  실행 중 import되므로, 진행 중이면 멈춘 뒤 수정하세요 (`pgrep -fl 02_run_batch`로 확인).
- `db/`·`raw/`·`parquet/`·`logs/`·`.env`는 모두 `.gitignore` 대상 — 데이터·키는 절대 커밋되지 않습니다.

---

## 라이선스 / 데이터 이용

- 코드: 자유 사용.
- **데이터**: OpenDART [이용약관](https://opendart.fss.or.kr/intro/terms.do)을 따르세요. 인증키는 개인별 발급이며
  과도한 호출 시 금융감독원이 이용을 제한할 수 있습니다. 이 도구의 셀프캡은 그 위험을 줄이기 위한 것입니다.
