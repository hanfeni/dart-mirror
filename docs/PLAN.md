# Implementation Plan: 본 배치 적재기 (Full Batch Loader)

> Based on [PRD](./PRD.md) §1, [Use Cases](./use-cases/full-batch-loader_use_cases.md) UC-1~7,
> [QA Test Cases](./qa/full-batch-loader_test_cases.md). 게이트웨이 계약: [dart_client.py](../scripts/dart_client.py).
> 실측: [_probe/PROBE_RESULT.md](../_probe/PROBE_RESULT.md).
>
> **진행 방식**: 이 프로젝트는 git 없이 진행한다. 각 슬라이스 = "1 커밋" 단위지만 실제 커밋 대신
> 슬라이스 완료 시 `.claude/scratchpad.md`에 (무엇을 했는지 / 통과한 TC / 다음 슬라이스)를 기록한다.
> 테스트는 전부 **mock 기반**(`DartClient.get` 목킹, 실 HTTP 없음). 검증 약어: MCC/CP/ACL/stage/exit는 QA 문서 정의를 따른다.

---

## 0. Prerequisites verified (선행 문서 존재 확인)

- **PRD**: `docs/PRD.md` — §1 본 배치 적재기 (FR-1~7, NFR-1~5, AC-1~6, §1.8 스키마, §1.10 파일구조). ✅ 존재
- **Use cases**: `docs/use-cases/full-batch-loader_use_cases.md` — UC-1~7 + 에러/엣지 + 부록 A(status→checkpoint 결정표) + 부록 B(AC↔UC). 시나리오 7개 main + 다수 alt/error/edge. ✅ 존재
- **QA test cases**: `docs/qa/full-batch-loader_test_cases.md` — 픽스처 11종 + 섹션 1~9 TC(약 70+개) + 부록 A(TC↔UC↔AC) + 부록 B(AC별 진입 TC). ✅ 존재
- **Architecture review**: PRD/UC/QA 전반에 "(아키텍처 리뷰 반영)" 결정 명문화 — 모듈 3분할(02_run_batch / loaders / storage), checkpoint 7축 자연키, staging SSOT + Parquet 재빌드 분리, write-ahead 4단계, params_hash PK 제거. **verdict: PASS** (데이터 정합성 확정 반영 완료).
- **재사용(수정 금지)**: `scripts/dart_client.py`(게이트웨이, FR-6 단방향 batch→client), `scripts/00_fetch_corpcode.py`(corp 분모). ✅ 존재.

---

## 모듈 구조 (아키텍트 확정 — 단방향 의존)

```
02_run_batch.py  (오케스트레이터: 분모 순회·큐잉·status 분기·exit 0·UC-7 빌드 트리거)
      │  ↓ 호출
   loaders.py    (엔드포인트별 파싱/정규화: company/list/financials/stock — 함수 단위, 1000줄 초과 시 loaders/ 패키지 분리)
      │  ↓ 호출
   storage.py    (DDL·WAL·인덱스 / staging UPSERT / raw 원자쓰기 / Parquet 빌드 / today_call_count_kst / api_call_log)
      │  ↓ 호출
  dart_client.py (게이트웨이 — 수정 금지. loaders/orchestrator가 import만)
```

- `storage.py`가 토대 → **슬라이스 1**. 모든 후속 슬라이스는 storage 위에서 TDD.
- 공통 자료형: `Unit = NamedTuple(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de)` (7축, 미사용 축은 `''`). storage에 정의해 전 모듈 공유.

---

## Implementation plan (9 slices)

### Slice 1 — storage DDL + WAL + 인덱스 + staging UPSERT 토대  **[INTEGRITY PRE-REVIEW]**
**의존성**: 없음 (토대). **신규 파일**: `scripts/storage.py`, `tests/conftest.py`, `tests/test_storage_schema.py`.

