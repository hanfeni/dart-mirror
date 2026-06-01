# Test Cases: 본 배치 적재기 (Full Batch Loader)

> Based on [PRD](../PRD.md) and [Use Cases](../use-cases/full-batch-loader_use_cases.md)
>
> 이 문서는 슬라이스별 TDD의 **정답지(test oracle)** 다. 실 API를 대량 호출할 수 없으므로
> `DartClient.get()` 을 목킹해 `status`/`rows` 를 주입하는 것이 테스트의 중심이다.
> 각 TC는 **전제(주입 mock status/fixture) → 실행 스텝 → 기대 결과(검증 포인트)** 로 구성한다.
>
> 검증 포인트 표기 약어:
> - **MCC** = `DartClient.get()` mock call count (호출 횟수, resume·복구 검증의 핵심)
> - **CP** = `job_checkpoint` 행 status (단위 7축 자연키별)
> - **ACL** = `api_call_log` 행 수/증가분
> - **stage** = `financials_stage` / `disclosure_meta` / `company` staging 행 수
> - **exit** = 프로세스 종료 코드

---

## 테스트 픽스처 (공통 전제)

| 픽스처 ID | 내용 | 용도 |
|---|---|---|
| FX-corp | `corp` 테이블: 상장사 3건 시드 — 삼성전자(00126380), 리노공업(00369657), GRT(foreign, stock_code=900290) + 비상장 1건 | 분모 순회 |
| FX-company-flat | `company` flat 응답 dict(17필드, `list` 키 없음, status=000) | UC-2 |
| FX-samsung-cfs | `fnlttSinglAcntAll` CFS rows(계정 long, status=000) | UC-4 CFS 존재 |
| FX-samsung-ofs | 삼성 OFS status=013, rows=[] | UC-4 OFS 없음(예시) |
| FX-rino-cfs | 리노 CFS status=013, rows=[] | UC-4 CFS 없음(함정2) |
| FX-rino-ofs | 리노 OFS rows(계정 long, status=000) | UC-4 OFS 존재 |
| FX-elestock-big | 삼성 elestock status=000, rows 2,620건 | UC-5-EC1 대용량 |
| FX-list-multipage | list status=000, page1/page2 각 rows(rcept_no 일부 중복) | UC-3 페이지네이션 |
| FX-status-020 | `DartClient.get()` 가 `DailyLimitReached` raise | 일일 한도 |
| FX-status-021-exhausted | get() 반환 dict status=`_retry_exhausted` | 분당 소진 |
| FX-status-nonjson | get() 반환 dict status=`_nonjson` | 파싱불가 |

> mock 주입 방식: `monkeypatch`/`unittest.mock` 으로 `DartClient.get` 을 대체해 호출 시퀀스별
> dict(또는 raise) 를 반환하게 한다. 실제 HTTP 는 발생하지 않는다.

---

## 1. corpCode 마스터 적재 (UC-1)

### 1.1 Happy / Alternative
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 1.1.1 | UC-1 Primary | corpCode ZIP fixture 주입 → 적재 실행 | `corp` upsert; `stock_code` 보유 행만 `is_listed=1`; CP(corpCode,'','','','','','')=done; ACL +1 |
| 1.1.2 | UC-1 Postcond | 상장사 필터 카운트 | `COUNT(corp WHERE is_listed=1)` == fixture의 stock_code 보유 행 수(≈3,967 분모) |
| 1.1.3 | UC-1-A1 | 갱신 ZIP(신규 상장 1건 추가)으로 재적재 | 신규 corp_code 행 추가 + `is_listed=1`; 기존 행 보존; 다음 큐에 미완료 단위로 포함 |
| 1.1.4 | UC-1-A1 | 갱신 ZIP에서 기존 상장사 stock_code 사라짐 | 해당 corp_code `is_listed=0` 전환; 기존 적재 데이터/CP 보존 |

