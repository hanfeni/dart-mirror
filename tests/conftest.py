#!/usr/bin/env python3
"""
conftest.py — Slice 1(storage 토대) 테스트 공통 픽스처

QA 문서(docs/qa/full-batch-loader_test_cases.md)의 픽스처 테이블(line 18~32)을 기반으로 한다.
모든 필드명은 _probe/raw 의 실제 DART 응답에서 확인한 실측값을 사용한다(가짜 필드명 금지).

주의:
  - storage 모듈은 scripts/storage.py 에 위치하므로 sys.path 에 scripts 디렉토리를 추가한다.
  - Slice 1 시점에는 storage.py 가 아직 없으므로 import 가 실패해 모든 테스트가 RED 인 것이 정상이다.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# scripts/ 를 import 경로에 추가 (storage.py, dart_client.py 등이 여기에 있음)
ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


# ---------------------------------------------------------------------------
# tmp_db — tmp_path 에 connect + init_db 한 SQLite 연결을 yield (teardown 에서 close)
# ---------------------------------------------------------------------------
@pytest.fixture
def tmp_db(tmp_path):
    """tmp_path 에 WAL 연결 + DDL 초기화된 연결을 제공한다."""
    import storage  # 지연 import — storage.py 부재 시 이 fixture 사용 테스트만 collect 단계에서 실패

    db_path = tmp_path / "dart.sqlite"
    con = storage.connect(db_path)
    storage.init_db(con)
    yield con
    con.close()


# ---------------------------------------------------------------------------
# fx_corp — corp 테이블 시드: 상장사 3건 + 비상장 1건
#   삼성전자(00126380) / 리노공업(00369657) / GRT(01170962, foreign stock_code=900290)
#   + 비상장 1건. (QA 픽스처 FX-corp)
# ---------------------------------------------------------------------------
@pytest.fixture
def fx_corp(tmp_db):
    """corp 테이블에 상장 3 + 비상장 1 시드. 반환값은 시드된 연결."""
    # Arrange: corp 는 00_fetch_corpcode.py 가 생성하는 스키마와 동일(init_db 가 IF NOT EXISTS 로 공존 보장)
    rows = [
        # (corp_code, corp_name, stock_code, modify_date, is_listed)
        ("00126380", "삼성전자", "005930", "20240101", 1),       # 상장(KOSPI)
        ("00369657", "리노공업", "058470", "20240101", 1),       # 상장(KOSDAQ)
        ("01170962", "GRT", "900290", "20240101", 1),            # 상장(외국기업)
        ("00999999", "비상장테스트", "", "20240101", 0),         # 비상장(stock_code 빈값)
    ]
    tmp_db.executemany(
        "INSERT INTO corp(corp_code, corp_name, stock_code, modify_date, is_listed) "
        "VALUES (?,?,?,?,?)",
        rows,
    )
    tmp_db.commit()
    return tmp_db


# ---------------------------------------------------------------------------
# fx_company_flat — company flat 17필드 dict (QA 픽스처 FX-company-flat)
#   _probe/raw/small_company.json 의 실제 필드명 사용 (GRT 기업개황).
#   게이트웨이가 status/message 를 제외하고 단일 row 로 정규화한 형태.
# ---------------------------------------------------------------------------
@pytest.fixture
def fx_company_flat():
    """company flat 17필드 dict. DART company 엔드포인트 실측 필드."""
    return {
        "corp_code": "01170962",
        "corp_name": "그레이트리치과기유한공사",
        "corp_name_eng": "Great Rich Technologies Limited",
        "stock_name": "GRT",
        "stock_code": "900290",
        "ceo_nm": "주영남",
        "corp_cls": "K",
        "jurir_no": "",
        "bizr_no": "1798794",
        "adres": "Room 01, 21F, Prosper Commercial Building, 9 Yin Chong Street, Kowloon, Hong Kong",
        "hm_url": "",
        "ir_url": "",
        "phn_no": "85236458129",
        "fax_no": "",
        "induty_code": "64992",
        "est_dt": "20120911",
        "acc_mt": "06",
    }


# ---------------------------------------------------------------------------
# fx_financials_rows — 재무 long rows 샘플 (6축 PK 필드 포함)
#   PK 6축 = (corp_code, bsns_year, reprt_code, fs_div, sj_div, account_id)
#   게이트웨이 rows 는 fs_div 를 주지 않으므로(CFS/OFS 는 엔드포인트 파라미터),
#   storage.upsert_financials 가 받는 stage row 에는 fs_div 가 채워져 있다고 가정.
#   필드명은 _probe/raw/small_fnlttAll_*.json 실측값.
# ---------------------------------------------------------------------------
@pytest.fixture
def fx_financials_rows():
    """삼성 CFS 가정 재무 long rows 3건(서로 다른 account_id → 6축 PK 모두 다름)."""
    base = {
        "corp_code": "00126380",
        "bsns_year": "2023",
        "reprt_code": "11011",
        "fs_div": "CFS",
        "rcept_no": "20240315000123",
    }
    # row_idx 는 PK 축(응답 행순번). stage row 형태이므로 직접 부여.
    return [
        {
            **base,
            "row_idx": 0,
            "sj_div": "BS",
            "sj_nm": "재무상태표",
            "account_id": "ifrs-full_Assets",
            "account_nm": "자산총계",
            "account_detail": "-",
            "thstrm_nm": "제 55 기",
            "thstrm_amount": "455905980000000",
            "frmtrm_nm": "제 54 기",
            "frmtrm_amount": "448424500000000",
            "bfefrmtrm_nm": "제 53 기",
            "bfefrmtrm_amount": "426621000000000",
            "ord": "1",
            "currency": "KRW",
        },
        {
            **base,
            "row_idx": 1,
            "sj_div": "BS",
            "sj_nm": "재무상태표",
            "account_id": "ifrs-full_Liabilities",
            "account_nm": "부채총계",
            "account_detail": "-",
            "thstrm_nm": "제 55 기",
            "thstrm_amount": "92228115000000",
            "frmtrm_nm": "제 54 기",
            "frmtrm_amount": "93674344000000",
            "bfefrmtrm_nm": "제 53 기",
            "bfefrmtrm_amount": "121721000000000",
            "ord": "2",
            "currency": "KRW",
        },
        {
            **base,
            "row_idx": 2,
            "sj_div": "IS",
            "sj_nm": "손익계산서",
            "account_id": "ifrs-full_Revenue",
            "account_nm": "매출액",
            "account_detail": "-",
            "thstrm_nm": "제 55 기",
            "thstrm_amount": "258935000000000",
            "frmtrm_nm": "제 54 기",
            "frmtrm_amount": "302231000000000",
            "bfefrmtrm_nm": "제 53 기",
            "bfefrmtrm_amount": "279604000000000",
            "ord": "3",
            "currency": "KRW",
        },
    ]


# ---------------------------------------------------------------------------
# fx_elestock_big — 2,620행 생성 헬퍼 (QA 픽스처 FX-elestock-big, UC-5-EC1)
#   각 row 의 rcept_no/row_ord 가 달라 (corp_code, rcept_no, row_ord) 복합키 충돌 없음.
#   필드명은 _probe/raw/large_elestock.json 실측값.
# ---------------------------------------------------------------------------
@pytest.fixture
def fx_elestock_big():
    """삼성 elestock 2,620행을 생성하는 헬퍼 함수를 반환한다."""
    def _make(n: int = 2620, corp_code: str = "00126380"):
        rows = []
        for i in range(n):
            rows.append({
                "corp_code": corp_code,
                # rcept_no 와 row_ord 조합으로 복합 PK 가 전부 유일하도록 구성
                "rcept_no": f"2024060400{i:04d}",
                "row_ord": i,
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
            })
        return rows
    return _make


# ---------------------------------------------------------------------------
# fx_list_multipage — rcept_no 일부 중복된 2페이지 list rows (QA 픽스처 FX-list-multipage)
#   page1 3건 + page2 3건 중 1건이 page1 과 rcept_no 중복.
#   → distinct rcept_no = 5. 필드명은 _probe/raw/small_list.json 실측값.
# ---------------------------------------------------------------------------
@pytest.fixture
def fx_list_multipage():
    """rcept_no 1건 중복 포함 2페이지 list rows(총 6행, distinct 5)."""
    def _row(rcept_no: str, report_nm: str):
        return {
            "corp_code": "01170962",
            "corp_name": "GRT",
            "stock_code": "900290",
            "corp_cls": "K",
            "report_nm": report_nm,
            "rcept_no": rcept_no,
            "flr_nm": "GRT",
            "rcept_dt": "20241227",
            "rm": "코정",
        }

    page1 = [
        _row("20241227900001", "보고서A"),
        _row("20241227900002", "보고서B"),
        _row("20241227900003", "보고서C"),
    ]
    page2 = [
        _row("20241227900003", "보고서C(중복)"),  # page1 과 rcept_no 중복 → 흡수 대상
        _row("20241227900004", "보고서D"),
        _row("20241227900005", "보고서E"),
    ]
    return {"page1": page1, "page2": page2, "distinct_rcept_no": 5, "total_rows": 6}


# ===========================================================================
# Slice 3(KST 경계 + api_call_log 기록) 전용 픽스처
#   - storage.KST 와 동일한 정의를 테스트 측에서 독립 보유(테스트가 구현을 검증하는 입장이므로
#     storage 상수에 의존하지 않고 자체 KST 로 경계 시각을 계산한다).
#   - seed_api_calls 헬퍼: log_api_call 을 거치지 않고 특정 called_at 시각의 행을
#     api_call_log 에 직접 INSERT(KST 경계 전후 시드용).
# ===========================================================================

# 테스트 측 KST(=UTC+9). storage.KST 와 같은 값이지만 의도적으로 독립 정의(구현 의존 회피).
TEST_KST = timezone(timedelta(hours=9))


@pytest.fixture
def seed_api_calls(tmp_db):
    """
    api_call_log 에 (called_at_iso, ...) 시각을 직접 INSERT 하는 헬퍼를 반환한다.

    log_api_call 을 거치지 않으므로 '어제 23:59:59' 같은 특정 시각을 결정적으로 주입할 수 있다.
    called_at 외 컬럼은 카운팅과 무관하므로 더미 관측값으로 채운다(스키마 NOT NULL 없음).

    사용:
        seed_api_calls([
            "2026-05-31T00:00:30+09:00",          # KST 표기
            "2026-05-31T16:00:00+00:00",          # UTC 표기(혼재 방어 검증용)
        ])
    """
    def _seed(called_at_isos):
        rows = [
            # (endpoint, params_hash, status, http_status, elapsed_ms, bytes, called_at)
            ("company", "hash", "000", 200, 10, 100, iso)
            for iso in called_at_isos
        ]
        tmp_db.executemany(
            "INSERT INTO api_call_log"
            "(endpoint, params_hash, status, http_status, elapsed_ms, bytes, called_at) "
            "VALUES (?,?,?,?,?,?,?)",
            rows,
        )
        tmp_db.commit()
        return len(rows)

    return _seed


# ===========================================================================
# Slice 4(financials loader) 전용 픽스처 — mock DartClient + 재무 응답
#   - 실 HTTP 없이 DartClient.get() 을 흉내내는 mock 헬퍼를 제공한다.
#   - status 별 응답 dict(게이트웨이 get() 반환형)를 미리 정해 주입하고,
#     호출 시퀀스를 calls 리스트에 기록해 MCC(get 호출 수) 검증을 가능하게 한다.
#   - 재무 long rows 픽스처는 _probe/raw/*fnlttAll*.json 실측 필드명을 사용한다.
# ===========================================================================
PROBE_RAW = ROOT / "_probe" / "raw"


def _gateway_response(endpoint: str, status: str, rows: list, message: str = "") -> dict:
    """
    DartClient.get() 의 반환 dict 형태를 흉내낸다(dart_client.py:get 반환 구조와 동일 키셋).
    status=013/_retry_exhausted/_nonjson 등은 rows=[] 로 들어온다.
    """
    fields = sorted(rows[0].keys()) if rows else []
    return {
        "endpoint": endpoint,
        "status": status,
        "message": message,
        "json": {"status": status, "message": message, "list": rows},
        "rows": rows,
        "row_count": len(rows),
        "fields": fields,
        "bytes": len(json.dumps({"list": rows}, ensure_ascii=False).encode("utf-8")),
        "elapsed_ms": 1,
        "http_status": 200,
    }


class _MockDartClient:
    """
    DartClient.get(endpoint, **params) 를 흉내내는 mock.

    responses 인자:
      - dict 1개            : 모든 get 호출이 같은 응답을 반환(status/rows 한 쌍)
      - list[dict]          : 호출 순서대로 응답을 소비(시퀀스 주입). 소진 후엔 마지막 응답 반복.
    각 dict 는 {"status": "000"|"013"|..., "rows": [...], "message": "..."(선택),
               "raise": DailyLimitReached()(선택)} 형태.

    get 호출 시 (endpoint, params) 를 calls 리스트에 기록 → MCC = len(client.calls).
    "raise" 키가 있으면 해당 예외를 raise(020 DailyLimitReached 경로 검증용).
    """

    def __init__(self, responses):
        # 단일 dict → 매 호출 동일 응답. list → 순서 소비.
        self._single = responses if isinstance(responses, dict) else None
        self._seq = list(responses) if isinstance(responses, list) else None
        self._idx = 0
        self.calls = []  # [(endpoint, params), ...] → MCC = len(self.calls)

    def get(self, endpoint: str, **params) -> dict:
        # 호출 기록(MCC·params 검증용). 실제 HTTP 는 발생하지 않는다.
        self.calls.append((endpoint, params))
        if self._single is not None:
            spec = self._single
        else:
            # 시퀀스: 인덱스 진행, 소진 시 마지막 응답을 반복(과콜 방어보다 결정성 우선).
            spec = self._seq[min(self._idx, len(self._seq) - 1)]
            self._idx += 1
        if spec.get("raise") is not None:
            raise spec["raise"]
        return _gateway_response(
            endpoint,
            spec.get("status", "000"),
            spec.get("rows", []),
            spec.get("message", ""),
        )


@pytest.fixture
def make_mock_client():
    """
    mock DartClient 팩토리.

    사용:
        client = make_mock_client({"status": "000", "rows": samsung_cfs_rows})
        client = make_mock_client([
            {"status": "000", "rows": rows_a},
            {"status": "013", "rows": []},
        ])
        # 020 일일 한도 경로:
        from dart_client import DailyLimitReached
        client = make_mock_client({"raise": DailyLimitReached("daily limit")})

    검증: client.calls(호출 시퀀스) / len(client.calls) == MCC.
    """
    def _make(responses):
        return _MockDartClient(responses)

    return _make


def _load_probe_financials(filename: str) -> list:
    """_probe/raw/<filename> 의 list 를 반환(실측 재무 long rows). 게이트웨이 rows 와 동형."""
    data = json.loads((PROBE_RAW / filename).read_text(encoding="utf-8"))
    return data.get("list", [])


@pytest.fixture
def fx_samsung_cfs_rows():
    """
    삼성전자 CFS 재무 long rows(실측). _probe/raw/large_fnlttAll_2023_11011.json.
    게이트웨이 rows 와 동형(fs_div 미포함 — parse_financials 가 인자로 채운다).
    """
    return _load_probe_financials("large_fnlttAll_2023_11011.json")


@pytest.fixture
def fx_rino_ofs_rows():
    """
    리노공업 가정 OFS 재무 long rows. _probe/raw/small_fnlttAll_2024_11011.json 의
    실측 rows 에서 corp_code 만 리노(00369657)로 교체(픽스처 분모와 일치시키기 위함).
    게이트웨이 rows 와 동형(fs_div 미포함).
    """
    rows = _load_probe_financials("small_fnlttAll_2024_11011.json")
    return [{**r, "corp_code": "00369657"} for r in rows]