**구현 내용**
- `storage.connect(db_path)`: WAL 영구 설정(최초 1회 `PRAGMA journal_mode=WAL`) + 연결별 `PRAGMA synchronous=NORMAL; busy_timeout=5000`. `Path(__file__).resolve().parent.parent` 루트 규약 유지.
- `init_db(con)`: DDL 6테이블 — `company`(PK corp_code, 17필드), `disclosure_meta`(PK rcept_no), `financials_stage`(복합 PK 5축: corp_code,bsns_year,reprt_code,fs_div,**row_idx** — 실측 결과 DART 재무 행은 sj_div+account_id로 유일하지 않아[SCE 자본변동표 최대 8회 반복] 응답 행순번 row_idx를 PK 축으로 사용), `job_checkpoint`(복합 자연키 7축 PK + status/attempt/raw_path/updated_at), `api_call_log`(id PK + params_hash 관측용 컬럼 + called_at). **`corp`는 00_fetch_corpcode.py가 생성하므로 `CREATE TABLE IF NOT EXISTS`로 공존.**
- **nit-2 갭 해소**: 지분 staging 테이블 2종 정의 — `major_stock_stage`/`elestock_stage`. 멱등 PK는 corp_code당 multi-rcept_no·multi-row이므로 `(corp_code, rcept_no, row_ord)` 복합키(또는 corp_code 단위 delete-then-insert). PRD §1.8 표에 없던 갭을 여기서 메운다.
- 인덱스(NFR-5): `job_checkpoint(status)`, `api_call_log(called_at)`.
- staging UPSERT 헬퍼: `upsert_financials(con, rows)` / `upsert_disclosure(con, rows)` / `upsert_company(con, row)` — `INSERT ... ON CONFLICT(<PK>) DO UPDATE SET col=excluded.col` + `executemany` 일괄(행 단위 insert 금지, UC-5-EC1 대용량 대비).
- `Unit` NamedTuple(7축) 정의.

**커버**: FR-1(7축), FR-5(staging SSOT), NFR-1/NFR-5. AC-5의 staging 층 토대.
**대응 TC**: 4.2.1(financials_stage UPSERT 멱등), 3.1.4(rcept_no 중복 흡수), 5.2.1(2,620행 일괄), 7.6(api_call_log 컬럼 완전성), 6.5.2(행 수 불변 토대).
**검증(done 조건)**: `tests/test_storage_schema.py` — DDL 6+2테이블 생성·인덱스 존재·WAL 모드 확인; 같은 financials row를 2회 UPSERT 후 `COUNT(*)` 불변(PK 6축 흡수); rcept_no 중복 list row UPSERT 후 중복 0; 2,620행 `executemany` 1회 호출 검증.

---

### Slice 2 — raw 원자 쓰기 + write-ahead 4단계 + in_progress 복구  **[INTEGRITY PRE-REVIEW]**
**의존성**: Slice 1(checkpoint 테이블 위). **수정/신규**: `scripts/storage.py`(추가), `tests/test_storage_atomic.py`.

**구현 내용 (FR-4 4단계 고정)**
1. `checkpoint_in_progress(con, unit, raw_path)`: `job_checkpoint` UPSERT status='in_progress' + raw_path → **commit**(write-ahead intent).
2. `write_raw_atomic(path, data)`: `tempfile.NamedTemporaryFile(dir=path.parent, delete=False)` → `json.dumps(ensure_ascii=False)` → `flush()` → `os.fsync()` → `os.replace()`(동일 FS 원자 rename, 부분쓰기 방지; macOS fsync 고려).
3. (staging UPSERT는 loaders가 호출 — Slice 1 헬퍼 재사용)
4. `checkpoint_done(con, unit)`: status='done' UPDATE → **commit**.
- `checkpoint_skipped/failed(con, unit)` 헬퍼.
- `recover_unit(con, unit)`: in_progress 단위에 대해 `raw_path` 존재 → reprocess 신호(API 재호출 없음) / 없음 → 재호출 신호. (복구 규칙 격리)

**커버**: FR-4(4단계 write-ahead, os.replace), AC-6(crash 복구), NFR-1.
**대응 TC**: 6.4.1(4단계 순서), 6.4.2(in_progress+raw → MCC=0 reprocess), 6.4.3(raw 없음 → 재호출), 6.4.4(os.replace 부분쓰기 방지), 6.4.5(done commit 실패 → in_progress 잔존).
**검증(done 조건)**: `tests/test_storage_atomic.py` — 4단계 호출 순서 mock spy로 검증; write_raw_atomic 중단 시 최종 경로에 부분 파일 없음(tmp만 잔존); in_progress+raw_path 있는 단위에 recover_unit이 "reprocess" 반환; raw 없으면 "recall"; done commit을 `OperationalError`로 강제 실패 시 status가 in_progress로 남음.

