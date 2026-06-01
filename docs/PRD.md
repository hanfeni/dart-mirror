# DART Mirror — Product Requirements Document

> OpenDART 상장사 전체 데이터를 로컬에 적재하는 resumable 배치 시스템.
> 셀프 호스팅 로컬 배치 도구.

## 프로젝트 개요

OpenDART API에서 한국 상장사 전체(약 3,967곳)의 공시·재무·지분 데이터를
일일 호출 한도(20,000콜) 안에서 며칠에 걸쳐 안전하게 로컬로 미러링한다.
저장: 마스터·메타·진행상태는 SQLite, 대용량 시계열(재무·공시목록)은 Parquet(Long).
원칙: ELT(raw 원본 보존 후 변환), checkpoint/resume, 중앙 rate-limit 게이트웨이.

---

<!-- 이하 PM(prd-writer)이 기능별 섹션을 추가 -->

## 1. 본 배치 적재기 (Full Batch Loader)

### 1.1 기능 설명

OpenDART 상장사 약 **3,967곳**(corpCode 실측 분모, [PROBE_RESULT 모집단](#) 참조)의
공시·재무·지분 데이터를 **일일 호출 한도 20,000콜** 안에서 **5~6일**에 걸쳐 로컬에
적재하는 **resumable 배치**다. (분모 근거: `_probe/PROBE_RESULT.md` 모집단)

총 호출량은 probe 실측 기준 **약 8만 콜**(건당 ≈ 20콜 = company 1 + list 1~2 +
재무 16(CFS 8 + OFS 8) + 지분 2)이며, 일일 한도에 묶여 단일 실행으로는 끝낼 수 없다.
따라서 배치는 매 실행마다 미완료분만 이어받아 처리하고, 일일 임계 도달 시 진행 상태를
저장한 뒤 정상 종료하여 다음 날(또는 다음 실행)이 중단 지점부터 재개하는 구조를 갖는다.

원칙은 프로젝트 전역 원칙과 동일하다: **ELT**(raw 원본 보존 후 변환), **checkpoint/resume**,
**중앙 rate-limit 게이트웨이**(`dart_client.py` 경유).

### 1.2 사용자 스토리

- 데이터 분석가로서, 나는 상장사 전체의 공시·재무·지분 데이터를 로컬에서 직접
  쿼리/pivot 하고 싶다. 그래야 OpenDART API 한도에 매번 묶이지 않고 분석에 집중할 수 있다.
- 운영자로서, 나는 배치를 며칠에 걸쳐 안전하게 돌리고 중간에 끊겨도 손실 없이 이어받고 싶다.
  그래야 일일 한도·네트워크 장애·재부팅에도 데이터 완전성이 유지된다.

### 1.3 적재 대상 엔드포인트 (순서 = 의존성)

호출 순서는 의존성 순서다. corpCode가 마스터(분모)를 정의하고, 나머지는 그 분모를 순회한다.

| 단계 | 엔드포인트 | 형태 | 단위 | 콜 수 | 상태 |
|------|-----------|------|------|-------|------|
| 1 | `corpCode` | ZIP→XML | 전체 | 1콜 | **구현됨** (`00_fetch_corpcode.py`) |
| 2 | `company` (기업개황) | flat 17필드 | 기업당 | 1콜 | 본 배치 |
| 3 | `list` (공시목록) | list 9필드 | 날짜창 분할 | 1~2콜 | 본 배치 |
| 4 | `fnlttSinglAcntAll` (재무 전체명세) | list, Long 포맷 | 연도 × 보고서4종 × fs_div 2종 | ~16콜 | 본 배치 |
| 5 | `majorstock` / `elestock` (지분) | list 13/12필드 | 기업당 각 1콜 | 2콜 | 본 배치 |

- **2 company**: flat 형 응답(`list` 키 없음, 최상위 17필드 직접). 게이트웨이 파서가 flat/list 양형 처리 (PROBE_RESULT 함정 1 교정 완료).
- **3 list**: 날짜 범위가 넓으면 페이지/날짜창으로 분할. 기업별 또는 전체 날짜범위 모드 중 택1 (1.4 FR-7과 연계).
- **4 fnlttSinglAcntAll**: 연도(예 2개) × 보고서 4종(11011 사업/11012 반기/11013 1분기/11014 3분기) × `fs_div` 2종(CFS·OFS). Long 포맷으로 저장(1.4 FR-5). `013`(데이터없음)도 1콜 소모 — skipped로 기록.
- **5 majorstock/elestock**: 기업당 각 1콜. elestock은 대형사(삼성 2,620행)에서 행 수가 크다.

### 1.4 기능 요구사항 (FR)

- **FR-1 checkpoint / resume (아키텍처 리뷰 반영)**
  어떤 단위까지 받았는지 SQLite `job_checkpoint`에 기록한다. 단위 식별자는 **복합 자연키 7축**:
  `(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de)`.
  재무 외 엔드포인트는 해당 없는 축을 `''`(빈 문자열) 기본값으로 채운다.
  재실행 시 이미 완료(`done`)된 단위는 건너뛰고 미완료분만 처리한다.
  상태는 `done` / `failed` / `skipped`(013 데이터없음) / `in_progress`로 구분한다.
  - **`params_hash`는 PK에서 제거**한다. 관측용으로 `api_call_log`에만 남긴다(NFR-2).
    (해시는 충돌·정규화 불일치 리스크가 있어 resume 단위의 식별자로는 부적합 — 자연키로 대체.)
  - `list` 페이지네이션은 **한 날짜창 = 한 단위**다(`page_no`를 PK에 넣지 않는다).
    한 날짜창 내 다중 페이지는 단위 내부에서 모두 순회한 뒤 `done` 처리한다.
  - `skipped`(013)는 재호출하지 않는다(콜 낭비 방지).
  - `failed`는 다음 실행에서 재시도 대상에 포함한다.
  - `in_progress`(crash 윈도우)는 FR-4 복구 규칙에 따라 raw reprocess 또는 재호출한다.

- **FR-2 일일 한도 graceful stop (아키텍처 리뷰 반영)**
  `api_call_log` 기준 **오늘(KST 기준) 콜 수**가 임계값(daily_cap 19,500, 한도 20,000 대비 마진 500)에 도달하면,
  현재까지의 checkpoint를 저장한 뒤 **정상 종료(exit 0)** 한다.
  게이트웨이가 `DailyLimitReached`(status `020`)를 던지면 동일하게 checkpoint 저장 후 exit 0.
  - `called_at`은 `+09:00` offset을 포함한 **ISO8601**로 저장한다(예 `2026-05-31T14:30:00+09:00`).
  - "오늘"의 정의는 **오늘 KST 00:00:00+09:00 이후**의 콜 집계다.
    이 경계 계산은 `storage.today_call_count_kst()` **단일 함수로 격리**해 중복·불일치를 막는다.
  - 임계값은 하드캡(20,000)보다 보수적으로 잡아 진행 중 콜이 한도를 넘지 않게 한다.
  - exit 0이어야 cron/쉘 재실행 루프가 실패로 오인하지 않는다.

- **FR-3 CFS·OFS 둘 다 저장**
  재무(`fnlttSinglAcntAll`)는 `fs_div=CFS`, `fs_div=OFS`를 **각각 호출**한다.
  `013`(데이터없음)도 정상 처리하고 checkpoint에 `skipped`로 기록한다(재호출 방지).
  - 근거: 리노공업처럼 연결재무(CFS)를 만들지 않고 별도재무(OFS)만 있는 기업이 존재(PROBE_RESULT 함정 2).
    데이터 완전성을 위해 둘 다 시도하고, 없는 쪽은 skipped로 종결한다.

- **FR-4 ELT raw 보존 + 원자적 쓰기 / crash 윈도우 복구 (아키텍처 리뷰 반영)**
  모든 응답 JSON을 `raw/<endpoint>/...` 에 **먼저 저장**한 뒤 staging(SQLite)으로 변환한다.
  파싱 실패 시 API 재호출 없이 raw에서 재처리(reprocess)할 수 있어야 한다.
  - raw 파일명에 식별 파라미터(corp_code, year, reprt, fs_div 등)를 포함해 멱등 덮어쓰기 가능하게 한다.
  - **단위 처리 순서를 고정한다** (write-ahead intent → 원자적 raw → 멱등 변환 → 완료 마킹):
    1. `job_checkpoint`에 `status='in_progress'` + `raw_path`를 UPSERT하고 **commit** (write-ahead intent).
    2. raw를 `tmp` 파일에 쓴 뒤 `os.replace()`로 최종 경로에 **원자적으로 이동**한다(부분 쓰기 방지).
    3. raw를 파싱해 SQLite staging 테이블(`financials_stage` / `disclosure_meta` 등)에 **멱등 UPSERT**한다(멱등 변환).
    4. `job_checkpoint`를 `status='done'`으로 UPDATE하고 **commit**한다.
  - **crash 윈도우 복구 규칙**: 재실행 시 `status='in_progress'`로 남은 단위는,
    `raw_path`가 존재하면 **API 재호출 없이 raw에서 reprocess**하고, 없으면 API를 재호출한다.
    변환이 멱등이므로 어느 쪽이든 안전하다.
  - **목표는 exactly-once가 아니라 at-least-once + 멱등 변환**이다.
    단일 PC 배치에 분산 트랜잭션·2PC는 over-engineering이므로 도입하지 않는다.
    (한도 카운팅 비대칭: `in_progress` 중 죽으면 `api_call_log`에는 콜이 기록되나 checkpoint는 미완 →
    재처리되어 콜 1회가 낭비될 수 있다. at-least-once 보장을 위해 이 낭비를 허용한다.)

- **FR-5 SQLite staging SSOT + Parquet 빌드 (아키텍처 리뷰 반영)**
  멱등성의 단일 SSOT는 **SQLite staging 테이블**이고, Parquet은 거기서 전량 재생성하는
  **재생성 가능한 빌드 산출물**이다. (Parquet은 멱등 책임에서 제외)
  - **재무**: raw 파싱 → SQLite `financials_stage` 테이블에 **UPSERT**.
    PK = `(corp_code, bsns_year, reprt_code, fs_div, sj_div, account_id)`. 이 UPSERT가 멱등성의 SSOT다.
  - **공시목록**: raw 파싱 → SQLite `disclosure_meta`(PK=`rcept_no`)에 UPSERT. 이게 staging이다.
  - **Parquet 빌드**: `financials_stage` / `disclosure_meta`에서 `year=` 파티션으로 **전량 재생성(overwrite)**한다.
    Parquet에 직접 행을 누적(append)하지 않는다. 언제든 staging에서 다시 빌드할 수 있다.
  - 재무 Long 스키마(staging·Parquet 공통):
    `(corp_code, bsns_year, reprt_code, fs_div, sj_div, account_id, account_nm, thstrm_amount, frmtrm_amount, bfefrmtrm_amount, ord, currency, ...)`.
  - Long 포맷 채택 근거: 기업마다 계정과목 집합이 달라도 스키마가 안 깨진다. 분석 시 pivot.

- **FR-6 게이트웨이 경유**
  모든 API 호출은 `dart_client.py`의 `DartClient.get()`을 통과한다.
  분당 셀프캡(500/분 — 1,000 한도 대비 50% 마진, 차단 위험 0), status 분기(000/013/020/021), backoff 재시도를 재사용한다.
  - 배치는 게이트웨이를 직접 우회해 `requests`를 호출하지 않는다.

- **FR-7 증분 모드**
  전체 적재 완료 후, 최신 공시(`list`의 최근 날짜창)·신규 정기보고서(신규 연도/보고서)만
  받는 **증분 실행 모드**를 제공한다.
  - 전체 모드(`--mode full`) / 증분 모드(`--mode incremental`)를 인자로 구분.
  - 증분은 checkpoint의 마지막 완료 시점/날짜를 기준선으로 신규분만 큐잉한다.

### 1.5 비기능 요구사항 (NFR)

- **NFR-1 멱등성 (아키텍처 리뷰 반영)**
  같은 배치를 N번 실행해도 데이터 중복/손상이 없어야 한다. 목표는 exactly-once가 아니라
  **at-least-once + 멱등 변환**이다(FR-4). 보장 수단:
  checkpoint(완료분 스킵, 복합 자연키) + raw 원자적 덮어쓰기(`os.replace`) +
  **SQLite staging UPSERT(PK 기준, SSOT)** + staging→Parquet 전량 재생성(overwrite).
  Parquet에는 append하지 않으므로 중복 누적이 원천 차단된다.

- **NFR-2 관측성 (아키텍처 리뷰 반영)**
  `api_call_log`에 모든 콜의 `(endpoint, params_hash, status, http_status, elapsed_ms, bytes, called_at)`을
  기록한다. `params_hash`는 여기서만 **관측용 컬럼**으로 유지한다(resume 단위 식별에는 미사용).
  진행률(완료/전체 단위 수, 오늘 KST 콜 수)을 SQLite 쿼리로 조회할 수 있어야 한다.

- **NFR-3 한도 변경 내성**
  일일 20,000 / 분당 1,000은 코드에 하드코딩하되, **status 코드(020/021)로 방어**하여
  한도 정책이 바뀌어도 배치가 깨지지 않는다(게이트웨이가 backoff/중단을 흡수).

- **NFR-4 단일 PC · 의존성 최소**
  단일 PC에서 동작하며 외부 의존성은 `requests` / `pandas` / `pyarrow`로 제한한다.
  별도 DB 서버·메시지 큐·스케줄러 데몬을 요구하지 않는다(SQLite + 로컬 파일).

- **NFR-5 SQLite 내구성·성능 (아키텍처 리뷰 반영)**
  SQLite는 `journal_mode=WAL`, `synchronous=NORMAL`로 설정해 crash 내구성과 쓰기 처리량을 확보한다.
  resume·한도 판정 쿼리 가속을 위해 다음 인덱스를 둔다:
  `job_checkpoint(status)`, `api_call_log(called_at)`.

### 1.6 수용 기준 (Acceptance Criteria)

- **AC-1 (resume)** 배치를 중간에 `kill` 후 재실행하면 이미 `done`인 호출은 재호출하지 않는다.
  → 재실행 전후 `api_call_log` 증가분이 "남은 미완료 단위 수"와 일치함으로 검증.
- **AC-2 (graceful stop)** 일일 임계 도달 시 프로세스가 **exit 0**으로 종료하고,
  다음 실행이 중단 지점부터 이어받는다. → checkpoint의 마지막 `done` 단위 이후부터 재개됨을 확인.
- **AC-3 (CFS/OFS 분기)** **리노공업(00369657)** 은 OFS 재무가, **삼성전자(00126380)** 는 CFS 재무가
  Parquet/DB에 저장된다. → 각 corp_code의 `fs_div` 별 행 수로 검증(리노 CFS=0/OFS>0).
- **AC-4 (완전성)** 전체 완료 시 상장사 **3,967곳 각각 `company` 1건**이 SQLite `company` 테이블에 존재한다.
  → `SELECT COUNT(*) FROM company` == `SELECT COUNT(*) FROM corp WHERE is_listed=1`.
- **AC-5 (멱등)** 완료 상태에서 배치를 한 번 더 실행해도 신규 API 콜이 0(전체 모드)이고
  **`financials_stage` / `disclosure_meta` staging 행 수가 불변**이다. Parquet을 staging에서
  전량 재빌드해도 동일 행 수가 나온다(append 누적 없음).
- **AC-6 (crash 복구)** `in_progress` 단위에서 프로세스를 강제 종료한 뒤 재실행하면,
  `raw_path`가 있으면 API 재호출 없이 raw에서 reprocess되어 `done`이 되고,
  staging 행 수는 정상 완료 시와 동일하다(멱등 변환 검증). (아키텍처 리뷰 반영)

### 1.7 영향 받는 엔드포인트 (API)

신규 생성/수정하는 **HTTP 엔드포인트는 없다**(본 프로젝트는 OpenDART의 소비자).
소비하는 OpenDART 엔드포인트: `corpCode`, `company`, `list`, `fnlttSinglAcntAll`, `majorstock`, `elestock`.

### 1.8 스키마 변경

**SQLite (`db/dart.sqlite`)**

| 테이블 | 상태 | 주요 컬럼 | 비고 |
|--------|------|-----------|------|
| `corp` | 기존 | corp_code(PK), corp_name, stock_code, modify_date, is_listed | `00_fetch_corpcode.py` 생성 |
| `company` | 신규 | corp_code(PK), corp_name, ceo_nm, corp_cls, jurir_no, bizr_no, adres, induty_code, est_dt, acc_mt, stock_name, stock_code, ... (17필드) | flat 응답 적재 |
| `disclosure_meta` | 신규 | rcept_no(PK), corp_code, report_nm, flr_nm, rcept_dt, rm, ... | 공시목록 **staging SSOT**. Parquet은 여기서 빌드 (아키텍처 리뷰 반영) |
| `financials_stage` | 신규 (아키텍처 리뷰 반영) | corp_code, bsns_year, reprt_code, fs_div, sj_div, account_id (복합 PK 6축), account_nm, thstrm_amount, frmtrm_amount, bfefrmtrm_amount, ord, currency | 재무 **staging SSOT**(멱등 UPSERT). Parquet은 여기서 전량 재생성 |
| `job_checkpoint` | 신규 (아키텍처 리뷰 반영) | endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de (복합 자연키 7축 = PK), status(done/failed/skipped/in_progress), attempt, raw_path, updated_at | resume 단위 기록. `params_hash` PK 제거, 자연키로 대체. 재무 외 축은 `''` |
| `api_call_log` | 신규 | id(PK), endpoint, params_hash, status, http_status, elapsed_ms, bytes, called_at(ISO8601 +09:00) | 모든 콜 기록(관측성·한도 판정). `params_hash`는 관측용으로만 유지 |

**Parquet (`parquet/` 또는 `data/`) — staging에서 빌드되는 재생성 가능 산출물 (아키텍처 리뷰 반영)**

> Parquet은 멱등 SSOT가 아니다. `financials_stage` / `disclosure_meta`에서 `year=` 파티션으로
> **전량 재생성(overwrite)**하며, append하지 않는다. 언제든 staging에서 다시 빌드 가능.

- `financials/year=<bsns_year>/...` — `financials_stage`에서 빌드한 재무 Long
  `(corp_code, bsns_year, reprt_code, fs_div, sj_div, account_id, account_nm, thstrm_amount, frmtrm_amount, bfefrmtrm_amount, ord, currency)`
- `disclosures/year=<연도>/...` — `disclosure_meta`에서 빌드한 공시목록 Long
  `(corp_code, rcept_no, report_nm, flr_nm, rcept_dt, rm)`

**Raw (`raw/`, ELT L0)**

- `raw/company/<corp_code>.json`
- `raw/list/<corp_code>_<bgn>_<end>.json`
- `raw/fnlttSinglAcntAll/<corp_code>_<year>_<reprt>_<fs_div>.json`
- `raw/majorstock/<corp_code>.json`, `raw/elestock/<corp_code>.json`

### 1.9 UI / 운영 변경

UI 화면은 없다(CLI 배치). 운영 인터페이스는 다음과 같다.

- `run-dart-mirror.sh` — 루트 실행 쉘스크립트. 캐시 정리, 패키지 버전 체크,
  기존 배치 프로세스 kill, 모드 인자(`full` / `incremental`) 전달, exit 0 루프 친화.
- 진행률 조회: `api_call_log` / `job_checkpoint` SQLite 쿼리(완료율, 오늘 KST 콜 수는 `storage.today_call_count_kst()`).

### 1.10 영향 받는 파일

**신규**

| 파일 | 책임 |
|------|------|
| `scripts/02_run_batch.py` | 오케스트레이터 — 분모 순회, 단위 큐잉, FR-1/2/7 제어, exit 0 처리 |
| `scripts/storage.py` | SQLite/Parquet 라이터 — 테이블 DDL(WAL·인덱스 포함), staging UPSERT, raw 원자적 저장(`os.replace`), staging→Parquet 전량 빌드, `today_call_count_kst()` 한도 경계 함수 |
| `scripts/loaders.py` | 엔드포인트별 적재 함수 — company/list/fnlttSinglAcntAll/majorstock/elestock 파싱·정규화 (구 `endpoints.py` 개명, 아키텍처 리뷰 반영) |
| `run-dart-mirror.sh` | 루트 실행 쉘스크립트 |

> **`loaders.py` 분리 가능성 (아키텍처 리뷰 반영)**: 재무 정규화가 무거워지면
> `loaders/` 패키지(`company.py` / `list.py` / `financials.py` / `stock.py` + `__init__.py` re-export)로
> 분리할 수 있도록 **함수 단위로 설계**한다(파일 1000줄 초과 방지, 호출부 인터페이스 불변).

**기존 재사용 (수정 없음 원칙)**

- `scripts/dart_client.py` — 게이트웨이 (FR-6)
- `scripts/00_fetch_corpcode.py` — 마스터 적재 (단계 1)

### 1.11 관련 참조

- 모집단·콜수·함정 실측: `_probe/PROBE_RESULT.md`
- 호출 패턴 참고: `scripts/01_probe.py`
- 게이트웨이 계약(반환 dict, status 분기): `scripts/dart_client.py`
