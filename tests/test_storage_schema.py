#!/usr/bin/env python3
"""
test_storage_schema.py — Slice 1(storage 토대) TDD 정답지

대상: scripts/storage.py (아직 미구현 → import 실패로 RED 상태가 정상)

검증 범위(PLAN.md Slice 1 done 조건 + QA TC):
  - DDL: 7개 staging/meta 테이블 생성 + corp 공존
  - 인덱스: job_checkpoint(status), api_call_log(called_at)
  - WAL 모드 영구 설정
  - upsert_financials 6축 PK 멱등 (TC 4.2.1)
  - upsert_disclosure rcept_no 중복 흡수 (TC 3.1.4)
  - 2,620행 executemany 1회 일괄 insert (TC 5.2.1 / 6.5.2)
  - company 17필드 flat upsert
  - job_checkpoint 7축 자연키 공존/충돌
  - api_call_log 컬럼 완전성 (TC 7.6)

모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.
"""
import sqlite3

import pytest

# storage 는 conftest.py 가 sys.path 에 추가한 scripts/ 에서 import.
# Slice 1 시점엔 storage.py 가 없으므로 이 import 가 ModuleNotFoundError 로 실패 → RED.
import storage


# ===========================================================================
# 1. DDL — 테이블 생성 + corp 공존
# ===========================================================================
def test_init_db_creates_all_tables(tmp_db):
    """init_db 후 7개 staging/meta 테이블 + corp 공존이 sqlite_master 에 존재한다."""
    # Arrange: tmp_db 픽스처가 connect + init_db 를 이미 수행했다.
    expected = {
        "company",
        "disclosure_meta",
        "financials_stage",
        "job_checkpoint",
        "api_call_log",
        "major_stock_stage",
        "elestock_stage",
        "corp",  # 00_fetch_corpcode.py 가 만드는 테이블 — CREATE TABLE IF NOT EXISTS 로 공존
    }

    # Act: sqlite_master 에서 실제 생성된 테이블 목록을 조회한다.
    cur = tmp_db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )
    actual = {row[0] for row in cur.fetchall()}

    # Assert: 7개 staging/meta 테이블 + corp 가 모두 존재한다.
    assert expected.issubset(actual), f"누락된 테이블: {expected - actual}"


# ===========================================================================
# 2. 인덱스 — NFR-5
# ===========================================================================
def test_indexes_exist(tmp_db):
    """job_checkpoint(status) 와 api_call_log(called_at) 인덱스가 존재한다."""
    # Arrange: init_db 가 인덱스를 생성했어야 한다.
    # Act: sqlite_master 에서 인덱스가 걸린 (테이블, 컬럼) 쌍을 수집한다.
    cur = tmp_db.execute(
        "SELECT name, tbl_name FROM sqlite_master WHERE type='index'"
    )
    indexed_tables = {row[1] for row in cur.fetchall()}

    # PRAGMA index_list 로 각 대상 테이블의 인덱스 대상 컬럼을 확인한다.
    def indexed_columns(table: str) -> set:
        cols = set()
        for idx in tmp_db.execute(f"PRAGMA index_list('{table}')").fetchall():
            idx_name = idx[1]
            for info in tmp_db.execute(f"PRAGMA index_info('{idx_name}')").fetchall():
                cols.add(info[2])  # info[2] = 컬럼명
        return cols

    # Assert: job_checkpoint 에는 status, api_call_log 에는 called_at 인덱스가 있다.
    assert "job_checkpoint" in indexed_tables
    assert "api_call_log" in indexed_tables
    assert "status" in indexed_columns("job_checkpoint")
    assert "called_at" in indexed_columns("api_call_log")


# ===========================================================================
# 3. WAL 모드 — NFR-1
# ===========================================================================
def test_wal_mode_enabled(tmp_db):
    """connect 후 PRAGMA journal_mode 가 'wal' 이다."""
    # Arrange: tmp_db 는 storage.connect 로 생성됐다.
    # Act: journal_mode 를 조회한다.
    mode = tmp_db.execute("PRAGMA journal_mode").fetchone()[0]

    # Assert: WAL 영구 설정이 적용됐다.
    assert mode.lower() == "wal"


# ===========================================================================
# 4. financials UPSERT 멱등 (TC 4.2.1)
# ===========================================================================
def test_financials_upsert_idempotent(tmp_db, fx_financials_rows):
    """같은 5축 PK(…+row_idx) 재무 row 를 2회 upsert → COUNT 불변 + thstrm_amount 갱신."""
    # Arrange: 첫 적재 후 두 번째 적재에선 첫 row(row_idx=0)의 thstrm_amount 만 바꾼다.
    storage.upsert_financials(tmp_db, fx_financials_rows)
    count_after_first = tmp_db.execute(
        "SELECT COUNT(*) FROM financials_stage"
    ).fetchone()[0]

    updated = [dict(r) for r in fx_financials_rows]
    updated[0]["thstrm_amount"] = "999999999999999"  # 첫 row 값 변경(갱신 검증용)
    pk = (
        updated[0]["corp_code"], updated[0]["bsns_year"], updated[0]["reprt_code"],
        updated[0]["fs_div"], updated[0]["row_idx"],
    )

    # Act: 같은 5축 PK 로 재적재(2회차).
    storage.upsert_financials(tmp_db, updated)

    # Assert: 행 수 불변(중복 0) + thstrm_amount 가 두 번째 값으로 갱신됨.
    count_after_second = tmp_db.execute(
        "SELECT COUNT(*) FROM financials_stage"
    ).fetchone()[0]
    assert count_after_second == count_after_first  # 멱등 — 중복 누적 없음

    new_amount = tmp_db.execute(
        "SELECT thstrm_amount FROM financials_stage "
        "WHERE corp_code=? AND bsns_year=? AND reprt_code=? "
        "AND fs_div=? AND row_idx=?",
        pk,
    ).fetchone()[0]
    assert new_amount == "999999999999999"  # ON CONFLICT DO UPDATE 로 갱신됨