---

### Slice 3 — today_call_count_kst() KST 경계 + api_call_log 기록  **[INTEGRITY PRE-REVIEW]**
**의존성**: Slice 1(api_call_log). **수정/신규**: `scripts/storage.py`(추가), `tests/test_storage_kst.py`.

**구현 내용**
- `KST = timezone(timedelta(hours=9))` (DST 없음, zoneinfo/tzdata 의존 불필요 — NFR-4).
- `log_api_call(con, endpoint, params_hash, status, http_status, elapsed_ms, bytes)`: `called_at = datetime.now(KST).isoformat()` (`+09:00` 포함). params_hash는 `hashlib.sha256` 관측용.
- `today_call_count_kst(con, now=None)`: `now or datetime.now(KST)` → 오늘 00:00:00+09:00 경계 계산 → `SELECT COUNT(*) FROM api_call_log WHERE <called_at를 fromisoformat 파싱해 KST 변환 후 경계 비교>`. **타임존 혼동 방어**를 위해 fromisoformat 파싱 비교(TC 7.4). `now` 주입 가능 설계로 freezegun 의존성 회피.
- `progress(con)`: 완료/전체 단위 수 + 오늘 KST 콜 수 조회(NFR-2, 동일 함수 재사용).

**커버**: FR-2(KST 경계 단일 함수 격리), NFR-2(관측성).
**대응 TC**: 7.1(ISO8601 +09:00 포맷), 7.2(오늘 00:00 직후=카운트1), 7.3(어제 23:59=0), 7.4(UTC 자정 넘었으나 KST 같은 날 정확), 7.5(단일 함수 격리), 7.6/7.7(관측성·진행률).
**검증(done 조건)**: `tests/test_storage_kst.py` — api_call_log에 경계 전후 시드 행 주입 후 `today_call_count_kst(now=고정시각)` 카운트 검증(7.2~7.4); called_at가 `+09:00` 포함 확인; progress()가 동일 경계 함수 사용 확인.

---

### Slice 4 — financials loader (CFS/OFS, Long 정규화)
**의존성**: Slice 1·2(staging UPSERT + 원자쓰기). **신규**: `scripts/loaders.py`(financials 함수), `tests/test_loaders_financials.py`. **픽스처**: FX-samsung-cfs, FX-samsung-ofs, FX-rino-cfs, FX-rino-ofs.

**구현 내용**
- `parse_financials(rows, fs_div) -> list[stage_row]`: 게이트웨이 `rows`(list형 Long)를 5축 PK + (sj_div, account_id, account_nm, thstrm/frmtrm/bfefrmtrm_amount, ord, currency)로 정규화. **row_idx 부여(구현 결정·실측 반영)**: DART 재무 행은 (sj_div, account_id)로 유일하지 않다(삼성 176행 중 SCE 자본변동표가 같은 계정코드를 최대 8회 반복, ord 추가해도 13개 중복). 응답 행순번 `row_idx`를 PK 축으로 부여해야 유일성·멱등 보장(같은 단위 재처리 시 같은 순서로 같은 행→덮어쓰기). account_id는 일반 컬럼(분석용 보존). sj_div는 BS/IS/CIS/CF/SCE 5종.
- `load_financials_unit(con, client, unit) -> status`: in_progress → client.get(fnlttSinglAcntAll) → raw 원자저장 → parse → financials_stage UPSERT → done. 013 → skipped. (4단계는 Slice 2 헬퍼 위임)

**커버**: FR-3(CFS·OFS 각각), FR-5(Long), AC-3(분기), UC-4.
**대응 TC**: 4.1.1(단위 적재), 4.1.2(삼성 CFS>0), 4.1.4(리노 CFS=0 skipped/OFS>0), 4.2.1(멱등 2회 reprocess), 4.2.2(대용량 일괄), 4.3.1/4.3.2(013 skipped), 4.3.5(UPSERT 실패→reprocess MCC=0), 4.3.6(16단위 전부 013).
**검증(done 조건)**: 픽스처 주입 → 삼성 CFS 행>0, 리노 CFS skipped(행0)+OFS 행>0; 같은 단위 raw 2회 reprocess 시 stage 행 수 불변; account_id 빈값 fixture로 PK 충돌 없이 적재.

