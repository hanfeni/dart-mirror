# Use Cases: 본 배치 적재기 (Full Batch Loader)

> Based on [PRD](../PRD.md) — "## 1. 본 배치 적재기" 섹션 (FR-1~7, NFR-1~4, AC-1~5)
> 실측 근거: [PROBE_RESULT](../../_probe/PROBE_RESULT.md), 게이트웨이 계약: [dart_client.py](../../scripts/dart_client.py)
>
> Updated 2026-05-31: 아키텍처 리뷰(데이터 정합성 확정) 반영. checkpoint 단위 키를
> params_hash → 복합 자연키 7축으로 통일. staging(SQLite) SSOT + Parquet 재빌드 분리 모델 적용
> (UC-3·UC-4 수정). crash 윈도우 복구 4단계 write-ahead 규칙 명문화(UC-6-E4 강화) +
> in_progress 상태 추가(부록 A). UC-7(빌드) 신규 추가. 부록 B AC-5 갱신.

이 문서는 DART Mirror 본 배치 적재기의 E2E·통합 테스트 청사진이다.
배치 시스템이므로 actor는 주로 **cron / 운영자 / 배치 프로세스**다.

## 공통 정의 (모든 UC 전제)

- **분모(corpus)**: `corp` 테이블에서 `is_listed=1` 인 상장사 약 **3,967곳** (corpCode 실측).
- **단위(unit) = checkpoint 자연키 7축**: 하나의 API 호출 단위를 다음 **복합 자연키**로 식별한다 —
  `(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de)`.
  해당 endpoint에 쓰지 않는 축은 **빈 문자열 `''`** 로 채운다(예: company는 corp_code만, 나머지 ''；
  list는 bgn_de/end_de 사용, year/reprt/fs_div는 ''；재무는 year/reprt/fs_div 사용, bgn/end는 '').
  이 7축이 `job_checkpoint`의 PK이며 checkpoint·재시도·멱등의 최소 입자다.
  (이전 `params_hash` 단일키는 폐기 — 자연키로 사람이 읽고 디버깅·역추적 가능하게 함.)
- **checkpoint 상태**: `in_progress`(단위 처리 착수, raw write-ahead commit 직후) /
  `done`(성공·staging 반영 완료) / `failed`(오류, 재실행에서 재시도) /
  `skipped`(status 013 데이터없음, 재호출 금지).
- **게이트웨이 계약** (`DartClient.get()` 반환 dict):
  - `status` 필드로 분기 — `000`(정상) / `013`(데이터없음) / `021`(분당초과·내부 backoff 재시도) /
    `020`(일일초과·`DailyLimitReached` 예외) / `_retry_exhausted`(021 재시도 소진) / `_nonjson`(파싱불가).
  - `021`은 게이트웨이가 backoff(5/10/20/40초)로 흡수, 소진 시 `_retry_exhausted` 반환.
  - `020`은 게이트웨이가 `DailyLimitReached` 예외 raise → 호출자(배치)가 checkpoint 저장 후 exit 0.
- **임계값(threshold)**: 일일 콜 임계 예 **19,000** (하드캡 20,000보다 보수적). KST 기준 오늘 콜 수로 판정.
- **ELT 원칙 + staging SSOT**: 응답 JSON을 `raw/<endpoint>/...` 에 **먼저 저장**(write-ahead)한 뒤
  **SQLite staging 테이블에 멱등 UPSERT**(L1, single source of truth)한다.
  Parquet(`financials/`·`disclosures/`)은 staging에서 결정적으로 **재생성하는 빌드 산출물**이며
  배치 적재 스텝이 직접 append하지 않는다 → **UC-7(빌드)** 로 분리.
  즉 적재 파이프라인은 `raw → SQLite staging`까지만 책임지고, `staging → Parquet`은 별도 빌드 단계다.

---

## UC-1: corpCode 마스터 적재 (분모 확정)

**Actor**: 배치 프로세스 (오케스트레이터 단계 1) / 운영자(초기 1회)
**Preconditions**:
- `.env`에 `DART_API_KEY` 존재.
- 단계 1 적재기 `scripts/00_fetch_corpcode.py` 사용 가능.

**Trigger**: 배치 최초 실행, 또는 corpCode 갱신 주기 도래(증분 모드 또는 운영자 수동).

### Primary Flow (Happy Path)
1. 게이트웨이 경유로 `corpCode` 엔드포인트를 **1콜** 호출한다(ZIP 응답).
2. ZIP을 해제해 XML을 파싱한다 — `corp_code / corp_name / stock_code / modify_date` 4필드.
3. 전체 공시대상(실측 **118,201개**) 중 `stock_code`가 **비어있지 않은** 행만 상장사로 필터한다.
4. `corp` 테이블에 upsert한다(PK=`corp_code`). 상장사 행은 `is_listed=1`로 표시.
5. `api_call_log`에 1콜 기록, `job_checkpoint`에 `(corpCode, '', '', '', '', '', '')` = `done` 기록
   (corpCode는 자연키 7축 중 endpoint만 사용, 나머지 6축 모두 `''`).

