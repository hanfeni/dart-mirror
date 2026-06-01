#!/usr/bin/env python3
"""
test_loaders_stock.py — Slice 6(stock loader: 지분 majorstock/elestock) TDD 정답지

대상: scripts/loaders.py 에 추가될 예정 함수.
  - load_stock_unit(con, client, unit, raw_dir, endpoint) -> str
      endpoint='majorstock'(대량보유) 또는 'elestock'(임원·주요주주 소유보고).
      client.get(endpoint) → corp_code 단위 raw 원자저장 → 각 row 에 row_ord 부여(enumerate) →
      upsert_elestock / upsert_major_stock 로 일괄 적재(corp_code 단위, executemany 1회) →
      checkpoint_done. 013 → checkpoint_skipped(재호출 방지).
      FR-4 4단계는 storage 헬퍼로 위임.

핵심 책임(이 슬라이스에서 검증):
  - row_ord 부여 책임은 loader 다. DART 응답 rows 에는 row_ord 가 없을 수 있으므로
    loader 가 enumerate 로 채워 복합 PK(corp_code, rcept_no, row_ord) 충돌을 막는다.
  - 대용량(2,620행)은 storage.upsert_elestock 의 executemany 1회로 일괄 write(행 단위 insert 금지).
    storage 가 executemany 를 보장하므로 여기서는 적재 행 수만 검증한다.

Slice 6 시점에는 loaders.py 에 stock 함수가 아직 없으므로 호출에서 RED 가 정상이다.

검증 범위(PLAN.md Slice 6 done 조건 + QA TC 5.1.1/5.1.2/5.2.1/5.3.1):
  - 5.1.1 : elestock status=000 → elestock_stage 적재 + CP=done
  - 5.1.2 : majorstock/elestock 두 endpoint 가 독립 단위로 각각 처리
  - 5.2.1 : fx_elestock_big(2,620행) → elestock_stage 2,620행 일괄
  - 5.3.1 : status=013 → CP=skipped, staging 행 0

검증 약어: MCC=client.get 호출 횟수, CP=job_checkpoint status, stage=staging 행 수.

모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.
"""
from pathlib import Path

import pytest

import storage
import loaders


# ===========================================================================
# 로컬 mock client 헬퍼 — company 테스트와 동일 패턴(conftest 에 헬퍼 부재).
#   endpoint 별로 다른 응답을 반환할 수 있도록 dict(endpoint->resp) 도 지원한다.
# ===========================================================================
class _MockClient:
    """DartClient.get 흉내. endpoint 별 응답 매핑 또는 순차 응답 + call_count(MCC) 기록."""

    def __init__(self, by_endpoint=None, responses=None):
        # by_endpoint: {endpoint: resp_dict}  /  responses: [resp_dict, ...] 순차.
        self._by_endpoint = by_endpoint or {}
        self._responses = list(responses) if responses else None
        self.call_count = 0            # MCC(전체)
        self.calls = []                # (endpoint, params)
        self.per_endpoint_calls = {}   # endpoint 별 호출 수

    def get(self, endpoint, **params):
        self.calls.append((endpoint, params))
        self.per_endpoint_calls[endpoint] = self.per_endpoint_calls.get(endpoint, 0) + 1
        self.call_count += 1
        if self._by_endpoint:
            return self._by_endpoint[endpoint]
        return self._responses[self.call_count - 1]


def _stock_resp(endpoint, status="000", rows=None):
    """게이트웨이 반환 dict(list 형)를 흉내. stock 엔드포인트는 rows=대량 list."""
    rows = rows if rows is not None else []
    return {
        "endpoint": endpoint,
        "status": status,
        "message": "정상" if status == "000" else "조회된 데이타가 없습니다.",
        "json": {"status": status},
        "rows": rows,
        "row_count": len(rows),
        "fields": sorted(rows[0].keys()) if rows else [],
        "bytes": 100,
        "elapsed_ms": 10,
        "http_status": 200,
    }