---

### Slice 5 — list loader (날짜창 분할 + 페이지네이션)
**의존성**: Slice 1·2. **수정/신규**: `scripts/loaders.py`(list 함수), `tests/test_loaders_list.py`. **픽스처**: FX-list-multipage.

**구현 내용**
- `date_windows(bgn, end) -> list[(bgn,end)]`: 반열림 `[bgn,end)` 분할(분기/반기 단위). 경계 중복 허용(rcept_no PK가 흡수).
- `load_list_window(con, client, unit)`: in_progress(raw_path write-ahead) → `page_no` 1부터 `total_page`까지 순회(`page_count=100`으로 콜 최소화), 페이지별 raw 원자저장(`raw/list/<cc>_<bgn>_<end>_p<page>.json`) → 전 페이지 정규화 → disclosure_meta UPSERT(PK rcept_no) → **모든 페이지 끝낸 뒤에만** done. **부분 페이지 done 금지**.

**커버**: FR-1(한 날짜창=한 단위, page_no PK 제외), UC-3.
**대응 TC**: 3.1.1(in_progress→raw→UPSERT→done), 3.1.2(7축 키), 3.1.3(2페이지 MCC=2, 마지막 후 done), 3.1.4(중복 흡수), 3.2.1(page2 직전 crash→in_progress 유지), 3.2.2(경계 누락·중복0), 3.3.1(013 skipped), 3.3.4(UPSERT 실패→reprocess MCC=0).
**검증(done 조건)**: FX-list-multipage로 MCC=2 + 마지막 페이지 후에만 CP=done; page2 직전 mock 중단 시 CP=in_progress 유지·done 미기록; 인접 창 경계 rcept_no 중복 0.

---

### Slice 6 — company loader + stock loader (지분)
**의존성**: Slice 1·2. **수정/신규**: `scripts/loaders.py`(company/stock 함수), `tests/test_loaders_company.py`, `tests/test_loaders_stock.py`. **픽스처**: FX-company-flat, FX-elestock-big.

**구현 내용**
- `load_company_unit(con, client, unit)`: client.get(company) → flat 17필드(게이트웨이가 이미 단일 row 정규화) → raw 저장 → company UPSERT(PK corp_code). 누락 필드 NULL 허용. payload 빈/013 → skipped.
- `load_stock_unit(con, client, unit, endpoint)`: majorstock/elestock 각 독립 단위. corp_code 단위 raw 저장 → `major_stock_stage`/`elestock_stage`에 **corp_code 단위 delete-then-`executemany` insert**(멱등, 2,620행 일괄). 013 → skipped.

**커버**: AC-4(완전성), UC-2, UC-5, UC-5-EC1(대용량).
**대응 TC**: 2.1.1/2.1.2(flat 17필드), 2.2.1(013 skipped), 2.2.4(reprocess MCC=0), 2.2.5(NULL 허용), 2.2.6(빈 payload skipped); 5.1.1(2단위 done), 5.1.2(독립), 5.2.1(2,620행 일괄 write), 5.3.1(013), 5.3.5(elestock만 재시도).
**검증(done 조건)**: FX-company-flat → 17필드 일치 company 행 1건; FX-elestock-big → elestock_stage 2,620행 1회 일괄 write(행단위 insert 호출 없음); majorstock done/elestock failed 혼재 후 재실행 시 elestock만 MCC=1.

---

### Slice 7 — Parquet 빌드 (staging → 재생성)  **[INTEGRITY PRE-REVIEW]**
**의존성**: Slice 1(staging 테이블). **수정/신규**: `scripts/storage.py`(빌드 함수), `tests/test_parquet_build.py`.

**구현 내용 (UC-7)**
- `build_parquet(con)`: staging만 읽고 **API 콜 0**. `financials_stage` → `pyarrow.dataset.write_dataset(partitioning=['bsns_year'], existing_data_behavior='delete_matching')`로 `parquet/financials/year=<y>/` **파티션 덮어쓰기**(append 아님). `disclosure_meta` → `parquet/disclosures/year=<y>/`. **pandas to_parquet은 파티션 덮어쓰기 미지원이므로 pyarrow write_dataset 사용**(append 누적 차단).
- 빌드 매니페스트 로그(생성시각·소스행수·산출행수, logging 모듈).
- 부분 재빌드(`year_filter`) 지원(UC-7-A1). 빈 staging → 빈/스킵(에러 아님).