**Postconditions**:
- `SELECT COUNT(*) FROM corp WHERE is_listed=1` ≈ **3,967**.
- 이후 UC-2~UC-5가 순회할 분모가 확정된다.

### Alternative Flows
- **UC-1-A1: corpCode 갱신(상장사 목록 변동)** — 정기 재호출 시
  1. 새 corpCode를 받아 `corp` 테이블에 upsert한다.
  2. 신규 상장(이전에 없던 `corp_code` + `stock_code` 보유)은 `is_listed=1`로 신규 행이 생긴다 → UC-6이 미완료 단위로 큐잉.
  3. 상장폐지(직전 `is_listed=1` → 신규 응답에 stock_code 없음)는 `is_listed=0`으로 전환한다.
     기존 적재 데이터는 보존하되 신규 순회 분모에서 제외한다. (edge: UC-6-EC4 참조)

### Error Flows
- **UC-1-E1: ZIP/XML 파싱 실패** — 응답이 ZIP이 아니거나 깨진 경우
  1. raw(원본 ZIP/바이트)를 `raw/corpCode/` 에 보존한다.
  2. 분모를 갱신하지 않고 checkpoint를 `failed`로 기록, 배치는 비정상 종료 코드로 운영자에게 알린다(분모 없이는 후속 진행 불가).
- **UC-1-E2: corpCode 단계에서 일일 한도(020)** — (가능성 낮으나) `DailyLimitReached`
  1. checkpoint 저장 후 **exit 0**. 다음 실행이 단계 1부터 재개.

### Edge Cases
- **UC-1-EC1**: `stock_code`가 공백 문자열(`" "`)/`null` 모두 비상장으로 간주 — 필터에서 제외.
- **UC-1-EC2**: 외국기업(예 GRT, stock_code=900290)도 `stock_code`가 있으면 상장사 분모에 포함.

### Data Requirements
- **Input**: `crtfc_key` (corpCode는 corp_code 파라미터 불필요).
- **Output**: `corp` 테이블(upsert), `raw/corpCode/CORPCODE.zip` 보존.
- **Side Effects**: `api_call_log` +1, `job_checkpoint`(corpCode) = done.

---

## UC-2: company 기업개황 적재

**Actor**: 배치 프로세스 (오케스트레이터 단계 2)
**Preconditions**: UC-1 완료(분모 존재). 오늘 콜 수 < 임계값.
**Trigger**: 오케스트레이터가 분모를 순회하며 `(company, corp_code)` 미완료 단위에 도달.

### Primary Flow (Happy Path)
1. 분모에서 다음 미완료 `corp_code`를 가져온다(checkpoint에 `done`/`skipped` 아닌 것).
2. 게이트웨이로 `company` 엔드포인트를 corp_code당 **1콜** 호출한다.
3. 응답은 **flat 형**(`list` 키 없음, 최상위 17필드 직접). 게이트웨이가 status/message를 제외한 나머지를 단일 row로 정규화해 반환한다(PROBE 함정 1 교정).
4. raw를 `raw/company/<corp_code>.json` 에 저장한다(ELT L0).
5. 17필드를 `company` 테이블에 upsert한다(PK=`corp_code`).
6. `api_call_log` +1, `job_checkpoint`(company, corp_code, '', '', '', '', '') = `done`
   (company는 7축 중 endpoint+corp_code만 사용, 나머지 5축 `''`).

**Postconditions**:
- 해당 corp_code의 `company` 행 1건 존재.
- 전체 완료 시 `SELECT COUNT(*) FROM company` == `SELECT COUNT(*) FROM corp WHERE is_listed=1` (AC-4).

### Alternative Flows
- **UC-2-A1: 이미 done인 단위 재실행** — 멱등 (NFR-1)
  1. checkpoint가 `done`이면 API를 호출하지 않고 즉시 다음 단위로 진행.

### Error Flows
- **UC-2-E1: status 013(데이터없음)** — 기업개황 미존재(드묾)
  1. raw 저장(빈 payload 가능). 2. `job_checkpoint` = `skipped` 기록. 3. **재호출하지 않음**.
- **UC-2-E2: 분당 한도(021)** — 게이트웨이 backoff
  1. 게이트웨이가 backoff(5/10/20/40초) 재시도로 흡수. 2. 성공 시 정상 진행.
  3. 재시도 소진 → `_retry_exhausted` 반환 → 배치는 해당 단위 `failed` 기록 후 다음 단위 진행.
- **UC-2-E3: 일일 한도(020)** — `DailyLimitReached`
  1. 현재까지 checkpoint 저장. 2. **exit 0**으로 graceful stop (FR-2). 3. 다음 실행이 이어받음.
- **UC-2-E4: raw 저장됐으나 파싱/upsert 실패** — (FR-4 reprocess)
  1. raw는 이미 `raw/company/<corp_code>.json`에 존재. 2. checkpoint를 `failed`로 둔다.
  3. 재실행 시 **API 재호출 없이** raw에서 재처리(reprocess) → 성공 시 `done`.

### Edge Cases
- **UC-2-EC1**: 외국기업(GRT)·일부 필드 누락 시 NULL 허용으로 저장(스키마 17필드 고정, 빈 값 NULL).
- **UC-2-EC2**: flat 응답이 status만 있고 payload가 비면 row=0 → 013과 동일하게 `skipped` 처리.