def _stock_unit(endpoint, corp_code="00126380"):
    """stock 단위(7축). endpoint + corp_code 축만 사용, 나머지 '' 규약."""
    return storage.Unit(endpoint=endpoint, corp_code=corp_code)


def _checkpoint_status(con, unit):
    """해당 7축 단위의 job_checkpoint status 반환(없으면 None)."""
    where = " AND ".join(
        f"{c}=?" for c in
        ("endpoint", "corp_code", "bsns_year", "reprt_code", "fs_div", "bgn_de", "end_de")
    )
    row = con.execute(
        f"SELECT status FROM job_checkpoint WHERE {where}", tuple(unit)
    ).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# elestock 응답 rows 헬퍼 — 실제 DART 응답엔 row_ord 가 없다.
#   loader 가 enumerate 로 row_ord 를 부여하는지 검증하기 위해 row_ord 미포함 rows 를 만든다.
#   필드명은 _probe/raw/large_elestock.json 실측값.
# ---------------------------------------------------------------------------
def _elestock_rows_no_ord(n, corp_code="00126380"):
    """row_ord 없는 elestock rows n건(rcept_no 는 유일). loader 가 row_ord 를 채워야 한다."""
    rows = []
    for i in range(n):
        rows.append({
            "corp_code": corp_code,
            "rcept_no": f"2024060400{i:04d}",
            "rcept_dt": "2024-06-04",
            "corp_name": "삼성전자",
            "repror": f"보고자{i}",
            "isu_exctv_rgist_at": "등기임원",
            "isu_exctv_ofcps": "사장",
            "isu_main_shrholdr": "-",
            "sp_stock_lmp_cnt": "18,000",
            "sp_stock_lmp_irds_cnt": "5,000",
            "sp_stock_lmp_rate": "0.00",
            "sp_stock_lmp_irds_rate": "0.00",
            # row_ord 의도적으로 없음 — loader 가 enumerate 로 부여해야 한다.
        })
    return rows


def _majorstock_rows_no_ord(corp_code="01170962"):
    """row_ord 없는 majorstock rows. 필드명은 _probe/raw/small_majorstock.json 실측값."""
    return [
        {
            "corp_code": corp_code,
            "rcept_no": "20250416000481",
            "rcept_dt": "2025-04-16",
            "corp_name": "GRT",
            "report_tp": "일반",
            "repror": "Zhou YongNan",
            "stkqy": "0",
            "stkqy_irds": "-35,991,038",
            "stkrt": "0.00",
            "stkrt_irds": "-53.42",
            "ctr_stkqy": "0",
            "ctr_stkrt": "0.00",
        },
        {
            "corp_code": corp_code,
            "rcept_no": "20250416000505",
            "rcept_dt": "2025-04-16",
            "corp_name": "GRT",
            "report_tp": "일반",
            "repror": "신루이샹홀딩리미티드",
            "stkqy": "41,069,646",
            "stkqy_irds": "41,069,646",
            "stkrt": "50.80",
            "stkrt_irds": "50.80",
            "ctr_stkqy": "31,351,311",
            "ctr_stkrt": "38.78",
        },
    ]