**커버**: FR-5(빌드층), AC-5(Parquet 결정적 재빌드), UC-7.
**대응 TC**: 9.1(빌드 후 Parquet 생성·ACL 불변), 9.2(재빌드 행수 동일·idempotent), 9.3(staging행수==Parquet행수), 9.4(부분 재빌드), 9.5(write 실패 시 staging 무손상), 9.7(빈 staging).
**검증(done 조건)**: staging 시드 → 빌드 → Parquet 행수==staging 행수, api_call_log 불변; 2회 재빌드 시 Parquet 행수·내용 동일(delete_matching로 누적 0); 빈 staging 에러 없음.

---

### Slice 8 — corpCode 단계(UC-1) 통합 + 큐 생성 골격
**의존성**: Slice 1~3. **신규**: `scripts/02_run_batch.py`(부분), `tests/test_orchestrator_queue.py`. **픽스처**: FX-corp.

**구현 내용**
- 단계1: `00_fetch_corpcode.py`의 `fetch_corpcode_xml`/`parse_and_store` import해 위임. **corpCode는 ZIP이라 게이트웨이(JSON 전용) 우회**(requests 직접, 기존 함수 재사용). 적재 후 checkpoint(corpCode,'',...,'')=done + api_call_log+1. ZIP 파싱 실패 → CP=failed + **exit != 0**(분모 없이 진행 불가, UC-1-E1).
- `build_queue(con, mode)`: 분모(`corp WHERE is_listed=1`) × 의존성 순서(company→list→financials→stock)로 7축 단위 전개. checkpoint done/skipped 제외, in_progress/failed/미존재 포함. `--mode incremental`은 마지막 완료 날짜/연도 기준선 이후만(FR-7).
- **주의(risk 반영)**: 기존 `parse_and_store`의 `DELETE FROM corp` 전량 재삽입은 UC-1-A1(상폐 is_listed=0 전환 + 기존 보존)과 충돌 가능 → 이 슬라이스에서 갱신 시 UPSERT 방식 필요성 검토(아래 Risks 참조).

**커버**: UC-1, UC-6 큐 생성, FR-7.
**대응 TC**: 1.1.1~1.1.4(분모 확정·갱신·상폐), 1.2.1(파싱 실패 exit!=0), 6.1.2(done/skipped 큐 제외), 6.3.3(분모 없음 감지), 6.6.1/6.6.2(분모 변동), 6.6.3(증분).
**검증(done 조건)**: FX-corp 시드 → build_queue가 done 단위 제외하고 미완료만 큐잉; corp 미적재 시 단계1 선행/종료; 깨진 ZIP fixture → exit!=0.

---

### Slice 9 — 오케스트레이터 status 분기 + graceful stop + run-dart-mirror.sh  **[INTEGRITY PRE-REVIEW]**
**의존성**: Slice 1~8 전부. **수정/신규**: `scripts/02_run_batch.py`(완성), `run-dart-mirror.sh`, `tests/test_orchestrator_run.py`.

**구현 내용 (부록 A 결정표 — 양쪽 경로 핸들링)**
- `run_batch(mode) -> int`: 큐 순회. 매 단위 전 `today_call_count_kst() >= 임계(19,000)` 확인 → 도달 시 즉시 **return 0**(graceful stop, 콜 0). 시작 시점 이미 초과면 콜 0 exit 0(UC-6-EC3).
- **020 예외 경로**: `try: load_*_unit(...) except DailyLimitReached: checkpoint 저장 후 return 0`.
- **dict status 경로**: 반환 dict의 `status`가 `_retry_exhausted`/`_nonjson` → 해당 단위 `failed` 기록 후 다음 단위 진행. `013` → skipped, `000` → done.
- **양쪽 모두 처리**(회귀 방지 TC 8.7): 예외 경로와 dict 경로 둘 다 핸들링 안 하면 in_progress 방치.
- 완료/graceful stop/임계초과 모두 exit 0. 복구불가(분모 파싱)만 exit!=0. `sys.exit(run_batch(args.mode))`.
- UC-7 빌드 트리거: 큐 소진 시 `build_parquet` 호출(적재 commit 경계 밖).
- `run-dart-mirror.sh`: `flock -n` 단일 인스턴스(UC-6-EC2, skip 시 exit 0) + `pkill -f 02_run_batch.py` + `find . -name __pycache__ -delete`(캐시) + `python -c "import pyarrow,pandas"`(버전 체크) + `--mode {full|incremental}` 전달 + exit 0 루프 친화.

