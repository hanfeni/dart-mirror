#!/usr/bin/env python3
"""
test_loaders_company.py — Slice 6(company loader) TDD 정답지

대상: scripts/loaders.py 에 추가될 예정 함수.
  - load_company_unit(con, client, unit, raw_dir) -> str
      client.get('company') → 게이트웨이가 flat 17필드를 rows=[단일dict] 로 정규화 →
      raw 원자저장(raw_dir/company/<cc>.json) → upsert_company(PK corp_code) → checkpoint_done.
      013/빈 payload(rows=[]) → checkpoint_skipped(재호출 방지).
      FR-4 4단계(in_progress → raw 원자쓰기 → staging UPSERT → done)를 storage 헬퍼로 위임.

Slice 6 시점에는 loaders.py 에 company 함수가 아직 없으므로, import / 호출 시
ImportError/AttributeError 로 실패(RED)하는 것이 정상이다.

검증 범위(PLAN.md Slice 6 done 조건 + QA TC 2.1.1/2.1.2/2.2.1/2.2.4/2.2.5/2.2.6):
  - 2.1.1/2.1.2 : flat 17필드 company 1행 일치 + raw 저장 + CP=done + MCC=1
  - 2.2.1       : status=013 → checkpoint_skipped, company 행 0
  - 2.2.4       : in_progress+raw 존재 재실행 → reprocess(MCC=0), company 정상 적재
  - 2.2.5       : 일부 필드 누락 flat 응답 → NULL 허용, 에러 없이 적재
  - 2.2.6       : status=000 이지만 rows=[](빈 payload) → 013과 동일 skipped

검증 약어: MCC=client.get 호출 횟수, CP=job_checkpoint status, ACL=api_call_log 행 수,
stage=company 행 수.

모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.
"""
from pathlib import Path

import pytest

# storage 는 conftest.py 가 sys.path 에 추가한 scripts/ 에서 import (Slice 1·2 에서 존재).
import storage

# loaders 는 Slice 6 에서 추가된다. company 함수 부재 시 호출에서 RED.
import loaders


# ===========================================================================
# 로컬 mock client 헬퍼 — conftest 에 make_mock_client 가 없으므로 여기서 정의.
#   DartClient.get 을 흉내내는 stub. 호출 시 미리 준비한 응답 dict 를 순서대로 반환하고
#   호출 횟수(call_count, =MCC)를 기록한다. 실제 HTTP 는 발생하지 않는다.
# ===========================================================================
class _MockClient:
    """DartClient.get 흉내. 호출마다 미리 준비한 dict 를 반환하고 call_count 를 센다."""

    def __init__(self, responses):
        # responses: 호출 순서대로 반환할 dict 리스트. dict 1개면 매 호출 동일 반환.
        if isinstance(responses, dict):
            responses = [responses]
        self._responses = list(responses)
        self.call_count = 0            # MCC
        self.calls = []                # (endpoint, params) 기록

    def get(self, endpoint, **params):
        self.calls.append((endpoint, params))
        # 준비된 응답이 1개뿐이면 반복 반환, 여러 개면 순서대로 pop.
        resp = self._responses[min(self.call_count, len(self._responses) - 1)]
        self.call_count += 1
        return resp