### Data Requirements
- **Input**: `corp_code`, `crtfc_key`.
- **Output**: `company` 테이블 upsert, `raw/company/<corp_code>.json`.
- **Side Effects**: `api_call_log` +1, checkpoint(company, corp_code) 전이.

---

## UC-3: 공시목록(list) 적재 (날짜창 분할)

**Actor**: 배치 프로세스 (오케스트레이터 단계 3)
**Preconditions**: UC-1 완료. company 단계 후(또는 병행). 오늘 콜 수 < 임계값.
**Trigger**: 오케스트레이터가 `(list, corp_code, 날짜창)` 미완료 단위에 도달.

### Primary Flow (Happy Path)
1. 대상 `corp_code`와 적재할 **날짜 범위**를 결정한다(`bgn_de`~`end_de`).
2. 날짜 범위가 넓으면 **날짜창**으로 분할한다(예 분기/반기 단위).
   **한 날짜창 = 한 checkpoint 단위**(자연키 7축 중 `endpoint=list, corp_code, bgn_de, end_de` 사용,
   `bsns_year/reprt_code/fs_div`는 `''`).
3. 해당 창 단위를 `in_progress`로 commit하고, raw 경로를 write-ahead 기록한다(UC-6-E4 복구 규칙).
4. 그 창의 **모든 페이지**를 끝까지 호출한다(`page_no` 증가, 9필드 list 형). 페이지가 많으면 추가 콜.
5. 페이지별 raw를 `raw/list/<corp_code>_<bgn>_<end>_p<page_no>.json` 에 원자 쓰기로 저장한다.
6. 창의 전 페이지 raw를 정규화해 **`disclosure_meta` 테이블에 멱등 UPSERT**(PK=`rcept_no`)한다 — 이것이 staging(SSOT).
   Parquet(`disclosures/`)은 **여기서 만들지 않는다**(UC-7 빌드에서 staging→Parquet 재생성).
7. 창의 **모든 페이지를 끝낸 뒤에만** checkpoint(list, corp_code, '', '', '', bgn_de, end_de) = `done` 기록.
   **부분 페이지에서 done 금지**(중간 페이지까지만 받고 done 처리하면 누락 발생).
8. 창별로 `api_call_log` +N(페이지 수) 기록.

**Postconditions**:
- 지정 날짜 범위의 공시목록이 누락·중복 없이 `disclosure_meta`(SSOT)에 적재됨(`rcept_no` PK UPSERT로 중복 흡수).
- 같은 창을 재처리해도 `disclosure_meta` UPSERT가 덮어쓰므로 행 중복 0(멱등).

### Alternative Flows
- **UC-3-A1: 전체 날짜범위 모드** — 기업별 모드 대신 전체 기간 일괄(FR-7 연계)
  1. corp_code 단위가 아니라 전 기간을 날짜창으로 슬라이스해 순회.
- **UC-3-A2: 페이지네이션** — 한 창에 결과가 page 한도 초과

  1. `page_no`를 증가시키며 추가 콜한다. 모든 페이지는 **같은 창 단위(동일 7축 자연키)** 에 속한다.
  2. 창의 마지막 페이지까지 받아 `disclosure_meta` UPSERT를 모두 마친 **뒤에만** 그 창을 `done`으로 전이.
     중간 페이지에서 중단되면 그 창은 `in_progress`로 남아 다음 실행에서 raw reprocess 또는 재호출(UC-6-E4).

### Error Flows
- **UC-3-E1: status 013(해당 창 공시 없음)** — 정상
  1. raw 저장. 2. checkpoint = `skipped`. 3. 재호출 안 함.
- **UC-3-E2: 일일 한도(020)** — checkpoint 저장 후 exit 0 (UC-2-E3 동일).
- **UC-3-E3: 분당 한도(021)** — 게이트웨이 backoff 흡수, 소진 시 `failed`.
- **UC-3-E4: raw 저장 후 `disclosure_meta` UPSERT 실패** — staging write 오류
  1. 창의 raw 페이지들은 이미 디스크에 존재(`in_progress`). 2. checkpoint는 `done`으로 전이되지 않음.
  3. 재실행 시 raw에서 재처리(FR-4) → `disclosure_meta` 멱등 UPSERT, **API 재호출 없음**.

### Edge Cases
- **UC-3-EC1: 날짜창 경계 누락·중복** — 인접 창의 `end_de`/`bgn_de` 경계일이 겹치거나 비어선 안 됨.
  창 분할 규칙은 **반열림 구간**(`[bgn, end)`) 또는 경계일 중복 허용 + `rcept_no` PK 중복 제거로 누락 0·중복 0 보장.
- **UC-3-EC2: 대형사 대량 공시** — 창당 결과가 매우 많으면 페이지 콜 증가 → 일일 한도 소비 가속(FR-2가 흡수).
- **UC-3-EC3: 상장 이전 날짜창** — 상장 전 기간 창은 013(skipped)로 종결, 재호출 금지.

