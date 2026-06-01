#!/usr/bin/env python3
"""
test_orchestrator_run.py — Slice 9(오케스트레이터 run_batch: status 분기 + graceful stop) TDD 정답지

대상(아직 미구현 → ImportError/AttributeError 로 RED 가 정상):
  batch.run_batch(con, client, raw_dir, parquet_dir, mode='full', daily_cap=19000, now=None) -> int

  02_run_batch.py 는 파일명이 숫자로 시작해 `import 02_run_batch` 가 불가능하다.
  따라서 run_batch 는 **import 가능한 모듈** scripts/batch.py 에 둔다(Slice 9 지시).
  batch.py 부재 시 import batch 가 ImportError → 모든 테스트 RED(정상).

검증 범위(PLAN.md Slice 9 done 조건 + QA TC):
  - 6.1.1 의존성 순서 큐 처리 + 큐 소진 exit 0 + company 행수 == 분모 + build_parquet 호출
  - 6.2.1 임계(daily_cap) 도달 → 다음 콜 전 graceful stop exit 0
  - 6.2.2/6.3.1 임계 stop 후 재실행(cap 리셋) → 남은 단위만 처리, 이미 done MCC=0
  - 6.2.3/8.6 임계 직전 020(DailyLimitReached) raise → catch 후 exit 0(A1 종착 동일)
  - 6.2.4 시작 시점 이미 임계 초과 → 콜 0, exit 0
  - 6.3.2/8.4/8.5 한 단위 일반 예외(_nonjson/_retry_exhausted 모사) → 그 단위 failed 후 진행
  - 6.5.1/AC-5 완료 상태 재실행 → 신규 콜 0(큐 빔), exit 0

────────────────────────────────────────────────────────────────────────────
run_batch 디스패치 계약 (test-writer → 구현자 지시)
────────────────────────────────────────────────────────────────────────────
  큐의 각 단위(Unit)는 endpoint 로 loader 를 디스패치한다:
    company            → loaders.load_company_unit(con, client, unit, raw_dir)
    list               → loaders.load_list_window(con, client, unit, raw_dir)
    fnlttSinglAcntAll  → loaders.load_financials_unit(con, client, unit, raw_dir)
    majorstock         → loaders.load_stock_unit(con, client, unit, raw_dir, 'majorstock')
    elestock           → loaders.load_stock_unit(con, client, unit, raw_dir, 'elestock')

  graceful stop 규약:
    - 매 단위 처리 전 storage.today_call_count_kst(con, now) >= daily_cap 이면 즉시 return 0.
    - loader 가 DailyLimitReached(020) raise → except 로 잡아 return 0(checkpoint in_progress 보존).
    - loader 가 그 외 일반 예외(_nonjson/_retry_exhausted 모사) raise → 그 단위만
      storage.checkpoint_failed 후 다음 단위로 진행(전체 중단 금지).
    - 큐 소진 시 storage.build_parquet(con, parquet_dir) 호출 후 return 0.

  모든 정상/graceful stop 경로는 exit code 0.

────────────────────────────────────────────────────────────────────────────
mock client (endpoint 별 응답 주입)
────────────────────────────────────────────────────────────────────────────
  conftest 의 make_mock_client 는 endpoint 무관하게 동일 응답을 준다.
  run_batch 는 5개 endpoint 를 각각 다른 loader 로 디스패치하므로,
  endpoint 별로 status/rows 를 다르게 줄 수 있는 로컬 mock(_EndpointMockClient)을 둔다.
  - financials → 000 + 재무 long rows, company → 000 + flat row, list → 000 + 1page,
    지분 → 000 + rows.
  - 특정 호출 횟수 후 DailyLimitReached raise 옵션(raise_after).
  - 특정 endpoint 에서 일반 예외 raise 옵션(raise_on_endpoint).

테스트는 daily_cap·now 를 주입해 결정적이다(시스템 시계 비의존).
raw_dir/parquet_dir 는 tmp_path. 모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.
"""
import importlib
from datetime import datetime, timedelta, timezone