**커버**: FR-2, FR-6, AC-1, AC-2, 부록 A 결정표, UC-6 전체.
**대응 TC**: 6.1.1(의존성 순서 큐), 6.1.3(완전성), 6.2.1~6.2.4(graceful stop exit 0·재개), 6.3.1(resume 등식 ACL==미완료수), 6.3.2(부분 실패 진행), 6.4.6(at-least-once 부등식 ACL>=미완료수), 6.5.1/6.5.3(full 재실행 콜0·동시기동), 8.1~8.7(status→checkpoint 결정표·양경로).
**검증(done 조건)**: 전 단위 mock 000 → 큐 소진 exit 0 + company 행수==분모; 임계 도달 mock → 다음 콜 전 exit 0; 020 raise → catch 후 exit 0; `_retry_exhausted`/`_nonjson` → failed; 8.7 회귀 — 양 경로 미처리 시 in_progress 잔존 검출; 완료 상태 재실행 MCC=0·stage 행 불변.

---

### Slice 10 — Live smoke test (전체 1% 실호출 검증)  **[사용자 요구 — 본 배치 전 게이트]**
**의존성**: Slice 1~9 전부 완성(목킹 테스트 통과 후). **신규**: `scripts/03_smoke_sample.py`, `SMOKE_RESULT.md`(산출).

**목적**: 목킹 테스트는 코드 로직만 검증한다(실 HTTP 0). 본 배치(8만 콜·5~6일) 전에, 전체 상장사의 **1%(약 40곳)**를 실제 API로 적재해 (a) 목킹 가정과 실제 응답의 갭, (b) 실제 한도(020/021) 동작, (c) 실제 데이터 정합성을 검증한다. 이게 통과해야 본 배치 GO.

**구현 내용**
- `03_smoke_sample.py --pct 1`: `corp WHERE is_listed=1`에서 **결정적 1% 샘플링**(예: corp_code 해시 mod 100 == 0, 또는 stratified — KOSPI/KOSDAQ/외국기업 비율 유지). 약 40곳.
- 이 40곳에 대해 **slice 9의 오케스트레이터를 그대로 재사용**(별도 적재 로직 금지). 단 분모를 1% 샘플로 한정하는 `--sample-corp-codes` 인자만 추가. 실제 `DartClient`(목킹 아님) 사용.
- 콜 수 예산: 40곳 × ~20콜 ≈ **800콜** (일 한도 20,000의 4%, 분당 캡 900 이하라 한 번에 완료).
- 산출 `SMOKE_RESULT.md`: 실제 건당 콜 수(목킹 추정 20과 비교), status 분포(000/013/021/020 실제 발생), CFS/OFS 실제 비율, 응답 스키마가 loaders 파서와 일치하는지(파싱 실패 0 확인), 실제 raw/staging/Parquet 산출 검증, 본 배치 총량·기간 **재정교화**.

**커버**: 본 배치 진입 게이트(AC 전체의 실환경 검증), probe(3사)의 확대판(40곳).
**검증(done 조건)**: 1% 샘플 적재가 파싱 실패 0·crash 0으로 완주; SMOKE_RESULT.md에 실측 콜수/status분포/CFS·OFS비율 기록; 재실행 시 MCC=0(멱등 실환경 확인); 목킹 추정과 실측의 갭이 문서화됨. **갭이 크면(예: 건당 콜수 ±30%, 새 status 코드, 파싱 실패 발생) 해당 슬라이스로 회귀**.

> **본 배치 GO 조건**: Slice 10 통과 + 사용자 최종 승인. 그 전까지 전체 8만 콜 배치는 실행하지 않는다.

---

## Acceptance Criteria (AC-1~6, 검증 가능 조건)