### Data Requirements
- **Input**: `corp_code`, `bgn_de`, `end_de`, `page_no`, `crtfc_key`.
- **Output (staging)**: `disclosure_meta` UPSERT(PK=`rcept_no`, SSOT), `raw/list/...` 페이지별 보존.
  Parquet(`disclosures/`)은 이 UC가 만들지 않음 — UC-7 빌드 산출물.
- **Side Effects**: `api_call_log` +N(창·페이지 수), checkpoint(창 7축 단위) `in_progress→done/skipped/failed` 전이.

---

## UC-4: 재무제표(fnlttSinglAcntAll) 적재 (SQLite staging)

**Actor**: 배치 프로세스 (오케스트레이터 단계 4)
**Preconditions**: UC-1 완료. 대상 연도 목록·보고서 4종·fs_div 2종 정의. 오늘 콜 수 < 임계값.
**Trigger**: 오케스트레이터가 `(fnlttSinglAcntAll, corp_code, year×reprt×fs_div)` 미완료 단위에 도달.

### Primary Flow (Happy Path)
1. 대상 `corp_code`에 대해 단위 매트릭스를 전개한다:
   **연도(예 2개)** × **보고서 4종**(`11011` 사업 / `11012` 반기 / `11013` 1분기 / `11014` 3분기)
   × **fs_div 2종**(`CFS` 연결 / `OFS` 별도) ≈ corp당 **~16콜**.
2. 단위를 `in_progress`로 commit하고 raw 경로를 write-ahead 기록한다(UC-6-E4 복구 규칙).
3. 각 단위(`bsns_year, reprt_code, fs_div`)를 게이트웨이로 **1콜** 호출한다(list 형, 계정 long).
   raw를 `raw/fnlttSinglAcntAll/<corp_code>_<year>_<reprt>_<fs_div>.json` 에 원자 쓰기로 저장한다.
4. **Long 포맷**으로 정규화해 **SQLite `financials_stage` 테이블에 UPSERT**한다(staging SSOT).
   **PK 6축**: `(corp_code, bsns_year, reprt_code, fs_div, sj_div, account_id)`.
   컬럼: 위 6축 + `(account_nm, thstrm_amount, frmtrm_amount, bfefrmtrm_amount, ord, currency)`.
   Parquet(`financials/`)은 **여기서 만들지 않는다** — UC-7 빌드에서 `financials_stage`→Parquet 재생성.
5. 단위 전 계정행 UPSERT 완료 후에만 checkpoint(fnlttSinglAcntAll, corp_code, year, reprt, fs_div, '', '') = `done`.
   `api_call_log` +1 기록.

**Postconditions**:
- 삼성전자(00126380)는 `fs_div=CFS` 행이 `financials_stage`에 존재(AC-3).
- 리노공업(00369657)은 `fs_div=OFS` 행이 존재, `fs_div=CFS`는 skipped(행 0)(AC-3).
- **멱등**: 같은 단위를 재처리해도 `financials_stage` PK(6축) UPSERT가 기존 행을 덮어쓰므로 **중복 0**.

### Alternative Flows
- **UC-4-A1: CFS·OFS 둘 다 호출(FR-3)** — 필수 분기
  1. 같은 (year, reprt)에 대해 CFS와 OFS를 **각각 독립 단위**로 호출한다.
  2. 한쪽이 013이어도 다른 쪽은 정상 적재될 수 있다(완전성).

### Error Flows
- **UC-4-E1: status 013(해당 보고서/구분 미존재)** — 정상, 콜 1회 소모(FR-3)
  1. raw 저장. 2. checkpoint = `skipped`. 3. **재호출하지 않음**(콜 낭비 방지).
  - 예: 리노공업 `fs_div=CFS` 8콜 전부 013 → 8단위 모두 skipped (PROBE 함정 2).
- **UC-4-E2: 일일 한도(020)** — checkpoint 저장 후 exit 0. 16콜 매트릭스 중간에서도 done 단위는 보존.
- **UC-4-E3: 분당 한도(021)** — 게이트웨이 backoff, 소진 시 해당 단위 `failed`.
- **UC-4-E4: raw 저장 후 `financials_stage` UPSERT 실패** — staging write 오류
  1. raw는 이미 디스크에 존재(`in_progress`). 2. checkpoint `done` 전이 안 됨.
  3. 재실행 시 raw에서 재처리(FR-4) → `financials_stage` 멱등 UPSERT, **API 재호출 없음**.

### Edge Cases
- **UC-4-EC1: CFS·OFS 둘 다 013** — 재무 자체가 없는 신규상장/SPAC 등
  1. 16단위 전부 skipped로 종결. 2. 해당 corp_code는 `financials_stage`에 행이 없음(정상).
  3. 재실행 시 16단위 전부 skipped라 재호출 0(콜 낭비 0).
- **UC-4-EC2: 대형사 대용량 응답** — 계정 수 많은 기업
  1. 단일 응답이 수백 행이어도 `financials_stage` 일괄 UPSERT로 스키마 안 깨짐(기업마다 계정 집합 달라도 PK 6축으로 흡수).
- **UC-4-EC3: 신규 연도/보고서 추가(증분)** — FR-7
  1. 직전 완료 시점 이후 신규 (year, reprt) 단위만 큐잉, 기존 done 단위는 재호출 안 함.