import pytest

# storage/loaders 는 conftest.py 가 sys.path 에 추가한 scripts/ 에서 import.
import storage
from dart_client import DailyLimitReached


# ===========================================================================
# 헬퍼 — run_batch 위치 해소(batch.py 부재 시 RED 명시)
# ===========================================================================
def _resolve_run_batch():
    """
    run_batch 함수를 찾는다(import 가능 모듈만 — 02_run_batch.py 는 숫자 시작이라 불가).
      1순위: batch.run_batch (Slice 9 권장 위치)
      2순위: orchestrator.run_batch / run_batch.run_batch (별칭 모듈)
    어디에도 없으면 None → 해당 테스트 RED(미구현 정상).
    """
    for mod_name in ("batch", "orchestrator", "run_batch"):
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        fn = getattr(mod, "run_batch", None)
        if fn is not None:
            return fn
    return None


def _run_batch(con, client, raw_dir, parquet_dir, **kwargs):
    """run_batch 를 호출한다(미구현이면 pytest.fail 로 RED 명시)."""
    fn = _resolve_run_batch()
    if fn is None:
        pytest.fail(
            "run_batch 미구현(RED 정상): import 가능한 scripts/batch.py 에 "
            "run_batch(con, client, raw_dir, parquet_dir, mode, daily_cap, now) 를 추가하라."
        )
    return fn(con, client, raw_dir, parquet_dir, **kwargs)


# 테스트 측 KST(=UTC+9). storage.KST 와 같은 값이지만 의도적으로 독립 정의(구현 의존 회피).
TEST_KST = timezone(timedelta(hours=9))
FIXED_NOW = datetime(2026, 5, 31, 12, 0, 0, tzinfo=TEST_KST)  # 결정적 기준 시각(KST 정오)
NEXT_DAY = FIXED_NOW + timedelta(days=1)                       # cap 리셋 검증용(다음날 정오)

# FX-corp 의 상장 분모 3사(비상장 00999999 제외).
LISTED_CORPS = ("00126380", "00369657", "01170962")


# ---------------------------------------------------------------------------
# endpoint 별 응답 mock — DartClient.get(endpoint, **params) 를 흉내낸다.
# ---------------------------------------------------------------------------
def _flat_company_row(corp_code):
    """company flat 응답의 단일 row(게이트웨이가 status/message 제외 후 반환하는 형태)."""
    return {
        "corp_code": corp_code,
        "corp_name": f"회사{corp_code}",
        "corp_name_eng": "",
        "stock_name": "",
        "stock_code": "",
        "ceo_nm": "",
        "corp_cls": "Y",
        "jurir_no": "",
        "bizr_no": "",
        "adres": "",
        "hm_url": "",
        "ir_url": "",
        "phn_no": "",
        "fax_no": "",
        "induty_code": "",
        "est_dt": "",
        "acc_mt": "12",
    }


def _list_row(corp_code, rcept_no):
    """공시목록 list 응답 row(9필드)."""
    return {
        "corp_code": corp_code,
        "corp_name": f"회사{corp_code}",
        "stock_code": "",
        "corp_cls": "Y",
        "report_nm": "사업보고서",
        "rcept_no": rcept_no,
        "flr_nm": f"회사{corp_code}",
        "rcept_dt": "20240315",
        "rm": "",
    }


def _financials_row(corp_code):
    """재무 long 응답 row(게이트웨이 rows 동형 — fs_div 미포함, parse 가 채움)."""
    return {
        "rcept_no": "20240315000001",
        "sj_div": "BS",
        "sj_nm": "재무상태표",
        "account_id": "ifrs-full_Assets",
        "account_nm": "자산총계",
        "account_detail": "-",
        "thstrm_nm": "당기",
        "thstrm_amount": "1000",
        "frmtrm_nm": "전기",
        "frmtrm_amount": "900",
        "bfefrmtrm_nm": "전전기",
        "bfefrmtrm_amount": "800",
        "ord": "1",
        "currency": "KRW",
    }