- **AC-1 (resume)**: crash 윈도우 없을 때 재실행 전후 `api_call_log` 증가분 **== 남은 미완료 단위 수**(TC 6.3.1, Slice 9). crash 복구 경로에선 **>= 미완료 단위 수**(TC 6.4.6, at-least-once 비대칭).
- **AC-2 (graceful stop)**: 임계(19,000) 도달 또는 020 수신 시 프로세스 **exit 0**, 다음 실행이 마지막 done 이후 재개(TC 6.2.x, 7.2~7.4, Slice 9).
- **AC-3 (CFS/OFS 분기)**: 삼성(00126380) `financials_stage` fs_div=CFS 행>0; 리노(00369657) CFS=0(skipped)/OFS>0(TC 4.1.2·4.1.4, Slice 4).
- **AC-4 (완전성)**: 전체 완료 시 `COUNT(company) == COUNT(corp WHERE is_listed=1)`(TC 2.1.3·6.1.3, Slice 6·8·9).
- **AC-5 (멱등)**: 완료 상태 full 재실행 시 신규 콜 0 + staging(`financials_stage`/`disclosure_meta`/`company`) 행 수 불변; Parquet 재빌드 시 동일 행수(TC 6.5.x·4.2.1·9.2, Slice 1·7·9).
- **AC-6 (crash 복구)**: in_progress + raw_path 존재 단위 재실행 시 **API 재호출 없이**(MCC=0) raw reprocess → done, staging 행 수 = 정상 완료 시와 동일(TC 6.4.2·6.4.1·4.3.5, Slice 2·4·9).

---

## Files to Modify (전체 목록)

**신규**
- `scripts/storage.py` — DDL·WAL·인덱스·staging UPSERT·raw 원자쓰기·today_call_count_kst·Parquet 빌드·Unit 자료형 (Slice 1·2·3·7). 1000줄 초과 시 분리 검토.
- `scripts/loaders.py` — company/list/financials/stock 파싱·정규화 (Slice 4·5·6). 1000줄 초과 시 `loaders/`(company.py/list.py/financials.py/stock.py + `__init__` re-export) 패키지화, 호출부 인터페이스 불변.
- `scripts/02_run_batch.py` — 오케스트레이터: 큐 생성·status 분기·graceful stop·UC-7 트리거 (Slice 8·9).
- `run-dart-mirror.sh` — 루트 실행 쉘(flock·pkill·캐시·버전체크·mode·exit 0) (Slice 9).
- `tests/conftest.py` — 픽스처 11종(FX-corp/FX-company-flat/FX-samsung-cfs/ofs/FX-rino-cfs/ofs/FX-elestock-big/FX-list-multipage/FX-status-020/021-exhausted/nonjson), tmp_path DB, mock DartClient.
- `tests/test_storage_schema.py`, `tests/test_storage_atomic.py`, `tests/test_storage_kst.py`, `tests/test_loaders_financials.py`, `tests/test_loaders_list.py`, `tests/test_loaders_company.py`, `tests/test_loaders_stock.py`, `tests/test_parquet_build.py`, `tests/test_orchestrator_queue.py`, `tests/test_orchestrator_run.py`.
- (선택) `pyproject.toml` 또는 `requirements.txt` — 의존성 명시(현재 부재).

**수정 검토(원칙: 재사용 무수정, 단 1건 예외 제안)**
- `scripts/00_fetch_corpcode.py` — `parse_and_store`의 `DELETE FROM corp` → UPSERT + is_listed=0 전환으로 변경 필요성(UC-1-A1 보존 요건). **수정 전 사용자 컨펌 필요**(Risks 참조).

**수정 금지**
- `scripts/dart_client.py`(게이트웨이, FR-6 단방향), `scripts/01_probe.py`.

**생성 산출물(.gitignore 제외 대상)**
- `db/dart.sqlite`(+`-wal`/`-shm`), `raw/{company,list,fnlttSinglAcntAll,majorstock,elestock}/...`, `parquet/{financials,disclosures}/year=.../`, `logs/`.

---

## Risk assessment