- **UC-4-EC4: 분기 보고서 미제출 기업** — 일부 reprt_code만 013
  1. 제출된 보고서만 done, 미제출은 skipped. 부분 적재가 정상 상태.

### Data Requirements
- **Input**: `corp_code, bsns_year, reprt_code, fs_div, crtfc_key`.
- **Output (staging)**: SQLite `financials_stage` UPSERT(PK 6축, SSOT), `raw/fnlttSinglAcntAll/...`.
  Parquet(`financials/`)은 이 UC가 만들지 않음 — UC-7 빌드 산출물.
- **Side Effects**: `api_call_log` +1/단위, checkpoint(7축 단위) `in_progress→done/skipped/failed` 전이.

---

## UC-5: 지분(majorstock / elestock) 적재

**Actor**: 배치 프로세스 (오케스트레이터 단계 5)
**Preconditions**: UC-1 완료. 오늘 콜 수 < 임계값.
**Trigger**: 오케스트레이터가 `(majorstock, corp_code)` / `(elestock, corp_code)` 미완료 단위에 도달.

### Primary Flow (Happy Path)
1. 대상 `corp_code`에 대해 `majorstock`(대량보유 13필드)을 **1콜** 호출한다.
2. raw를 `raw/majorstock/<corp_code>.json` 에 저장 후 정규화 적재.
3. 같은 corp_code에 대해 `elestock`(임원·주요주주 12필드)을 **1콜** 호출한다.
4. raw를 `raw/elestock/<corp_code>.json` 에 저장 후 정규화 적재.
5. 각 엔드포인트별 `api_call_log` +1, checkpoint(majorstock/elestock, corp_code, '', '', '', '', '') = `done`
   (지분 엔드포인트는 7축 중 endpoint+corp_code만 사용, 나머지 5축 `''`).

**Postconditions**:
- corp_code당 지분 2단위(majorstock, elestock)가 done/skipped로 종결.

### Alternative Flows
- **UC-5-A1: majorstock·elestock 독립 단위** — 한쪽만 실패해도 다른 쪽은 진행
  1. 두 엔드포인트는 별개 checkpoint 단위. elestock 실패가 majorstock done에 영향 없음.

### Error Flows
- **UC-5-E1: status 013(지분 공시 없음)** — 정상
  1. raw 저장. 2. checkpoint = `skipped`. 3. 재호출 안 함.
- **UC-5-E2: 일일 한도(020)** — checkpoint 저장 후 exit 0.
- **UC-5-E3: 분당 한도(021)** — 게이트웨이 backoff, 소진 시 `failed`.
- **UC-5-E4: raw 저장 후 정규화 실패** — raw에서 재처리(FR-4), 재호출 없음.

### Edge Cases
- **UC-5-EC1: 대형사 대용량(삼성 elestock 2,620행)** — 단일 응답 수천 행
  1. 한 콜로 2,620행을 받아 일괄 적재(행 단위 insert 금지, 일괄 write).
  2. 메모리/Parquet write가 대용량 응답을 견뎌야 함(NFR-4 단일 PC 제약 내).
- **UC-5-EC2: majorstock done / elestock failed 혼재** — 부분 실패
  1. 재실행 시 elestock(failed)만 재시도, majorstock(done)은 재호출 안 함.

### Data Requirements
- **Input**: `corp_code, crtfc_key`.
- **Output**: 지분 테이블/Parquet 적재, `raw/majorstock/<corp_code>.json`, `raw/elestock/<corp_code>.json`.
- **Side Effects**: `api_call_log` +2(또는 +1씩), checkpoint 2단위 전이.

---

## UC-6: 전체 오케스트레이션 (의존성 순서대로 미완료분 실행)

**Actor**: cron / 운영자 (`run-dart-mirror.sh` 실행) → 배치 프로세스(`scripts/02_run_batch.py`)
**Preconditions**:
- `.env`에 `DART_API_KEY`. SQLite(`db/dart.sqlite`) DDL 준비(테이블 자동 생성 허용).
- 모드 인자: `--mode full`(기본) 또는 `--mode incremental`(FR-7).

**Trigger**: cron 스케줄(예 매일) 또는 운영자 수동 실행. exit 0 시 쉘 루프가 다음 날 재호출.

### Primary Flow (Happy Path) — 며칠에 걸친 resumable 실행
1. 시작 시 `api_call_log`로 **오늘(KST) 콜 수**를 집계, 임계값(19,000) 잔여 예산을 계산한다.
2. 의존성 순서로 분모를 순회하며 미완료 단위 큐를 생성한다:
   **단계1 corpCode → 단계2 company → 단계3 list → 단계4 재무 → 단계5 지분**.
   (각 단위는 자연키 7축 `(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de)`.
   checkpoint가 `done`/`skipped`면 큐에서 제외. `in_progress`/`failed`/미존재면 큐 포함.)
3. 큐의 단위를 순서대로 게이트웨이로 호출한다(UC-2~UC-5 위임).
4. 매 콜 후 checkpoint·api_call_log를 갱신하고 오늘 콜 수를 누적한다.
5. 큐 소진(전 단위 done/skipped)까지 반복 → 완료 시 정상 종료(exit 0).