### 1.2 Error / Edge
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 1.2.1 | UC-1-E1 | 깨진 ZIP/non-ZIP 바이트 주입 | raw 원본을 `raw/corpCode/` 보존; 분모 미갱신; CP=failed; **exit != 0**(분모 없이 진행 불가) |
| 1.2.2 | UC-1-E2 | corpCode 단계에서 FX-status-020 | CP 저장 후 **exit 0**; 다음 실행이 단계1부터 재개 |
| 1.2.3 | UC-1-EC1 | stock_code=`" "`(공백)/`null` 행 포함 ZIP | 해당 행 비상장 간주, `is_listed` 미설정(필터 제외) |
| 1.2.4 | UC-1-EC2 | 외국기업(stock_code=900290) 포함 | `is_listed=1`로 상장 분모 포함 |

---

## 2. company 기업개황 적재 (UC-2)

### 2.1 Happy / Alternative
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 2.1.1 | UC-2 Primary | FX-company-flat 주입 → 1 corp 적재 | raw `raw/company/<cc>.json` 저장; flat 17필드 `company` upsert 1행; CP(company,cc,...)=done; ACL +1; MCC=1 |
| 2.1.2 | UC-2 Primary | flat 형 파싱(게이트웨이가 status/message 제외 단일 row 반환) | `company` 행의 17필드가 응답값과 일치(PROBE 함정1 검증) |
| 2.1.3 | UC-2 Postcond / AC-4 | 분모 전체 company 적재 후 카운트 | `COUNT(company)` == `COUNT(corp WHERE is_listed=1)` |
| 2.1.4 | UC-2-A1 | CP=done 단위 재실행 | **MCC=0**(API 미호출); 즉시 다음 단위 진행; company 행 불변 |

### 2.2 Error / Edge
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 2.2.1 | UC-2-E1 | get() status=013 주입 | raw 저장; CP=skipped; **재실행 시 MCC=0**(재호출 금지) |
| 2.2.2 | UC-2-E2 | get() status=`_retry_exhausted` 주입 | 해당 단위 CP=failed; 배치는 다음 단위로 진행(멈추지 않음) |
| 2.2.3 | UC-2-E3 | FX-status-020 주입 | 현재까지 CP 저장; **exit 0**; 다음 실행 이어받음 |
| 2.2.4 | UC-2-E4 | raw 저장됐으나 파싱/upsert 강제 실패 | CP=failed; raw 디스크 존재; **재실행 시 MCC=0** + raw에서 reprocess → done |
| 2.2.5 | UC-2-EC1 | 일부 필드 누락 flat 응답 | NULL 허용 저장(17필드 스키마 고정, 빈 값 NULL) |
| 2.2.6 | UC-2-EC2 | status만 있고 payload 빈 응답(row=0) | 013과 동일하게 CP=skipped |

---

## 3. 공시목록(list) 적재 — 날짜창 분할 (UC-3)

### 3.1 Happy / Pagination
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 3.1.1 | UC-3 Primary | 단일 날짜창 list status=000 주입 | 창 착수 시 CP=in_progress + raw_path write-ahead; 페이지 raw 원자 저장; `disclosure_meta` UPSERT; CP(list,cc,'','','',bgn,end)=done |
| 3.1.2 | UC-3 Primary | 날짜창 단위 키 확인 | CP 7축에서 `bsns_year/reprt_code/fs_div`=`''`, `bgn_de/end_de` 채워짐(한 날짜창=한 단위) |
| 3.1.3 | UC-3-A2 / FR-1 | FX-list-multipage(2페이지) 주입 | page1·page2 모두 호출(MCC=2); 두 페이지 동일 7축 단위; **마지막 페이지까지 UPSERT 후에만** CP=done |
| 3.1.4 | UC-3 Postcond | rcept_no 중복 포함 멀티페이지 재처리 | `disclosure_meta` PK=rcept_no UPSERT로 중복 흡수; 행 중복 0 |
| 3.1.5 | UC-3-A1 | 전체 날짜범위 모드(corp 단위 아님) | 전 기간을 날짜창 슬라이스로 순회; 각 창 독립 단위로 done |