def _stock_row(corp_code, rcept_no):
    """지분(majorstock/elestock 공통 모사) 응답 row."""
    return {
        "corp_code": corp_code,
        "rcept_no": rcept_no,
        "rcept_dt": "20240604",
        "corp_name": f"회사{corp_code}",
        "repror": "보고자",
    }


def _gateway_response(endpoint, status, rows, message=""):
    """DartClient.get() 반환 dict 형태를 흉내낸다(dart_client.py:get 반환 키셋 동일)."""
    import json

    fields = sorted(rows[0].keys()) if rows else []
    body = {"status": status, "message": message, "list": rows}
    return {
        "endpoint": endpoint,
        "status": status,
        "message": message,
        "json": body,
        "rows": rows,
        "row_count": len(rows),
        "fields": fields,
        "bytes": len(json.dumps(body, ensure_ascii=False).encode("utf-8")),
        "elapsed_ms": 1,
        "http_status": 200,
    }


class _EndpointMockClient:
    """
    endpoint 별 status/rows 를 다르게 주는 mock DartClient.

    기본: 모든 endpoint status=000 + 그 endpoint 형태의 rows 1건.
    옵션:
      - raise_after(int)        : N번째 get 호출(1-base)부터 DailyLimitReached raise(020 경로).
      - raise_on_endpoint(str)  : 해당 endpoint 호출 시 일반 예외(RuntimeError) raise(_nonjson/_retry_exhausted 모사).
      - status_for(dict)        : {endpoint: status} 로 특정 endpoint 응답 status 덮어쓰기(예: 013 skipped).

    get 호출마다 (endpoint, params) 를 calls 에 기록 → MCC = len(client.calls).
    """

    def __init__(self, raise_after=None, raise_on_endpoint=None, status_for=None):
        self.raise_after = raise_after
        self.raise_on_endpoint = raise_on_endpoint
        self.status_for = status_for or {}
        self.calls = []  # [(endpoint, params), ...]

    def get(self, endpoint, **params):
        # 호출 기록(MCC·params·순서 검증용). 실제 HTTP 는 발생하지 않는다.
        self.calls.append((endpoint, params))

        # 020: N번째 호출부터 일일 한도 예외(graceful stop 경로).
        if self.raise_after is not None and len(self.calls) >= self.raise_after:
            raise DailyLimitReached(f"{endpoint}: daily limit (mock)")

        # 일반 예외: 특정 endpoint 에서 변환 불가/소진 모사(failed 경로).
        if self.raise_on_endpoint is not None and endpoint == self.raise_on_endpoint:
            raise RuntimeError(f"{endpoint}: nonjson/retry_exhausted (mock)")

        status = self.status_for.get(endpoint, "000")
        corp_code = params.get("corp_code", "")

        if endpoint == "company":
            rows = [_flat_company_row(corp_code)] if status == "000" else []
        elif endpoint == "list":
            page_no = params.get("page_no", 1)
            rows = [_list_row(corp_code, f"{corp_code}{page_no:02d}001")] if status == "000" else []
        elif endpoint == "fnlttSinglAcntAll":
            rows = [_financials_row(corp_code)] if status == "000" else []
        else:  # majorstock / elestock
            rows = [_stock_row(corp_code, f"{corp_code}-{endpoint}")] if status == "000" else []

        resp = _gateway_response(endpoint, status, rows)
        if endpoint == "list":
            # loaders.load_list_window 는 resp["json"]["total_page"] 로 페이지 종료 판정.
            resp["json"]["total_page"] = 1
        return resp


@pytest.fixture
def raw_dir(tmp_path):
    """raw 산출 디렉토리(tmp)."""
    return tmp_path / "raw"


@pytest.fixture
def parquet_dir(tmp_path):
    """Parquet 산출 디렉토리(tmp)."""
    return tmp_path / "parquet"


# ---------------------------------------------------------------------------
# 검증 헬퍼
# ---------------------------------------------------------------------------
def _company_count(con):
    return con.execute("SELECT COUNT(*) FROM company").fetchone()[0]