**Postconditions** (전체 완료 시):
- AC-4: `COUNT(company)` == `COUNT(corp WHERE is_listed=1)` (≈3,967).
- 재무/공시/지분이 각 corp_code에 대해 done 또는 skipped로 종결.
- 약 8만 콜, 5~6일 소요(일일 한도 분할).

### Alternative Flows
- **UC-6-A1: 일일 임계 도달 → graceful stop(FR-2, AC-2)** — 핵심 흐름
  1. 매 콜 전 `오늘 콜 수 >= 임계값(19,000)` 확인.
  2. 도달 시 현재까지 checkpoint를 저장하고 **exit 0**으로 종료한다(큐는 디스크의 checkpoint로 암묵 보존).
  3. 다음 실행이 같은 큐 생성 로직으로 **중단 지점부터** 재개(이미 done인 단위 자동 제외).
- **UC-6-A2: 게이트웨이 DailyLimitReached(020)** — 임계 직전이라도 020 수신 시
  1. 게이트웨이가 `DailyLimitReached` 예외 raise.
  2. 배치가 예외를 잡아 checkpoint 저장 후 **exit 0**(FR-2). A1과 종착 동일.
- **UC-6-A3: 증분 모드(`--mode incremental`, FR-7)**
  1. 전체 적재 완료가 전제. checkpoint의 마지막 완료 날짜/연도를 기준선으로 삼는다.
  2. 최신 공시(list 최근 날짜창)·신규 정기보고서(신규 year/reprt) 단위만 큐잉.
  3. 기존 done 단위는 재호출하지 않는다.

### Error Flows
- **UC-6-E1: 프로세스 kill / 네트워크 끊김 (AC-1 resume)** — 중간 강제 종료
  1. SIGKILL/재부팅/네트워크 단절로 배치 비정상 종료.
  2. 마지막으로 commit된 checkpoint까지는 보존(트랜잭션 경계 내 단위 단위 commit).
  3. 재실행 시 done/skipped 단위는 건너뛰고 **미완료분만** 처리.
     검증: 재실행 전후 `api_call_log` 증가분 == "남은 미완료 단위 수"(AC-1).
- **UC-6-E2: 부분 실패(특정 기업 일부 엔드포인트만 실패)** — failed 누적
  1. 어떤 corp_code의 일부 단위가 `failed`로 기록(021 소진 / 변환 오류 등).
  2. 배치는 **멈추지 않고 다음 단위로 진행**(한 기업 실패가 전체를 막지 않음).
  3. 재실행 시 `failed` 단위만 재시도 대상에 포함(`done`/`skipped`는 제외)(FR-1).
- **UC-6-E3: corpCode 미적재 상태에서 후속 단계 실행** — 분모 없음
  1. 단계 2~5는 분모(`corp` 테이블)에 의존 → 분모 없으면 단계 1을 먼저 실행하거나 종료.
- **UC-6-E4: 원자성·crash 윈도우 복구 (write-ahead + 멱등 변환)** — 단위 처리 도중 사망/잠금/쓰기 실패
  **단위 처리 순서(4단계, 이 순서를 보장해야 함)**:
  1. **checkpoint `in_progress` + raw_path write-ahead commit** — 처리 착수를 먼저 기록(어떤 raw 경로를 쓸지 함께 commit).
  2. **raw 원자 쓰기** — `os.replace`(임시파일→최종경로 원자 rename)로 raw JSON을 디스크에 확정.
  3. **staging 멱등 UPSERT** — raw를 정규화해 SQLite staging(`disclosure_meta`/`financials_stage`/company 등)에 PK UPSERT.
  4. **checkpoint `done` commit** — 위 3단계 성공 시에만 단위를 done으로 전이.

  **재실행 시 `in_progress` 단위 복구 규칙**:
  - `raw_path`의 raw 파일이 **존재하면** → **API 재호출 없이** raw에서 reprocess(2~4단계만 재수행).
  - raw 파일이 **없으면** → API를 재호출(1단계부터). (crash가 1단계 직후·2단계 전이었던 경우)
  - 목표는 **at-least-once 전달 + 멱등 변환**이지 exactly-once가 아니다. 중복 콜이 나도 staging PK UPSERT가 흡수.

  **SQLite 잠금/쓰기 실패**: checkpoint `done` commit이 실패하면 단위는 `in_progress`/`failed`로 남아 다음 실행에서 재처리(안전 측 실패).

### Edge Cases
- **UC-6-EC1: 동일 배치 중복 실행 / 멱등성(NFR-1, AC-5)** — 두 번째 실행
  1. 완료 상태에서 다시 실행하면 모든 단위가 done/skipped → 큐 비어 있음.
  2. **신규 API 콜 0**(full 모드), 테이블 행 수 불변(AC-5). raw upsert·DB upsert(PK)·checkpoint 스킵이 보장.
- **UC-6-EC2: 두 배치 프로세스 동시 기동(중복 실행 방지)** — 운영 사고
  1. `run-dart-mirror.sh`가 기존 배치 프로세스를 kill하거나 lock으로 단일 인스턴스를 보장.
  2. 락 없이 동시 실행돼도 checkpoint PK·DB PK upsert로 데이터 손상은 없으나 콜 낭비 가능 → 락 권장.