### 3.2 부분 완료(핵심: list 한 날짜창=한 단위)
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 3.2.1 | FR-1 / UC-3-A2 | page1 성공 후 page2 직전 크래시(get() 2번째 호출에서 중단) | 그 창 CP=**in_progress 유지**, **done 기록 안 됨**; 다음 실행에서 재처리 대상 |
| 3.2.2 | UC-3-EC1 | 인접 창 경계(`[bgn,end)` 반열림 또는 경계 중복) 주입 | 누락 0·중복 0; 경계일 공시는 rcept_no PK로 중복 제거 |

### 3.3 Error / Edge
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 3.3.1 | UC-3-E1 | 창에 공시 없음 status=013 | raw 저장; CP=skipped; 재호출 안 함 |
| 3.3.2 | UC-3-E2 | FX-status-020 | CP 저장 후 exit 0 |
| 3.3.3 | UC-3-E3 | status=`_retry_exhausted` | 해당 창 CP=failed |
| 3.3.4 | UC-3-E4 | raw 저장 후 `disclosure_meta` UPSERT 강제 실패 | 페이지 raw 디스크 존재; CP done 전이 안 됨; 재실행 시 raw reprocess(**MCC=0**) → UPSERT |
| 3.3.5 | UC-3-EC2 | 대형사 다량 공시(페이지 다수) | 페이지 콜 증가; 일일 한도 소비 가속을 FR-2가 흡수(임계 도달 시 exit 0) |
| 3.3.6 | UC-3-EC3 | 상장 이전 날짜창 status=013 | CP=skipped; 재호출 금지 |

---

## 4. 재무제표(fnlttSinglAcntAll) 적재 — SQLite staging (UC-4)

### 4.1 Happy / CFS·OFS 분기 (AC-3 핵심)
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 4.1.1 | UC-4 Primary | 단위(year×reprt×fs_div) FX-samsung-cfs 주입 | in_progress→raw 원자 저장→`financials_stage` UPSERT(PK 6축)→CP=done; ACL +1; MCC=1 |
| 4.1.2 | UC-4 Primary / AC-3 | 삼성(00126380) CFS 적재 | `financials_stage` 에서 corp=삼성 `fs_div=CFS` 행 수 > 0 |
| 4.1.3 | UC-4-A1 / FR-3 | 같은 (year,reprt)에 CFS·OFS 각각 독립 호출 | 두 단위 별개 CP; 한쪽 013이어도 다른 쪽 적재됨 |
| 4.1.4 | UC-4-A1 / AC-3 | 리노(00369657): FX-rino-cfs(013)+FX-rino-ofs(000) | `financials_stage` 리노 **CFS 행=0(skipped), OFS 행>0** |
| 4.1.5 | UC-4 Postcond | CFS·OFS 매트릭스 전개(연도2×보고서4×fs2≈16) | 16 단위가 CP에 done/skipped로 종결; ACL == 실제 호출 단위 수 |

### 4.2 멱등 (AC-5)
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 4.2.1 | UC-4 Postcond / AC-5 | 같은 재무 단위 raw 2회 reprocess | `financials_stage` PK 6축 UPSERT로 행 수 불변(중복 0) |
| 4.2.2 | UC-4-EC2 | 대용량 응답(수백 계정행) | 일괄 UPSERT; 스키마 안 깨짐(기업별 계정 집합 달라도 PK 6축 흡수) |

### 4.3 Error / Edge
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 4.3.1 | UC-4-E1 | status=013 단위 주입 | raw 저장; CP=skipped; **재실행 MCC=0**(콜 낭비 방지) |
| 4.3.2 | UC-4-E1 | 리노 CFS 8콜 전부 013 | 8단위 모두 skipped; 재실행 시 재호출 0 |
| 4.3.3 | UC-4-E2 | 16콜 매트릭스 중간(예 7번째)에서 FX-status-020 | 직전까지 done 단위 보존; CP 저장 후 exit 0; 다음 실행이 미완료 단위만 이어받음 |
| 4.3.4 | UC-4-E3 | status=`_retry_exhausted` | 해당 단위 CP=failed |
| 4.3.5 | UC-4-E4 | raw 저장 후 `financials_stage` UPSERT 강제 실패 | raw 디스크 존재; CP done 전이 안 됨; 재실행 raw reprocess(**MCC=0**) |
| 4.3.6 | UC-4-EC1 | CFS·OFS 16단위 전부 013 | 전부 skipped; corp의 `financials_stage` 행=0(정상); 재실행 재호출 0 |
| 4.3.7 | UC-4-EC3 / FR-7 | 신규 (year,reprt) 단위만 큐잉(증분) | 신규 단위만 호출; 기존 done 단위 MCC=0 |
| 4.3.8 | UC-4-EC4 | 분기 보고서 일부만 013 | 제출분 done, 미제출 skipped(부분 적재 정상) |