def _listed_count(con):
    return con.execute("SELECT COUNT(*) FROM corp WHERE is_listed=1").fetchone()[0]


def _checkpoint_status_map(con):
    """{(endpoint, corp_code): status} — graceful stop/failed 검증용(축약키)."""
    rows = con.execute(
        "SELECT endpoint, corp_code, status FROM job_checkpoint"
    ).fetchall()
    return {(r[0], r[1]): r[2] for r in rows}


def _status_count(con, status):
    return con.execute(
        "SELECT COUNT(*) FROM job_checkpoint WHERE status=?", (status,)
    ).fetchone()[0]


def _call_endpoints(client):
    """client.calls 의 endpoint 시퀀스(순서 보존)."""
    return [ep for (ep, _params) in client.calls]


# ===========================================================================
# 1. test_run_full_completes (TC 6.1.1) — 큐 소진·완전성·빌드 트리거
# ===========================================================================
def test_run_full_completes(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.1.1 — FX-corp 분모 + 모든 단위 mock 000 → 큐 소진, exit 0.
      company 행수 == 상장 분모(3), build_parquet 호출(parquet 디렉토리 생성).
    """
    # Arrange: 상장 3사 분모 + 모든 endpoint 000 응답 mock
    client = _EndpointMockClient()

    # Act: full 1회 실행(높은 cap 으로 graceful stop 비유발, 결정적 now)
    rc = _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=FIXED_NOW,
    )

    # Assert: 정상 완료 exit 0 + company 행수 == 분모(3) + Parquet 산출 생성
    assert rc == 0
    assert _company_count(fx_corp) == _listed_count(fx_corp) == len(LISTED_CORPS)
    assert parquet_dir.exists(), "큐 소진 시 build_parquet 가 호출돼 parquet 디렉토리가 생성돼야 한다"


def test_run_full_dispatches_all_five_endpoints(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.1.1 보강 — run_batch 디스패치가 5개 endpoint 를 모두 커버한다:
      company / list / fnlttSinglAcntAll / majorstock / elestock 모두 1회 이상 호출.
    """
    # Arrange
    client = _EndpointMockClient()

    # Act
    _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=FIXED_NOW,
    )

    # Assert: 호출된 endpoint 집합이 5종을 모두 포함
    called = set(_call_endpoints(client))
    for ep in ("company", "list", "fnlttSinglAcntAll", "majorstock", "elestock"):
        assert ep in called, f"디스패치 누락: {ep} endpoint 가 한 번도 호출되지 않았다"


# ===========================================================================
# 2. test_dependency_order (TC 6.1.1) — 의존성 순서(company → financials)
# ===========================================================================
def test_dependency_order(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.1.1 — 같은 corp 에서 company 가 financials 보다 먼저 처리된다.
      client.calls 순서로 검증(첫 company 호출 인덱스 < 첫 fnlttSinglAcntAll 호출 인덱스).
    """
    # Arrange: 상장사 1곳만 남겨 corp 간 호출이 뒤섞이지 않게(corp별 순서 검증을 결정적으로).
    fx_corp.execute("DELETE FROM corp WHERE corp_code != ?", ("00126380",))
    fx_corp.commit()
    client = _EndpointMockClient()

    # Act
    _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=FIXED_NOW,
    )

    # Assert: company 가 financials 보다 먼저 호출됨(의존성 순서)
    seq = _call_endpoints(client)
    i_company = seq.index("company")
    i_financials = seq.index("fnlttSinglAcntAll")
    assert i_company < i_financials, (
        f"company({i_company}) 가 financials({i_financials}) 보다 먼저 처리돼야 한다"
    )


# ===========================================================================
# 3. test_graceful_stop_at_cap (TC 6.2.1) — 임계 도달 → 다음 콜 전 exit 0
# ===========================================================================
def test_graceful_stop_at_cap(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.2.1 — daily_cap=2, 모든 응답 000 → 콜 2회 후 다음 단위 전 exit 0.
      처리 안 된 단위는 done 이 아니라 큐에 남는다(재실행 이어받기 가능).
    """
    # Arrange: cap=2 로 두 콜만 허용
    client = _EndpointMockClient()

    # Act: graceful stop 유발
    rc = _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=2, now=FIXED_NOW,
    )

    # Assert: exit 0 + 정확히 2콜에서 멈춤(다음 단위 처리 전 중단)
    assert rc == 0
    assert len(client.calls) == 2, (
        f"cap=2 도달 시 다음 콜 전 멈춰야 한다(got {len(client.calls)}콜)"
    )
    # 큐 전체가 done 은 아님 — 남은 미완료 단위가 존재(이어받기 여지)
    total_units = len(storage.build_queue(fx_corp, "full"))
    assert _status_count(fx_corp, "done") < total_units, (
        "graceful stop 후엔 일부 단위가 미완료(큐에 남아) 있어야 한다"
    )