# ===========================================================================
# 6. test_load_elestock (TC 5.1.1)
#    status=000 elestock rows → elestock_stage 적재, CP=done.
#    응답에 row_ord 가 없으므로 loader 가 enumerate 로 채우는지도 함께 검증.
# ===========================================================================
def test_load_elestock(tmp_db, tmp_path):
    """
    TC 5.1.1: elestock status=000 + rows 주입 →
      - client.get 1회(MCC=1)
      - corp_code 단위 raw 저장
      - elestock_stage 에 모든 행 적재(row_ord 는 loader 가 부여)
      - CP(elestock,cc,...)=done
    """
    # Arrange: row_ord 없는 elestock rows 3건 + mock + 단위.
    rows = _elestock_rows_no_ord(3)
    client = _MockClient(by_endpoint={"elestock": _stock_resp("elestock", "000", rows)})
    unit = _stock_unit("elestock", "00126380")
    raw_dir = tmp_path / "raw"

    # Act: elestock 단위 적재.
    status = loaders.load_stock_unit(tmp_db, client, unit, raw_dir, endpoint="elestock")

    # Assert (반환·MCC): done + 1회 호출.
    assert status == "done", "정상 적재 단위는 done 을 반환해야 한다"
    assert client.call_count == 1, "성공 적재 시 client.get 은 1회 호출돼야 한다(MCC=1)"

    # Assert (raw): corp_code 단위 raw 저장.
    raw_path = raw_dir / "elestock" / "00126380.json"
    assert raw_path.exists(), "raw 가 raw_dir/elestock/<cc>.json 에 저장돼야 한다"

    # Assert (stage): 3행 적재.
    count = tmp_db.execute(
        "SELECT COUNT(*) FROM elestock_stage WHERE corp_code=?", ("00126380",)
    ).fetchone()[0]
    assert count == 3, "elestock_stage 에 3행이 적재돼야 한다"

    # Assert (row_ord 부여): loader 가 enumerate 로 0..n-1 을 채웠는지 확인.
    ords = [r[0] for r in tmp_db.execute(
        "SELECT row_ord FROM elestock_stage WHERE corp_code=? ORDER BY row_ord",
        ("00126380",),
    )]
    assert ords == [0, 1, 2], "응답에 row_ord 가 없으면 loader 가 enumerate 로 부여해야 한다"

    # Assert (CP): done.
    assert _checkpoint_status(tmp_db, unit) == "done", "CP(elestock,cc,...)=done 이어야 한다"


# ===========================================================================
# 7. test_majorstock_elestock_independent (TC 5.1.2)
#    두 endpoint 가 독립 단위로 각각 처리된다(상호 무영향).
# ===========================================================================
def test_majorstock_elestock_independent(tmp_db, tmp_path):
    """
    TC 5.1.2: 같은 corp_code 에 대해 majorstock·elestock 을 각각 독립 단위로 적재 →
      - 두 단위 별개 CP(둘 다 done)
      - major_stock_stage / elestock_stage 각각 적재
      - 두 endpoint 가 각각 1회씩 호출(독립)
    """
    # Arrange: 두 endpoint 응답 매핑 + 각 단위.
    major_rows = _majorstock_rows_no_ord("00126380")
    ele_rows = _elestock_rows_no_ord(2, "00126380")
    client = _MockClient(by_endpoint={
        "majorstock": _stock_resp("majorstock", "000", major_rows),
        "elestock": _stock_resp("elestock", "000", ele_rows),
    })
    major_unit = _stock_unit("majorstock", "00126380")
    ele_unit = _stock_unit("elestock", "00126380")
    raw_dir = tmp_path / "raw"

    # Act: 두 endpoint 를 각각 독립 호출.
    major_status = loaders.load_stock_unit(
        tmp_db, client, major_unit, raw_dir, endpoint="majorstock"
    )
    ele_status = loaders.load_stock_unit(
        tmp_db, client, ele_unit, raw_dir, endpoint="elestock"
    )

    # Assert (독립 종결): 둘 다 done.
    assert major_status == "done", "majorstock 단위는 done 이어야 한다"
    assert ele_status == "done", "elestock 단위는 done 이어야 한다"

    # Assert (독립 호출): 각 endpoint 1회씩.
    assert client.per_endpoint_calls.get("majorstock") == 1, "majorstock 1회 호출"
    assert client.per_endpoint_calls.get("elestock") == 1, "elestock 1회 호출"

    # Assert (독립 staging): 각 테이블에 적재.
    major_count = tmp_db.execute(
        "SELECT COUNT(*) FROM major_stock_stage WHERE corp_code=?", ("00126380",)
    ).fetchone()[0]
    ele_count = tmp_db.execute(
        "SELECT COUNT(*) FROM elestock_stage WHERE corp_code=?", ("00126380",)
    ).fetchone()[0]
    assert major_count == len(major_rows), "major_stock_stage 에 majorstock 행이 적재돼야 한다"
    assert ele_count == len(ele_rows), "elestock_stage 에 elestock 행이 적재돼야 한다"

    # Assert (독립 CP): 두 단위 별개로 done.
    assert _checkpoint_status(tmp_db, major_unit) == "done"
    assert _checkpoint_status(tmp_db, ele_unit) == "done"