- **데이터 민감도**: API 키(`.env`, gitignore됨). 공시 데이터는 공개. 민감도 낮음.
- **인증 영향**: 없음(OpenDART 소비자, 신규 인증 엔드포인트 없음).
- **영속성 변경 (높음)**: SQLite 6+2 신규 테이블 + Parquet 트리. staging UPSERT/원자쓰기/Parquet 덮어쓰기가 멱등 핵심 → **Slice 1·2·7 데이터무결성 사전리뷰 필수**.
- **외부 호출**: 전부 게이트웨이(`DartClient.get`) 경유(FR-6). 테스트는 mock — 실 HTTP 0. corpCode만 ZIP이라 게이트웨이 우회(기존 함수 재사용).
- **SQLite 용량 (아키텍트 지적·미해결)**: financials_stage는 3,967사 × 16단위 × 수백 계정행 = **수천만 행** 추정. SQLite는 이론·실무상 견디나(인덱스 설계가 관건), 실제 파일 크기·UPSERT 처리량은 **실측 필요**. WAL의 >100MB 대형 트랜잭션 성능 저하 주의 → 단위 단위 commit 유지.
- **WAL synchronous=NORMAL durability**: process kill(=app crash)엔 durable하나 **power loss/OS crash 시 마지막 트랜잭션 롤백 가능**. AC-6은 process kill 시나리오라 안전 + 멱등 재처리로 흡수. 전원 손실 시 in_progress 단위 재처리(콜 1회 낭비 허용, at-least-once).
- **재무 PK 자연키 부재 (실측 확정·해소됨)**: DART 재무 행은 (sj_div, account_id)로 유일하지 않음 — 삼성 176행 중 SCE 자본변동표가 같은 계정코드를 최대 8회 반복(ord 추가해도 13개 중복, account_id 빈값은 0건이나 `-표준계정코드 미사용-` placeholder 다수). 6축 PK였다면 45행 손실. **Slice 4에서 row_idx(응답 행순번)를 PK 축으로 채택해 해소**(손실 0, 멱등 보장).
- **지분 multi-rcept_no**: corp_code당 여러 rcept_no·다중 보유자 행 → rcept_no 단일 PK 불가. Slice 1에서 복합키 또는 corp_code 단위 delete-then-insert로 해소(nit-2 갭).
- **00_fetch_corpcode DELETE 충돌**: 현재 `DELETE FROM corp` 전량 재삽입은 UC-1-A1(상폐 보존)과 충돌. **수정 제안 → 사용자 컨펌 필요**(재사용 무수정 원칙 예외).
- **raw 파일명 불일치**: PRD §1.8(`list/<cc>_<bgn>_<end>.json`) vs UC-3(`..._p<page>.json`). 페이지별 보존이 정확하므로 UC-3 채택. corpCode raw도 PRD `raw/corpCode/` vs 코드 `raw/corp_code/` 불일치 — 코드 기존값 유지.

---

## Dependencies

- **런타임(NFR-4)**: `requests`, `pandas`, `pyarrow` (표준 외 3종). KST는 표준 `datetime.timezone`(zoneinfo/tzdata 불필요). SQLite/json/os/tempfile/hashlib/argparse/logging은 표준.
- **테스트**: `pytest`(+ `tmp_path`/`monkeypatch` 내장 fixture). freezegun **불필요**(`today_call_count_kst(now=)` 주입 + api_call_log 시드로 KST 경계 검증).
- **외부 서비스**: OpenDART API(게이트웨이 경유, 테스트는 mock). 별도 DB서버·MQ·스케줄러 데몬 없음.
- **SQLite 버전**: UPSERT `ON CONFLICT DO UPDATE`는 3.24.0+(2018) 필요 — 표준 환경 충족.
- **pyarrow**: `dataset.write_dataset(existing_data_behavior='delete_matching')` 파티션 덮어쓰기 지원 버전.

---

## 슬라이스 의존성 순서 요약

```
Slice 1 (storage 토대) ─┬─ Slice 2 (원자쓰기·4단계) ─┬─ Slice 4 (financials)
                        ├─ Slice 3 (KST·log)          ├─ Slice 5 (list)
                        │                              └─ Slice 6 (company·stock)
                        └─ Slice 7 (Parquet 빌드)
Slice 1·2·3 ─ Slice 8 (corpCode·큐) ─ Slice 9 (오케스트레이터·shell)  [4·5·6·7 통합]
```
각 슬라이스는 앞 슬라이스 위에서 TDD 가능(목킹 기반, 수 분 내 검증).