---

## 5. 지분(majorstock / elestock) 적재 (UC-5)

### 5.1 Happy / Alternative
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 5.1.1 | UC-5 Primary | majorstock+elestock status=000 주입 | 각 raw 저장 후 적재; CP 2단위(majorstock/elestock, cc, ...)=done; ACL +2; MCC=2 |
| 5.1.2 | UC-5-A1 | elestock 실패, majorstock 성공 | majorstock done, elestock failed(독립 단위, 상호 무영향) |

### 5.2 대용량 (UC-5-EC1)
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 5.2.1 | UC-5-EC1 | FX-elestock-big(삼성 2,620행) 주입 | 한 콜로 2,620행 **일괄 write**(행 단위 insert 금지); staging 행 수=2,620; 단일 PC 메모리 내 처리 |

### 5.3 Error / Edge
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 5.3.1 | UC-5-E1 | status=013 | raw 저장; CP=skipped; 재호출 안 함 |
| 5.3.2 | UC-5-E2 | FX-status-020 | CP 저장 후 exit 0 |
| 5.3.3 | UC-5-E3 | status=`_retry_exhausted` | CP=failed |
| 5.3.4 | UC-5-E4 | raw 저장 후 정규화 실패 | raw reprocess(MCC=0), 재호출 없음 |
| 5.3.5 | UC-5-EC2 | majorstock done / elestock failed 혼재 후 재실행 | elestock만 재시도(MCC=1), majorstock MCC=0 |

---

## 6. 전체 오케스트레이션 (UC-6) — resume·graceful stop·crash 복구

### 6.1 Happy / 큐 생성
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 6.1.1 | UC-6 Primary | FX-corp 분모 + 모든 단위 mock 000 → full 1회 실행 | 의존성 순서(corpCode→company→list→재무→지분)로 큐 처리; 큐 소진 시 exit 0 |
| 6.1.2 | UC-6 Primary | 큐 생성 시 done/skipped 단위 제외 | done/skipped는 큐 미포함; in_progress/failed/미존재만 큐 포함 |
| 6.1.3 | UC-6 Postcond / AC-4 | 전체 완료 후 완전성 | `COUNT(company)` == 상장 분모; 각 corp 재무/공시/지분 done|skipped |

### 6.2 graceful stop (AC-2)
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 6.2.1 | UC-6-A1 / FR-2 | `today_call_count_kst()` 가 임계(19,000) 도달 주입 | 다음 콜 전 중단; CP 보존; **exit 0**(큐는 디스크 CP로 암묵 보존) |
| 6.2.2 | UC-6-A1 / AC-2 | 임계 stop 후 재실행 | 마지막 done 이후부터 재개; 이미 done 단위 MCC=0 |
| 6.2.3 | UC-6-A2 | 임계 직전 get()이 FX-status-020 raise | 배치가 `DailyLimitReached` catch → CP 저장 → exit 0(A1과 종착 동일) |
| 6.2.4 | UC-6-EC3 | 시작 시점에 이미 임계 초과(`today_call_count_kst`>=임계) | **콜 0회**로 즉시 exit 0(불필요 호출 방지); MCC=0 |

### 6.3 resume / 부분 실패 (AC-1)
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 6.3.1 | UC-6-E1 / AC-1 | 일부 done 상태에서 kill 후 재실행(crash 윈도우 없음) | done/skipped 건너뜀; **ACL 증가분 == 남은 미완료 단위 수**(정확 등식) |
| 6.3.2 | UC-6-E2 | 특정 corp 일부 단위 failed | 배치 멈추지 않고 다음 단위 진행; 재실행 시 failed만 재시도(done/skipped 제외) |
| 6.3.3 | UC-6-E3 | corpCode 미적재 상태에서 단계2~5 실행 | 분모 없음 감지 → 단계1 선행 또는 종료(후속 단계 분모 의존) |