# ===========================================================================
# 8. test_elestock_big_bulk (TC 5.2.1)
#    fx_elestock_big(2,620행) → elestock_stage 2,620행 일괄.
#    (storage.upsert_elestock 가 executemany 1회를 보장하므로 여기서는 행 수만 검증)
# ===========================================================================
def test_elestock_big_bulk(tmp_db, tmp_path, fx_elestock_big):
    """
    TC 5.2.1 / UC-5-EC1: 삼성 elestock 2,620행 응답 →
      - 한 콜로 elestock_stage 에 2,620행이 모두 적재
      - storage.upsert_elestock 의 executemany 1회 일괄 write 에 위임(행 단위 insert 금지)
    """
    # Arrange: 2,620행 생성(fx_elestock_big 헬퍼는 row_ord 를 미리 채워 제공).
    big_rows = fx_elestock_big(2620, corp_code="00126380")
    assert len(big_rows) == 2620  # 전제 보강
    client = _MockClient(by_endpoint={"elestock": _stock_resp("elestock", "000", big_rows)})
    unit = _stock_unit("elestock", "00126380")
    raw_dir = tmp_path / "raw"

    # Act: 대용량 elestock 단위 적재.
    status = loaders.load_stock_unit(tmp_db, client, unit, raw_dir, endpoint="elestock")

    # Assert (행 수): 2,620행이 일괄 적재.
    assert status == "done", "대용량 단위도 done 으로 종결돼야 한다"
    count = tmp_db.execute(
        "SELECT COUNT(*) FROM elestock_stage WHERE corp_code=?", ("00126380",)
    ).fetchone()[0]
    assert count == 2620, "elestock_stage 에 2,620행이 모두 적재돼야 한다(일괄 write)"
    assert client.call_count == 1, "대용량도 단일 콜(MCC=1)로 처리돼야 한다"
    assert _checkpoint_status(tmp_db, unit) == "done"


# ===========================================================================
# 9. test_stock_013_skipped (TC 5.3.1)
#    status=013 → CP=skipped, staging 행 0.
# ===========================================================================
def test_stock_013_skipped(tmp_db, tmp_path):
    """
    TC 5.3.1: stock(elestock) status=013(데이터없음) →
      - CP=skipped (재호출 방지)
      - elestock_stage 행 0 (적재 안 함)
    """
    # Arrange: 013 + 빈 rows mock.
    client = _MockClient(by_endpoint={"elestock": _stock_resp("elestock", "013", [])})
    unit = _stock_unit("elestock", "00369657")
    raw_dir = tmp_path / "raw"

    # Act: 적재 시도.
    status = loaders.load_stock_unit(tmp_db, client, unit, raw_dir, endpoint="elestock")

    # Assert: skipped + CP=skipped + staging 행 0.
    assert status == "skipped", "013 단위는 skipped 를 반환해야 한다"
    assert _checkpoint_status(tmp_db, unit) == "skipped", "013 → CP=skipped 여야 한다"
    count = tmp_db.execute(
        "SELECT COUNT(*) FROM elestock_stage WHERE corp_code=?", ("00369657",)
    ).fetchone()[0]
    assert count == 0, "013 단위는 staging 행을 적재하지 않아야 한다"