# ===========================================================================
# 5. disclosure rcept_no 중복 흡수 (TC 3.1.4)
# ===========================================================================
def test_disclosure_rcept_no_dedup(tmp_db, fx_list_multipage):
    """rcept_no 중복 포함 list rows 를 upsert → distinct rcept_no 수와 일치(중복 0)."""
    # Arrange: page1 + page2 합치면 6행이지만 rcept_no distinct 는 5.
    all_rows = fx_list_multipage["page1"] + fx_list_multipage["page2"]
    expected_distinct = fx_list_multipage["distinct_rcept_no"]

    # Act: 두 페이지를 한 번에 upsert_disclosure(중복 rcept_no 포함).
    storage.upsert_disclosure(tmp_db, all_rows)

    # Assert: disclosure_meta 행 수 == distinct rcept_no 수(중복 흡수됨).
    count = tmp_db.execute(
        "SELECT COUNT(*) FROM disclosure_meta"
    ).fetchone()[0]
    distinct = tmp_db.execute(
        "SELECT COUNT(DISTINCT rcept_no) FROM disclosure_meta"
    ).fetchone()[0]
    assert count == expected_distinct
    assert count == distinct  # PK 가 rcept_no 이므로 항상 일치


# ===========================================================================
# 6. 2,620행 일괄 insert — executemany 1회 (TC 5.2.1 / 6.5.2)
# ===========================================================================
def test_bulk_insert_2620_rows(tmp_db, fx_elestock_big):
    """
    2,620행을 한 번에 적재 → staging 행 수 2,620.
    executemany 가 1회 호출되는지(행 단위 execute 반복이 아님) cursor spy 로 검증.

    sqlite3.Connection 은 C 확장 immutable 타입이라 monkeypatch 로 cursor 를
    교체할 수 없다. 대신 connection 을 감싸는 프록시로 cursor()를 가로채,
    반환된 커서의 executemany/execute 를 래핑해 호출을 집계한다.
    """
    # Arrange: 2,620행 생성 + cursor 호출을 집계하는 프록시 연결.
    rows = fx_elestock_big(2620)
    calls = {"executemany": 0, "execute": 0, "last_seq_len": 0}

    class _CursorProxy:
        def __init__(self, cur):
            self._cur = cur

        def executemany(self, sql, seq_of_params):
            seq = list(seq_of_params)
            calls["executemany"] += 1
            calls["last_seq_len"] = len(seq)
            return self._cur.executemany(sql, seq)

        def execute(self, sql, *args, **kwargs):
            if sql.strip().upper().startswith("INSERT"):
                calls["execute"] += 1
            return self._cur.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    class _ConProxy:
        def __init__(self, con):
            self._con = con

        def cursor(self, *a, **kw):
            return _CursorProxy(self._con.cursor(*a, **kw))

        def __getattr__(self, name):
            return getattr(self._con, name)

    # Act: 프록시 연결로 elestock 2,620행 일괄 적재.
    storage.upsert_elestock(_ConProxy(tmp_db), rows)

    # Assert: staging 행 수 = 2,620 + executemany 1회 + 행 단위 INSERT execute 0회.
    count = tmp_db.execute("SELECT COUNT(*) FROM elestock_stage").fetchone()[0]
    assert count == 2620
    assert calls["executemany"] == 1, "일괄 insert 는 executemany 1회여야 한다"
    assert calls["last_seq_len"] == 2620, "executemany 에 2,620행이 한 번에 전달돼야 한다"
    assert calls["execute"] == 0, "행 단위 INSERT execute 반복 금지(대용량 대비)"


# ===========================================================================
# 7. company 17필드 flat upsert
# ===========================================================================
def test_company_upsert_17fields(tmp_db, fx_company_flat):
    """company flat 17필드 dict 를 upsert → 1행, 모든 필드값 일치."""
    # Arrange: fx_company_flat 은 DART 실측 17필드.
    assert len(fx_company_flat) == 17  # 픽스처가 정확히 17필드인지 선검증

    # Act: 단일 company row upsert.
    storage.upsert_company(tmp_db, fx_company_flat)

    # Assert: 정확히 1행 + 각 필드값이 입력과 일치.
    count = tmp_db.execute("SELECT COUNT(*) FROM company").fetchone()[0]
    assert count == 1

    tmp_db.row_factory = sqlite3.Row
    saved = tmp_db.execute(
        "SELECT * FROM company WHERE corp_code=?",
        (fx_company_flat["corp_code"],),
    ).fetchone()
    for key, value in fx_company_flat.items():
        assert saved[key] == value, f"필드 {key} 불일치: {saved[key]!r} != {value!r}"