### 6.4 원자성·crash 윈도우 복구 (AC-6, UC-6-E4) — 핵심
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 6.4.1 | UC-6-E4 / AC-6 | 단위 4단계 순서 검증(write-ahead intent) | 1)CP=in_progress+raw_path commit → 2)`os.replace` 원자 raw → 3)staging UPSERT → 4)CP=done commit 순서 보장 |
| 6.4.2 | UC-6-E4 / AC-6 | in_progress + **raw_path 존재** 단위 재실행 | **API 재호출 없음(MCC=0)**; raw에서 reprocess(2~4단계만) → done; staging 행 수 = 정상 완료 시와 동일 |
| 6.4.3 | UC-6-E4 | in_progress + **raw 파일 없음**(1단계 직후 사망) 재실행 | API 재호출(MCC=1); 1단계부터 재수행 → done |
| 6.4.4 | UC-6-E4 | raw 부분 쓰기 방지(`os.replace`) | tmp→최종 원자 rename; 중단 시 최종 경로에 부분 파일 없음 |
| 6.4.5 | UC-6-E4 | CP done commit 실패(SQLite 잠금) | 단위 in_progress/failed 잔존(안전 측 실패); 다음 실행 재처리 |
| 6.4.6 | UC-6-EC6 / AC-1 | in_progress 중 사망 후 raw 없어 재호출 | 같은 단위에 콜 2회 ACL 기록; **ACL 증가분 >= 미완료 단위 수**(at-least-once 비대칭); staging UPSERT로 중복 0 |

### 6.5 멱등 (AC-5)
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 6.5.1 | UC-6-EC1 / AC-5 | 완료 상태에서 full 모드 재실행 | **신규 API 콜 0(MCC=0)**; staging(`financials_stage`/`disclosure_meta`/`company`) 행 수 불변 |
| 6.5.2 | UC-6-EC1 / AC-5 | 같은 배치 2회 실행 후 staging 행 수 비교 | 1회·2회 후 행 수 동일(중복 누적 0) |
| 6.5.3 | UC-6-EC2 | 락 없이 두 프로세스 동시 기동 | CP PK·DB PK UPSERT로 데이터 손상 0(콜 낭비 가능); `run-dart-mirror.sh` lock/kill 권장 |

### 6.6 분모 변동 / 증분
| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 6.6.1 | UC-6-EC4 / UC-1-A1 | corpCode 갱신: 신규 상장 1건 추가 | 신규 corp_code 미완료 단위로 자동 큐잉; 다음 실행에서 적재 |
| 6.6.2 | UC-6-EC4 | 상폐(is_listed=0) corp | 신규 순회 제외; 기존 적재 데이터·CP 보존 |
| 6.6.3 | UC-6-A3 / FR-7 | `--mode incremental` 실행 | 마지막 완료 날짜/연도 기준선 이후 신규 list 창·신규 (year,reprt)만 큐잉; 기존 done MCC=0 |
| 6.6.4 | UC-6-EC5 | 운영자가 대상 연도/날짜창 추가 | 새 (year,reprt,fs_div)·새 창 미완료 단위 큐잉; 기존 done 불변 |

---

## 7. KST 경계 / 한도 카운팅 (FR-2, NFR-2)

| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 7.1 | FR-2 | `called_at` 저장 포맷 검증 | ISO8601 + `+09:00` offset(예 `2026-05-31T14:30:00+09:00`) |
| 7.2 | FR-2 | `today_call_count_kst()`: 오늘 KST 00:00:00+09:00 직후 콜 1건 주입 | 카운트=1(오늘에 포함) |
| 7.3 | FR-2 | 경계 직전(어제 23:59:59+09:00) 콜 주입 | 오늘 카운트=0(어제로 분류) |
| 7.4 | FR-2 | UTC 자정 넘었으나 KST 같은 날 콜(예 KST 08:00 = UTC 23:00 전일) | KST 기준 같은 날로 정확 카운트(타임존 혼동 없음) |
| 7.5 | FR-2 / NFR-2 | 경계 계산이 `today_call_count_kst()` 단일 함수로 격리 | 오케스트레이터·진행률 조회가 동일 함수 사용(중복·불일치 없음) |
| 7.6 | NFR-2 | `api_call_log` 컬럼 완전성 | `(endpoint, params_hash, status, http_status, elapsed_ms, bytes, called_at)` 모두 기록 |
| 7.7 | NFR-2 | 진행률 조회 쿼리 | 완료/전체 단위 수, 오늘 KST 콜 수를 SQLite 쿼리로 조회 가능 |

---

## 8. status → checkpoint 결정표 검증 (부록 A)

각 status 주입 시 checkpoint 전이가 결정표와 정확히 일치하는지 단위 검증.

| # | 주입 status | Use Case | Expected (CP 전이 / 재호출) |
|---|---|---|---|
| 8.1 | `000` rows | 부록A | in_progress → **done**; 재호출 안 함 |
| 8.2 | `013` rows=[] | 부록A | in_progress → **skipped**; 재호출 **안 함** |
| 8.3 | `021` → backoff 후 000 | 부록A | 게이트웨이 내부 흡수; 최종 done(배치는 단일 dict 수신) |
| 8.4 | `_retry_exhausted`(dict) | 부록A | in_progress → **failed**(dict status 경로); 다음 실행 재시도 |
| 8.5 | `_nonjson`(dict) | 부록A | in_progress → **failed**(dict status 경로); 다음 실행 재시도 |
| 8.6 | `020`(예외 raise) | 부록A | in_progress 유지; 직전까지 CP 저장 후 **exit 0**(예외 경로) |
| 8.7 | 예외·dict 양쪽 핸들링 | 부록A | 오케스트레이터가 **020 예외 경로**와 **_retry_exhausted/_nonjson dict 경로** 모두 처리(미처리 시 in_progress 방치 회귀 테스트) |

> **회귀 방지**: 8.7은 두 경로 중 한쪽만 처리하면 미완 단위가 in_progress로 방치되어
> 다음 실행에서 콜이 재낭비되는 결함을 잡는다. 양쪽 모두 처리되는지 명시 검증.

---

## 9. Parquet 빌드 (UC-7) — staging → 산출물 재생성

| # | Use Case | Test Case | Expected Result |
|---|----------|-----------|-----------------|
| 9.1 | UC-7 Primary | staging 시드 후 빌드 실행 | `financials/year=<y>/` · `disclosures/year=<y>/` Parquet 생성; **API 콜 0**(ACL 불변); CP 불변 |
| 9.2 | UC-7 Primary | 빌드는 파티션 덮어쓰기(append 아님) | 같은 staging에서 재빌드 시 Parquet **행 수·내용 동일**(idempotent rebuild) |
| 9.3 | UC-7 Postcond / AC-5 | staging 행 수 == Parquet 산출 행 수 | 파생물 = f(staging) 결정적 일치 |
| 9.4 | UC-7-A1 | 특정 연도 파티션만 부분 재빌드 | 변경된 `year` 파티션만 덮어씀; 나머지 파티션 불변 |
| 9.5 | UC-7-E1 | Parquet write 실패(권한/디스크) | staging 무손상; 재실행 시 같은 staging에서 재생성(멱등) |
| 9.6 | UC-7-E2 | staging 일부 행 타입 불일치 | 손상 행 로그; 정책에 따라 파티션 중단/행 스킵; raw 무손상으로 재처리 가능 |
| 9.7 | UC-7-EC2 | 빈 staging(행 0) | 빈/스킵 Parquet 산출(에러 아님) |

---

## 부록 A: TC ↔ UC ↔ AC 추적 매트릭스