- **UC-6-EC3: 큐 생성 중 임계 이미 초과** — 시작 시점에 오늘 예산 0
  1. 큐 첫 콜 전 임계 확인 → 콜 0회로 즉시 exit 0(불필요 호출 방지).
- **UC-6-EC4: corpCode 갱신으로 분모 변동(신규상장/상폐)** — UC-1-A1 연계
  1. 신규 상장 corp_code는 미완료 단위로 자동 큐잉되어 다음 실행에서 적재.
  2. 상폐(`is_listed=0`) corp_code는 신규 순회에서 제외되나 기존 적재 데이터·checkpoint는 보존.
- **UC-6-EC5: 날짜창/연도 매트릭스 변경** — 운영자가 대상 연도 추가
  1. 새 (year, reprt, fs_div)·새 날짜창은 미완료 단위로 큐잉, 기존 done은 불변.
- **UC-6-EC6: `api_call_log` ↔ checkpoint 비대칭 (콜 1회 낭비 허용)** — in_progress 중 사망의 정상 결과
  1. 단위 처리 중 1단계(`in_progress`) 후 API 콜은 나가서 `api_call_log`에 **기록되었으나**(콜 소비),
     2~4단계 완료 전 프로세스가 사망 → checkpoint는 `done`이 아닌 `in_progress`로 남는다.
  2. 재실행 시 이 단위는 미완료로 다시 큐잉되어 **재처리**된다(raw 존재 시 재호출 없음 / 없으면 재호출).
  3. raw가 없어 재호출한 경우 **같은 단위에 콜이 2회** 기록된다 → `api_call_log` 증가분이 "미완료 단위 수"보다
     클 수 있다. 이는 **at-least-once의 정상적 비대칭**이며 콜 1회 낭비를 허용한다(데이터 중복은 staging UPSERT가 0으로 흡수).
  4. 따라서 AC-1의 "증가분 == 남은 미완료 단위 수"는 **crash 윈도우가 없을 때** 성립하는 정상 경로 기준이며,
     crash 복구 경로에서는 "증가분 >= 남은 미완료 단위 수"가 정확한 불변식이다.

### Data Requirements
- **Input**: `--mode {full|incremental}`, `.env` API key, 대상 연도·날짜범위·임계값 설정.
- **Output (staging SSOT)**: `corp / company / disclosure_meta / financials_stage / job_checkpoint / api_call_log`
  SQLite 테이블, `raw/` 트리 전체. **Parquet(`financials/`·`disclosures/`)은 이 배치가 아니라 UC-7 빌드가 생성**.
- **Side Effects**:
  - `api_call_log`에 모든 콜 `(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de,
    status, http_status, elapsed_ms, bytes, called_at)` 기록(NFR-2, 자연키 7축으로 단위 역추적 가능).
  - `job_checkpoint`(PK 7축) 단위 상태 전이(`in_progress`→`done`/`failed`/`skipped`).
  - exit code: 정상 완료·graceful stop·임계 초과 모두 **0**(cron 루프 친화, FR-2/AC-2).
  - 비정상(분모 파싱 실패 등 복구 불가)만 비-0 종료.

---

## UC-7: Parquet 빌드 (staging → 분석 산출물 재생성)

**Actor**: 배치 프로세스(적재 완료 후 빌드 단계) / 운영자(수동 재빌드)
**Preconditions**: SQLite staging 테이블(`financials_stage`, `disclosure_meta`)에 적재 데이터 존재.
**Trigger**: 본 배치(UC-6) 종료 후 자동 호출, 또는 운영자가 분석 산출물 갱신을 위해 수동 실행.

### Primary Flow (Happy Path)
1. staging 테이블을 SSOT로 읽는다 — **API를 호출하지 않는다**(빌드는 순수 변환, 콜 0).
2. `financials_stage`를 `financials/year=<bsns_year>/...` Long Parquet로 **결정적 재생성**한다
   (연도 파티션 단위로 **덮어쓰기**, append 아님).
3. `disclosure_meta`를 `disclosures/year=<연도>/...` Parquet로 **결정적 재생성**한다(파티션 덮어쓰기).
4. 빌드 메타(생성 시각·소스 행 수·산출 행 수)를 로그/매니페스트에 기록한다.

**Postconditions**:
- Parquet 산출물이 staging의 현재 상태와 **정확히 일치**(파생물 = f(staging), 결정적).
- 동일 staging에서 재빌드 시 산출 Parquet **행 수·내용 동일**(idempotent rebuild).

### Alternative Flows
- **UC-7-A1: 부분 재빌드(특정 연도 파티션만)** — 증분 적재 후
  1. 변경된 `bsns_year`/연도 파티션만 골라 그 파티션만 덮어쓴다. 나머지 파티션은 불변.

### Error Flows
- **UC-7-E1: Parquet write 실패(디스크/권한)** — staging 무손상
  1. staging은 SSOT라 영향 없음. 2. 빌드는 실패 종료, **재실행 시 같은 staging에서 그대로 재생성**(멱등).