def test_company_upsert_is_idempotent(tmp_db, fx_company_flat):
    """같은 corp_code company 를 2회 upsert → 1행 유지(PK corp_code 멱등)."""
    # Arrange & Act: 동일 row 2회 적재 + 두 번째엔 ceo_nm 변경.
    storage.upsert_company(tmp_db, fx_company_flat)
    updated = dict(fx_company_flat)
    updated["ceo_nm"] = "신임대표"
    storage.upsert_company(tmp_db, updated)

    # Assert: 1행 유지 + ceo_nm 갱신.
    count = tmp_db.execute("SELECT COUNT(*) FROM company").fetchone()[0]
    assert count == 1
    ceo = tmp_db.execute(
        "SELECT ceo_nm FROM company WHERE corp_code=?",
        (fx_company_flat["corp_code"],),
    ).fetchone()[0]
    assert ceo == "신임대표"


# ===========================================================================
# 8. job_checkpoint 7축 자연키 — 공존/충돌
# ===========================================================================
def test_job_checkpoint_pk_7axis(tmp_db):
    """7축 자연키가 다르면 2행 공존, 같으면 1행(UPSERT)."""
    # Arrange: Unit 자료형으로 7축 단위 2개 정의 — endpoint 만 달라 서로 다른 단위.
    unit_a = storage.Unit(
        endpoint="company", corp_code="00126380",
        bsns_year="", reprt_code="", fs_div="", bgn_de="", end_de="",
    )
    unit_b = storage.Unit(
        endpoint="financials", corp_code="00126380",
        bsns_year="2023", reprt_code="11011", fs_div="CFS", bgn_de="", end_de="",
    )

    def insert_checkpoint(unit, status):
        """7축 자연키 + status 로 job_checkpoint UPSERT(테스트 보조)."""
        tmp_db.execute(
            "INSERT INTO job_checkpoint"
            "(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de, status) "
            "VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de) "
            "DO UPDATE SET status=excluded.status",
            (*unit, status),
        )
        tmp_db.commit()

    # Act: 서로 다른 7축 2개 삽입 → 2행 공존.
    insert_checkpoint(unit_a, "done")
    insert_checkpoint(unit_b, "in_progress")
    count_two = tmp_db.execute("SELECT COUNT(*) FROM job_checkpoint").fetchone()[0]

    # 같은 7축(unit_a) 재삽입 → 1행 유지(충돌 흡수) + status 갱신.
    insert_checkpoint(unit_a, "skipped")
    count_still_two = tmp_db.execute("SELECT COUNT(*) FROM job_checkpoint").fetchone()[0]

    # Assert: 다른 7축은 공존(2행), 같은 7축은 UPSERT(여전히 2행) + status 갱신.
    assert count_two == 2, "서로 다른 7축 단위는 공존해야 한다"
    assert count_still_two == 2, "같은 7축 재삽입은 충돌 흡수(1행 유지)"
    status_a = tmp_db.execute(
        "SELECT status FROM job_checkpoint WHERE endpoint=? AND corp_code=?",
        ("company", "00126380"),
    ).fetchone()[0]
    assert status_a == "skipped"  # UPSERT 로 갱신됨


def test_unit_namedtuple_7axis():
    """Unit 은 7축 NamedTuple(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de)."""
    # Arrange & Act
    unit = storage.Unit(
        endpoint="list", corp_code="00126380",
        bsns_year="", reprt_code="", fs_div="",
        bgn_de="20230101", end_de="20230401",
    )

    # Assert: 7개 필드명 + 미사용 축은 '' 규약.
    assert unit._fields == (
        "endpoint", "corp_code", "bsns_year", "reprt_code", "fs_div", "bgn_de", "end_de",
    )
    assert unit.bsns_year == ""  # 미사용 축은 빈 문자열
    assert unit.bgn_de == "20230101"


# ===========================================================================
# 9. api_call_log 컬럼 완전성 (TC 7.6)
# ===========================================================================
def test_api_call_log_columns(tmp_db):
    """api_call_log 에 관측 컬럼 7종이 모두 존재한다(PRAGMA table_info)."""
    # Arrange: NFR-2 관측성 — 게이트웨이 반환 메타가 그대로 기록돼야 한다.
    required = {
        "endpoint", "params_hash", "status",
        "http_status", "elapsed_ms", "bytes", "called_at",
    }

    # Act: PRAGMA table_info 로 실제 컬럼명을 수집한다.
    cols = {row[1] for row in tmp_db.execute("PRAGMA table_info('api_call_log')").fetchall()}

    # Assert: 7개 관측 컬럼이 모두 존재한다.
    assert required.issubset(cols), f"누락 컬럼: {required - cols}"