# ===========================================================================
# 4. test_resume_after_stop (TC 6.2.2 / 6.3.1) — cap 리셋 후 재개, 이미 done 재호출 0
# ===========================================================================
def test_resume_after_stop(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.2.2 / 6.3.1 — 1차 cap 으로 일부만 처리 → 2차 실행(다음날 now, cap 리셋)
      → 남은 단위만 처리하고 이미 done 단위는 재호출 0(MCC 절감).
    """
    # Arrange & Act(1차): cap=2 graceful stop. 같은 client 를 재사용해 누적 콜수 추적.
    client = _EndpointMockClient()
    _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=2, now=FIXED_NOW,
    )
    calls_after_first = len(client.calls)
    done_after_first = _status_count(fx_corp, "done")
    # 다음날: KST 당일 카운트가 0으로 리셋되도록 시각만 다음날로(api_call_log 의 called_at 은
    # storage._now_kst_iso() 가 실시각으로 찍지만, today_call_count_kst(now=NEXT_DAY) 로
    # 판정하면 1차 콜(오늘)이 NEXT_DAY 기준 '어제'로 분류돼 잔여 예산이 회복된다).

    # Act(2차): 다음날 now + 넉넉한 cap → 남은 단위 완주
    rc2 = _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=NEXT_DAY,
    )

    # Assert: 2차 정상 완료(exit 0) + done 단위 증가(이어받음) + company 분모 충족
    assert rc2 == 0
    assert _status_count(fx_corp, "done") > done_after_first, (
        "2차 실행은 1차에서 멈춘 지점부터 남은 단위를 이어받아야 한다"
    )
    assert _company_count(fx_corp) == len(LISTED_CORPS)
    # 1차에서 done 된 단위는 2차에서 재호출되지 않음 → 2차 신규 콜 수가 1차보다 적게(혹은 큐 기반) 누적.
    calls_after_second = len(client.calls)
    assert calls_after_second > calls_after_first, "2차에서 남은 단위가 실제 처리돼야 한다"


def test_resume_done_units_not_recalled(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.3.1 — 완료 단위는 재실행에서 재호출되지 않는다(이미 done 인 단위의 endpoint 는
      2차 콜 시퀀스에 다시 등장하지 않아야 한다).
    """
    # Arrange: 상장사 1곳으로 한정해 단위·순서를 결정적으로.
    fx_corp.execute("DELETE FROM corp WHERE corp_code != ?", ("00369657",))
    fx_corp.commit()

    # Act(1차): cap=1 → company 1콜만 done 후 stop.
    client1 = _EndpointMockClient()
    _run_batch(
        fx_corp, client1, raw_dir, parquet_dir,
        mode="full", daily_cap=1, now=FIXED_NOW,
    )
    first_calls = _call_endpoints(client1)

    # Act(2차): 새 client + 다음날 cap 리셋 → 남은 단위만.
    client2 = _EndpointMockClient()
    _run_batch(
        fx_corp, client2, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=NEXT_DAY,
    )
    second_calls = _call_endpoints(client2)

    # Assert: 1차에서 company 가 done 됐다면 2차 콜 시퀀스엔 company 가 없다(재호출 0).
    assert "company" in first_calls, "1차에서 company 단위가 먼저 처리돼야 한다"
    assert ("company", "00369657") in _checkpoint_status_map(fx_corp).keys()
    assert _checkpoint_status_map(fx_corp)[("company", "00369657")] == "done"
    assert "company" not in second_calls, (
        "이미 done 인 company 단위는 2차 실행에서 재호출되면 안 된다(MCC=0)"
    )


# ===========================================================================
# 5. test_daily_limit_exception_graceful (TC 6.2.3 / 8.6) — 020 raise → catch → exit 0
# ===========================================================================
def test_daily_limit_exception_graceful(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.2.3 / 8.6 — loader 가 DailyLimitReached(020) raise → run_batch 가 catch 후 exit 0.
      (임계 도달 graceful stop 과 종착 동일: A1 == A2). in_progress 단위 보존.
    """
    # Arrange: 3번째 get 호출에서 020 발생(앞 2단위는 정상 처리, 3번째에서 한도).
    client = _EndpointMockClient(raise_after=3)

    # Act: 020 예외 경로 graceful stop
    rc = _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=FIXED_NOW,
    )

    # Assert: 예외를 잡아 exit 0(비정상 종료 아님) + 020 시점 단위는 in_progress 로 보존됨.
    assert rc == 0, "DailyLimitReached 는 catch 되어 graceful stop(exit 0)으로 종착해야 한다"
    # 020 으로 중단된 단위(3번째 호출)는 done/failed 가 아니라 in_progress 로 남아야 한다
    # (다음 실행에서 raw 존재 시 재호출 없이 reprocess, 부재 시 재호출 — write-ahead 복구).
    assert _status_count(fx_corp, "in_progress") >= 1, (
        "020 으로 중단된 단위는 in_progress 로 보존되어 다음 실행에서 재처리돼야 한다"
    )
    # 020 은 예외라 전체 큐를 done 으로 만들지 않는다(graceful stop).
    total_units = len(storage.build_queue(fx_corp, "full"))
    assert _status_count(fx_corp, "done") < total_units


# ===========================================================================
# 6. test_already_over_cap_exit0 (TC 6.2.4) — 시작 시점 이미 임계 초과 → 콜 0
# ===========================================================================
def test_already_over_cap_exit0(fx_corp, raw_dir, parquet_dir, seed_api_calls):
    """
    TC 6.2.4 / UC-6-EC3 — 시작 시점에 이미 today_call_count_kst >= cap 이면
      콜 0회로 즉시 exit 0(불필요 호출 방지). MCC=0.
    """
    # Arrange: 오늘(FIXED_NOW 기준 KST) 콜을 cap 만큼 미리 시드(api_call_log 직접 주입).
    today_iso = FIXED_NOW.replace(hour=9).isoformat()  # 오늘 KST 09:00 → 당일로 분류
    seed_api_calls([today_iso, today_iso])  # 2건 → cap=2 충족
    client = _EndpointMockClient()

    # Act: 시작 예산 0
    rc = _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=2, now=FIXED_NOW,
    )

    # Assert: 콜 0회 + exit 0(즉시 종료)
    assert rc == 0
    assert len(client.calls) == 0, (
        f"시작 시점 이미 임계 초과면 콜 0이어야 한다(got {len(client.calls)}콜)"
    )
    # company 등 staging 도 적재 안 됨(아무 단위도 처리 안 함).
    assert _company_count(fx_corp) == 0


# ===========================================================================
# 7. test_failed_status_continues (TC 6.3.2 / 8.4 / 8.5) — 일반 예외 → failed 후 진행
# ===========================================================================
def test_failed_status_continues(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.3.2 / 8.4 / 8.5 — 한 단위 loader 가 일반 예외(_nonjson/_retry_exhausted 모사) raise
      → 그 단위 failed 기록 후 다음 단위 진행(전체 중단 금지). 단 DailyLimitReached 는 예외(graceful stop).
    """
    # Arrange: list endpoint 호출 시 일반 예외(변환 불가/소진 모사). company/재무/지분은 정상.
    client = _EndpointMockClient(raise_on_endpoint="list")

    # Act
    rc = _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=FIXED_NOW,
    )

    # Assert: 일반 예외는 graceful stop 이 아니라 해당 단위 failed 후 계속 → 최종 exit 0.
    assert rc == 0, "일반 예외는 graceful stop 이 아니라 단위 failed 후 진행이어야 한다"
    # list 단위는 failed 로 기록(부록 A: _retry_exhausted/_nonjson → failed)
    assert _status_count(fx_corp, "failed") >= 1, (
        "예외 발생 단위는 failed 로 기록돼야 한다(부록 A dict status 경로)"
    )
    # 전체 중단이 아니므로 company(예외 무관 endpoint)는 정상 done → 분모만큼 적재.
    assert _company_count(fx_corp) == len(LISTED_CORPS), (
        "한 단위 실패가 다른 단위(company) 처리를 막으면 안 된다(부분 실패 진행)"
    )
    # in_progress 잔존 금지(8.7 회귀): 예외 단위는 in_progress 가 아니라 failed 로 종결.
    assert _status_count(fx_corp, "in_progress") == 0, (
        "일반 예외 단위가 in_progress 로 방치되면 안 된다(failed 로 종결 — 8.7 회귀 방지)"
    )


def test_failed_unit_does_not_stop_batch(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.3.2 보강 — list 단위 실패가 그 corp 의 후속 단위(재무·지분) 처리를 막지 않는다.
      list 가 의존성 순서상 financials 보다 앞이지만, 실패 후에도 financials 단위가 호출돼야 한다.
    """
    # Arrange
    client = _EndpointMockClient(raise_on_endpoint="list")

    # Act
    _run_batch(
        fx_corp, client, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=FIXED_NOW,
    )

    # Assert: list 실패 이후에도 financials/지분 단위가 호출됨(다음 단위 진행)
    called = set(_call_endpoints(client))
    assert "fnlttSinglAcntAll" in called, "list 실패 후에도 재무 단위는 처리돼야 한다"
    assert "majorstock" in called, "list 실패 후에도 지분 단위는 처리돼야 한다"


# ===========================================================================
# 8. test_full_rerun_mcc0 (TC 6.5.1 / AC-5) — 완료 상태 재실행 → 신규 콜 0
# ===========================================================================
def test_full_rerun_mcc0(fx_corp, raw_dir, parquet_dir):
    """
    TC 6.5.1 / AC-5 — 완료 상태에서 full 재실행 → 모든 단위 done 이라 큐 빔 → 신규 콜 0, exit 0.
    """
    # Arrange: 1차 full 완주(모든 단위 done/skipped)
    client1 = _EndpointMockClient()
    _run_batch(
        fx_corp, client1, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=FIXED_NOW,
    )
    company_after_first = _company_count(fx_corp)
    # 1차 완주 후 큐가 비어야 한다(전 단위 done/skipped).
    assert len(storage.build_queue(fx_corp, "full")) == 0, "1차 완주 후 큐가 비어야 한다"

    # Act: 2차 재실행(다음날, 새 client) — 큐가 비어 신규 콜이 없어야 함
    client2 = _EndpointMockClient()
    rc2 = _run_batch(
        fx_corp, client2, raw_dir, parquet_dir,
        mode="full", daily_cap=1_000_000, now=NEXT_DAY,
    )

    # Assert: 신규 API 콜 0(MCC=0) + exit 0 + staging(company) 행 수 불변
    assert rc2 == 0
    assert len(client2.calls) == 0, (
        f"완료 상태 재실행은 신규 콜 0(MCC=0)이어야 한다(got {len(client2.calls)}콜)"
    )
    assert _company_count(fx_corp) == company_after_first, (
        "재실행 후 staging(company) 행 수는 불변이어야 한다(AC-5 멱등)"
    )