| TC | UC | AC | 검증 핵심 |
|---|---|---|---|
| 1.1.1~1.1.4 | UC-1, UC-1-A1 | AC-4 | 분모 확정·갱신·상폐 |
| 1.2.1~1.2.4 | UC-1-E1/E2, EC1/EC2 | — | 파싱 실패 비-0 exit, 020 exit 0, 외국기업 |
| 2.1.1~2.1.4 | UC-2, UC-2-A1 | AC-4, AC-5 | flat 적재·done 스킵 멱등 |
| 2.2.1~2.2.6 | UC-2-E1~E4, EC1/EC2 | AC-5 | 013 skipped·020 exit0·reprocess |
| 3.1.x | UC-3, UC-3-A1/A2 | AC-5 | 날짜창=단위·페이지네이션·rcept_no 멱등 |
| 3.2.1 | FR-1, UC-3-A2 | AC-1 | **부분 페이지 done 금지** |
| 3.2.2 | UC-3-EC1 | — | 날짜창 경계 누락·중복 0 |
| 3.3.x | UC-3-E1~E4, EC2/EC3 | AC-5, AC-6 | 013·020·021·raw reprocess |
| 4.1.x | UC-4, UC-4-A1 | **AC-3** | 삼성 CFS·리노 OFS 분기 |
| 4.2.x | UC-4 Postcond, EC2 | AC-5 | financials_stage UPSERT 멱등 |
| 4.3.x | UC-4-E1~E4, EC1/EC3/EC4 | AC-3, AC-5, AC-6 | 013 skipped·020 stop·reprocess·증분 |
| 5.1.x | UC-5, UC-5-A1 | — | 지분 2단위 독립 |
| 5.2.1 | UC-5-EC1 | — | **삼성 elestock 2,620행 일괄 write** |
| 5.3.x | UC-5-E1~E4, EC2 | AC-6 | 013·020·reprocess·부분 재시도 |
| 6.1.x | UC-6 Primary | AC-4 | 의존성 순서 큐·완전성 |
| 6.2.x | UC-6-A1/A2, EC3 | **AC-2** | graceful stop exit 0·재개 |
| 6.3.x | UC-6-E1~E3 | **AC-1** | resume 등식·부분 실패·분모 의존 |
| 6.4.x | UC-6-E4, EC6 | **AC-6, AC-1** | write-ahead 4단계·raw reprocess·at-least-once 비대칭 |
| 6.5.x | UC-6-EC1/EC2 | **AC-5** | full 재실행 콜 0·staging 행 불변 |
| 6.6.x | UC-6-EC4/EC5, A3, UC-1-A1 | — | 분모 변동·증분 모드 |
| 7.x | FR-2, NFR-2 | AC-2 | **KST 경계 카운팅**·관측성 |
| 8.x | 부록 A | AC-2, AC-6 | status→checkpoint 결정표·양경로 핸들링 |
| 9.x | UC-7 | AC-5 | Parquet 결정적 재빌드 |

## 부록 B: AC별 1차 검증 진입 TC

| AC | 정의 | 1차 검증 TC |
|---|---|---|
| AC-1 resume | done 재호출 안 함 / crash 윈도우 복구 | 6.3.1(등식), 6.4.6(부등식), 6.4.2 |
| AC-2 graceful stop | 임계·020 시 exit 0 후 재개 | 6.2.1, 6.2.2, 6.2.3, 7.2~7.4 |
| AC-3 CFS/OFS 분기 | 리노 OFS>0·CFS=0, 삼성 CFS>0 | 4.1.2, 4.1.4 |
| AC-4 완전성 | company 행수 == 상장 분모 | 2.1.3, 6.1.3 |
| AC-5 멱등 | 재실행 콜 0 + staging 행 불변 + Parquet 결정적 | 6.5.1, 6.5.2, 4.2.1, 9.2 |
| AC-6 crash 복구 | in_progress+raw → 재호출 없이 reprocess→done | 6.4.2, 6.4.1, 4.3.5 |

> **mock 기반 단위/통합 테스트가 중심**: 실 API 호출 없이 `DartClient.get()` 을 목킹해
> status·rows 를 주입하고, MCC(call count)·CP(checkpoint status)·stage(staging 행 수)·exit code 로
> 검증한다. resume·멱등·crash 복구는 모두 **MCC=0 또는 ACL 증가분 불변식**으로 판정한다.