def _make_mock_client(status="000", rows=None, **extra):
    """
    게이트웨이 반환 dict 형태로 company 응답을 만든다.
    company 는 flat 형이라 게이트웨이가 rows=[단일dict] 로 정규화한 상태를 흉내낸다.
    """
    rows = rows if rows is not None else []
    resp = {
        "endpoint": "company",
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
    resp.update(extra)
    return _MockClient(resp)


def _company_unit(corp_code="01170962"):
    """company 단위(7축). corp_code 축만 사용, 나머지는 '' 규약."""
    return storage.Unit(endpoint="company", corp_code=corp_code)


def _company_row(con, corp_code):
    """company 테이블에서 해당 corp_code 행을 dict 로 반환(없으면 None)."""
    cols = storage._COMPANY_COLS
    cur = con.execute(
        f"SELECT {','.join(cols)} FROM company WHERE corp_code=?", (corp_code,)
    )
    row = cur.fetchone()
    if row is None:
        return None
    return dict(zip(cols, row))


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


# ===========================================================================
# 1. test_load_company_success (TC 2.1.1 / 2.1.2)
#    status=000 rows=[fx_company_flat] → raw 저장 + company 17필드 일치 + CP=done + MCC=1.
# ===========================================================================
def test_load_company_success(tmp_db, tmp_path, fx_company_flat):
    """
    TC 2.1.1/2.1.2: company status=000 + flat 17필드 주입 →
      - client.get 1회 호출(MCC=1)
      - raw raw_dir/company/<cc>.json 저장
      - company 테이블 1행 + 17필드 응답값과 정확히 일치(PROBE 함정1 flat 파싱 검증)
      - CP(company,cc,...)=done
    """
    # Arrange: flat 17필드를 게이트웨이가 rows=[단일dict] 로 정규화한 mock + 단위 + raw 디렉토리.
    client = _make_mock_client(status="000", rows=[fx_company_flat])
    unit = _company_unit(fx_company_flat["corp_code"])
    raw_dir = tmp_path / "raw"

    # Act: company 단위 적재.
    status = loaders.load_company_unit(tmp_db, client, unit, raw_dir)

    # Assert (반환): 단위 종결 상태는 done.
    assert status == "done", "정상 적재 단위는 done 을 반환해야 한다"

    # Assert (MCC): API 1회 호출.
    assert client.call_count == 1, "성공 적재 시 client.get 은 정확히 1회 호출돼야 한다(MCC=1)"

    # Assert (raw): raw_dir/company/<cc>.json 에 원자 저장.
    raw_path = raw_dir / "company" / f"{fx_company_flat['corp_code']}.json"
    assert raw_path.exists(), "raw 가 raw_dir/company/<cc>.json 에 저장돼야 한다"

    # Assert (stage): company 1행 + 17필드 정확 일치.
    row = _company_row(tmp_db, fx_company_flat["corp_code"])
    assert row is not None, "company 행이 적재돼야 한다"
    count = tmp_db.execute("SELECT COUNT(*) FROM company").fetchone()[0]
    assert count == 1, "company 행은 정확히 1건이어야 한다"
    for col in storage._COMPANY_COLS:
        assert row[col] == fx_company_flat[col], (
            f"company.{col} 가 flat 응답값과 일치해야 한다(flat 파싱 검증)"
        )

    # Assert (CP): 단위 done.
    assert _checkpoint_status(tmp_db, unit) == "done", "CP(company,cc,...)=done 이어야 한다"


# ===========================================================================
# 2. test_company_013_skipped (TC 2.2.1)
#    status=013 → checkpoint_skipped, company 행 0.
# ===========================================================================
def test_company_013_skipped(tmp_db, tmp_path):
    """
    TC 2.2.1: company status=013(데이터없음) →
      - CP=skipped (재호출 방지)
      - company 행 0 (적재 안 함)
    """
    # Arrange: 013 + 빈 rows mock.
    client = _make_mock_client(status="013", rows=[])
    unit = _company_unit("00126380")
    raw_dir = tmp_path / "raw"

    # Act: 적재 시도.
    status = loaders.load_company_unit(tmp_db, client, unit, raw_dir)

    # Assert: skipped 반환 + CP=skipped + company 행 0.
    assert status == "skipped", "013 단위는 skipped 를 반환해야 한다"
    assert _checkpoint_status(tmp_db, unit) == "skipped", "013 → CP=skipped 여야 한다"
    count = tmp_db.execute("SELECT COUNT(*) FROM company").fetchone()[0]
    assert count == 0, "013 단위는 company 행을 적재하지 않아야 한다"


# ===========================================================================
# 3. test_company_reprocess_mcc0 (TC 2.2.4)
#    in_progress + raw 존재 재실행 → recover "reprocess", client.get 미호출(MCC=0), 정상 적재.
# ===========================================================================
def test_company_reprocess_mcc0(tmp_db, tmp_path, fx_company_flat):
    """
    TC 2.2.4: 1단계(in_progress) + raw 파일까지 기록됐으나 done 전 crash 한 상태를 재현 →
    재실행 시 recover_unit 이 "reprocess" 를 신호하므로
      - API 재호출 없음(MCC=0)
      - raw 에서 2~4단계만 재수행해 company 정상 적재 + CP=done
    """
    # Arrange: in_progress intent + raw 파일을 직접 만들어 crash-after-raw 상태 재현.
    unit = _company_unit(fx_company_flat["corp_code"])
    raw_dir = tmp_path / "raw"
    raw_path = raw_dir / "company" / f"{fx_company_flat['corp_code']}.json"
    storage.checkpoint_in_progress(tmp_db, unit, str(raw_path))
    storage.write_raw_atomic(
        raw_path,
        # 게이트웨이 정규화 전 원형(flat). loader 는 raw 를 다시 파싱해 단일 row 로 재구성.
        {"status": "000", "message": "정상", **fx_company_flat},
    )
    assert raw_path.exists()  # 전제 보강: crash 직전 raw 까지 기록됨
    assert storage.recover_unit(tmp_db, unit) == "reprocess"  # 전제: reprocess 신호

    # client.get 이 호출되면 테스트가 실패하도록 응답 0개 mock 사용(reprocess 면 미호출이어야 함).
    client = _MockClient([])
    client._responses = [None]  # 만약 get 이 불리면 None → 이후 단언으로 검출

    # Act: 재실행. reprocess 경로라 API 재호출 없이 raw 에서 적재돼야 한다.
    status = loaders.load_company_unit(tmp_db, client, unit, raw_dir)

    # Assert (MCC=0): API 재호출이 없어야 한다(crash 복구 핵심).
    assert client.call_count == 0, "in_progress+raw 존재 재실행 시 client.get 호출 0(MCC=0)이어야 한다"

    # Assert: 정상 종결 + company 적재.
    assert status == "done", "reprocess 후에도 done 으로 종결돼야 한다"
    row = _company_row(tmp_db, fx_company_flat["corp_code"])
    assert row is not None, "reprocess 경로로 company 가 적재돼야 한다"
    assert row["corp_name"] == fx_company_flat["corp_name"], "raw 에서 재구성한 값이 적재돼야 한다"
    assert _checkpoint_status(tmp_db, unit) == "done", "reprocess 후 CP=done 이어야 한다"


# ===========================================================================
# 4. test_company_null_fields (TC 2.2.5)
#    일부 필드 누락 flat 응답 → NULL 허용, 에러 없이 적재.
# ===========================================================================
def test_company_null_fields(tmp_db, tmp_path):
    """
    TC 2.2.5: flat 응답에 일부 필드가 빈값이거나 아예 없을 때 →
      - 17필드 스키마 고정 유지(에러 없음)
      - 누락 필드는 NULL(또는 빈값) 로 적재
    """
    # Arrange: 17필드 중 일부만 채운 부분 응답(누락 필드 다수).
    partial = {
        "corp_code": "00999001",
        "corp_name": "부분응답테스트",
        "stock_code": "123450",
        # corp_name_eng, ceo_nm, jurir_no 등 다수 필드 의도적으로 누락/빈값
        "ceo_nm": "",       # 빈 문자열
        "induty_code": "64992",
        # est_dt, acc_mt, adres, phn_no, fax_no, hm_url, ir_url, bizr_no, stock_name, corp_cls 누락
    }
    client = _make_mock_client(status="000", rows=[partial])
    unit = _company_unit(partial["corp_code"])
    raw_dir = tmp_path / "raw"

    # Act: 부분 응답 적재(에러 없이 통과해야 함).
    status = loaders.load_company_unit(tmp_db, client, unit, raw_dir)

    # Assert: 적재 성공 + 채워진 필드 일치 + 누락 필드는 NULL.
    assert status == "done", "부분 응답도 에러 없이 done 으로 적재돼야 한다"
    row = _company_row(tmp_db, partial["corp_code"])
    assert row is not None, "부분 응답도 company 1행으로 적재돼야 한다"
    assert row["corp_name"] == "부분응답테스트", "채워진 필드는 값이 일치해야 한다"
    assert row["induty_code"] == "64992"
    # 응답에 없던 필드는 NULL(None) 로 저장(17필드 스키마 고정).
    assert row["corp_name_eng"] is None, "응답에 없던 필드는 NULL 로 적재돼야 한다"
    assert row["est_dt"] is None, "응답에 없던 필드는 NULL 로 적재돼야 한다"
    assert _checkpoint_status(tmp_db, unit) == "done"


# ===========================================================================
# 5. test_company_empty_payload_is_failed_not_skipped (TC 2.2.6 — 정책 갱신)
#    status=000 인데 rows=[](빈 payload)는 013 이 아니므로 skipped 금지 → 예외(→ batch failed).
#    ⚠️ 핵심: 일시적 빈 응답을 skipped 로 처리하면 큐에서 영구 제외되어 데이터 누락.
#    skipped 는 오직 명시적 013(데이터없음)에만 허용한다.
# ===========================================================================
def test_company_empty_payload_is_failed_not_skipped(tmp_db, tmp_path):
    """
    status=000 이지만 rows=[](빈 응답)는 013 이 아니다 → skipped 로 처리하면 안 된다.
    TransientLoadError 를 던져 batch 가 failed 로 기록(다음 턴 재시도)하게 한다.
    CP 는 skipped 가 아니어야 한다(in_progress 잔존 → 재처리 대상).
    """
    import pytest
    # Arrange: status=000 이지만 rows 빈 응답(일시적 이상 모사).
    client = _make_mock_client(status="000", rows=[])
    unit = _company_unit("00888001")
    raw_dir = tmp_path / "raw"

    # Act + Assert: 빈 응답은 skipped 가 아니라 예외(→ failed).
    with pytest.raises(loaders.TransientLoadError):
        loaders.load_company_unit(tmp_db, client, unit, raw_dir)

    # Assert: CP 가 skipped 가 아니어야 한다(데이터 누락 방지). company 행 0.
    assert _checkpoint_status(tmp_db, unit) != "skipped", (
        "빈 응답을 skipped 로 처리하면 안 된다(큐 영구 제외 → 데이터 누락)"
    )
    count = tmp_db.execute("SELECT COUNT(*) FROM company").fetchone()[0]
    assert count == 0


def test_nonjson_status_is_failed_not_skipped(tmp_db, tmp_path):
    """
    게이트웨이가 _nonjson/_retry_exhausted 등 비정상 status 를 반환하면 skipped 금지.
    _check_status 가 TransientLoadError 를 던져 batch 가 failed 처리 → 다음 턴 재시도.
    """
    import pytest
    # Arrange: 분당 재시도 소진 모사(_retry_exhausted).
    client = _make_mock_client(status="_retry_exhausted", rows=[])
    unit = _company_unit("00888002")
    raw_dir = tmp_path / "raw"

    # Act + Assert: 비정상 status 는 skipped 가 아니라 예외(→ failed).
    with pytest.raises(loaders.TransientLoadError):
        loaders.load_company_unit(tmp_db, client, unit, raw_dir)
    assert _checkpoint_status(tmp_db, unit) != "skipped", (
        "_retry_exhausted 를 skipped 로 처리하면 안 된다(데이터 누락)"
    )
