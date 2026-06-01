# DART Mirror

한국 금융감독원 **OpenDART**(전자공시) 데이터를 본인의 로컬 PC로 안전하게 미러링하는 배치 도구.
상장사 전체(약 3,967곳)의 **기업개황·공시목록·재무제표·지분** 데이터를 일일 호출 한도 안에서
며칠에 걸쳐 적재합니다. 중간에 끊겨도 받은 곳부터 이어받고(resume), 같은 데이터를 두 번 받지 않습니다(멱등).

> ⚠️ **본인 키 필요**: 이 리포에는 데이터가 포함되어 있지 않습니다. OpenDART에서 **무료 인증키**를 직접 발급받아
> 본인 디스크에 적재합니다. 데이터를 공유하는 것이 아니라 "받는 방법(코드)"을 공유하는 셀프 호스팅 도구입니다.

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

cp .env.example .env
# .env 파일을 열어 DART_API_KEY= 뒤에 발급받은 키를 붙여넣기
```

### 3. 동작 확인 (키 불필요 — 전부 목킹)
```bash
./venv/bin/python -m pytest tests/ -q      # 109개 테스트 통과 확인
```

### 4. 실행
```bash
# 하루 1턴 실행 (한도 19,500콜 소진 후 자동 정지 → 다음 실행이 이어받음)
DART_PYTHON="$(pwd)/venv/bin/python" ./run-dart-mirror.sh full

# 매일 한 번씩 위 명령을 ~6일 반복하면 전체 완료.
```

### 5. 자동화 (선택 — cron, 매일 00:10 KST)
```bash
crontab -e
# 아래 한 줄 추가 (경로는 본인 환경에 맞게)
10 0 * * * cd /path/to/dart-mirror && DART_PYTHON="$(pwd)/venv/bin/python" ./run-dart-mirror.sh full >> logs/cron.log 2>&1
```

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

저장 위치:
- `raw/` — API 원본 JSON (ELT 보존, 재처리용)
- `db/dart.sqlite` — 정제 데이터 + 진행상태(`job_checkpoint`) + 호출로그(`api_call_log`)
- `parquet/` — 대용량 시계열(재무·공시), `year=` 파티션. **SQLite에서 재생성되는 산출물**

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
tests/               109개 테스트 (전부 목킹, 키 불필요)
docs/                PRD·use case·QA·구현 계획
```

---

## 요구사항

- Python 3.10+ (개발·검증: 3.13)
- `requests`, `pandas`, `pyarrow` (requirements.txt)
- OS: macOS / Linux (실행 쉘은 둘 다 호환)

## 라이선스 / 데이터 이용

- 코드: 자유 사용.
- **데이터**: OpenDART [이용약관](https://opendart.fss.or.kr/intro/terms.do)을 따르세요. 인증키는 개인별 발급이며
  과도한 호출 시 금융감독원이 이용을 제한할 수 있습니다. 이 도구의 셀프캡은 그 위험을 줄이기 위한 것입니다.