- **UC-7-E2: staging 일부 행 손상/타입 불일치** — 변환 단계 검출
  1. 손상 행을 로그에 기록. 2. 정책에 따라 해당 파티션 빌드 중단 또는 행 스킵. 적재(raw)는 무손상이라 재처리 가능.

### Edge Cases
- **UC-7-EC1: 적재 중 동시 빌드 회피** — 빌드는 적재 단위 commit 경계 밖에서 실행 권장(읽기 일관성).
- **UC-7-EC2: 빈 staging** — 행 0이면 빈/스킵 Parquet 산출(에러 아님).

### Data Requirements
- **Input**: SQLite staging(`financials_stage`, `disclosure_meta`).
- **Output**: `financials/`·`disclosures/` Parquet(파티션 덮어쓰기).
- **Side Effects**: **API 콜 0**(`api_call_log` 변동 없음), checkpoint 변동 없음. 순수 파생 빌드.

---

## 부록 A: status 코드 → checkpoint 상태 매핑 (테스트 결정표)

checkpoint 상태 전이 흐름: 단위 착수 → **`in_progress`**(write-ahead) → 결과에 따라 `done`/`skipped`/`failed`.
crash로 `in_progress`에 멈춘 단위는 재실행 시 raw 존재 여부로 재처리/재호출 결정(UC-6-E4).

| 게이트웨이 status | 반환 형태 | 게이트웨이 동작 | 착수 시 | 최종 checkpoint | 재호출? |
|---|---|---|---|---|---|
| (단위 착수) | — | — | `in_progress`(raw write-ahead) | (결과로 전이) | — |
| `000` | rows(list) | rows 반환 | `in_progress` | `done` | 아니오 |
| `013` | rows=[] | 빈 rows 반환 | `in_progress` | `skipped` | **아니오** |
| `021` | (내부 처리) | backoff 재시도(5/10/20/40s) | `in_progress` | (성공 시)`done` | 게이트웨이 내부 |
| `_retry_exhausted` | **dict** status | 021 재시도 소진, dict 반환 | `in_progress` | `failed` | 다음 실행 재시도 |
| `020` | (예외) | `DailyLimitReached` raise | `in_progress` 유지 | (직전까지)저장 후 exit 0 | 다음 실행 |
| `_nonjson` | **dict** status | message 일부 dict 반환 | `in_progress` | `failed` | 다음 실행 재시도 |

**오케스트레이터 처리 주의 (양쪽 형태 모두 핸들링)**:
- `020`은 **예외(`DailyLimitReached`) 경로**다 — try/except로 잡아 checkpoint 저장 후 exit 0. (다른 status와 분기 형태가 다름)
- `_retry_exhausted`·`_nonjson`은 **정상 반환 dict의 `status` 필드** 경로다 — 반환값 분기로 잡아 **둘 다 `failed` 기록**.
- 즉 오케스트레이터는 **예외 경로(020)** 와 **dict status 경로(_retry_exhausted/_nonjson)** 를 **양쪽 다** 처리해야 한다.
  한쪽만 처리하면 미완 단위가 `in_progress`로 방치되어 다음 실행에서 콜이 재낭비된다.
- `in_progress`로 끝난 단위(어떤 이유로든 done/skipped/failed 미기록)는 다음 실행에서 미완료로 재큐잉된다(UC-6-E4).

## 부록 B: 핵심 AC ↔ UC 추적표 (E2E 진입점)

| AC | 검증 대상 | 주 UC |
|---|---|---|
| AC-1 resume | kill 후 done 재호출 안 함; crash 윈도우 복구 | UC-6-E1, UC-6-E4, UC-6-EC1, UC-6-EC6 |
| AC-2 graceful stop | 임계/020 시 exit 0 후 재개 | UC-6-A1, UC-6-A2 |
| AC-3 CFS/OFS 분기 | 리노 OFS>0/CFS=0, 삼성 CFS>0 (`financials_stage` 기준) | UC-4 Primary, UC-4-A1, UC-4-E1, UC-4-EC1 |
| AC-4 완전성 | company 행수 == 상장사 분모 | UC-2 Primary, UC-6 Primary |
| AC-5 멱등 | **staging SSOT에서 성립** — 재실행 시 신규 콜 0(full 모드) + **SQLite staging PK UPSERT로 행 수 불변**, Parquet은 재빌드해도 동일 행수(결정적) | UC-6-EC1, UC-2-A1, UC-3 Postconditions, UC-4 Postconditions, UC-7 Primary, UC-7-E1 |

> **AC-5 멱등 정합성 메모**: 멱등은 두 층에서 보장된다. (1) **적재 층** — checkpoint(7축 자연키)가 done/skipped면 재호출 0,
> raw 재처리 시 staging PK UPSERT(disclosure_meta=rcept_no, financials_stage=6축, company=corp_code)가 덮어써 **행 수 불변**.
> (2) **빌드 층(UC-7)** — Parquet은 staging에서 결정적으로 재생성되므로 동일 staging→동일 Parquet 행 수.
> "재실행 시 행 수 불변"은 더 이상 Parquet append 누적이 아니라 **staging UPSERT + Parquet 재빌드**로 성립한다.
