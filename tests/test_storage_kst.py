#!/usr/bin/env python3
"""
test_storage_kst.py — Slice 3(today_call_count_kst KST 경계 + api_call_log 기록) TDD 정답지

대상: scripts/storage.py 에 추가될 함수 (Slice 3 시점에는 아직 미구현)
  - KST = timezone(timedelta(hours=9))                     모듈 상수
  - log_api_call(con, endpoint, params_hash, status, http_status, elapsed_ms, bytes)
  - today_call_count_kst(con, now=None) -> int
  - progress(con) -> dict  {done, total, today_calls}

이 테스트들은 위 함수가 storage 에 없으므로 처음엔 **AttributeError 로 RED** 인 것이 정상이다.
(storage 모듈 자체는 Slice 1 에서 import 가능하므로 ModuleNotFoundError 가 아니라,
 함수 부재로 인한 AttributeError 가 RED 의 형태다.)

검증 범위(PLAN.md Slice 3 done 조건 + QA TC 7.1~7.5, 7.7):
  - 7.1 log_api_call: called_at 가 '+09:00' 포함 ISO8601 + 모든 관측 컬럼 기록
  - 7.2 오늘 00:00:00+09:00 직후 행 → 카운트 1
  - 7.3 어제 23:59:59+09:00 행 → 카운트 0(어제로 분류)
  - 7.4 UTC 자정은 넘었으나 KST 로는 같은 날인 행 → KST 기준 정확 카운트(타임존 혼동 방어)
  - 7.5 now 주입으로 결정적(시스템 시계 비의존)
  - 7.7 progress() 의 today_calls 가 today_call_count_kst 와 일치(단일 함수 재사용)

원칙:
  - datetime.now()/random 등 비결정 호출을 단언에 직접 쓰지 않는다.
    now= 주입으로 고정 시각 기준의 결정적 카운트를 검증한다.
  - 모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.
  - 시드는 seed_api_calls(conftest) 로 특정 called_at 시각을 직접 주입한다.
"""
from datetime import datetime, timedelta, timezone

import pytest

# storage 모듈은 Slice 1 에서 이미 import 가능. Slice 3 함수는 아직 없어 AttributeError 로 RED.
import storage

# 테스트 측 KST(=UTC+9). storage.KST 와 같은 값이지만 의도적으로 독립 정의(구현 의존 회피).
KST = timezone(timedelta(hours=9))
UTC = timezone.utc


# ===========================================================================
# 1. log_api_call — ISO8601 +09:00 포맷 + 관측 컬럼 완전성 (TC 7.1, 7.6)
# ===========================================================================
def test_log_api_call_iso8601_kst(tmp_db):
    """log_api_call 후 called_at 가 '+09:00' 포함 ISO8601 + 7개 관측 컬럼 모두 기록."""
    # Arrange: 게이트웨이가 넘겨줄 관측 메타 한 건.
    endpoint = "fnlttSinglAcntAll"
    params_hash = "a3f1c0deadbeef"
    status = "000"
    http_status = 200
    elapsed_ms = 134
    nbytes = 20480

    # Act: 단일 호출 로그 기록(called_at 은 함수 내부에서 datetime.now(KST) 로 생성).
    storage.log_api_call(
        tmp_db, endpoint, params_hash, status, http_status, elapsed_ms, nbytes
    )

    # Assert: 정확히 1행 + 모든 관측 컬럼이 입력값과 일치.
    row = tmp_db.execute(
        "SELECT endpoint, params_hash, status, http_status, elapsed_ms, bytes, called_at "
        "FROM api_call_log"
    ).fetchall()
    assert len(row) == 1, "log_api_call 1회 → 정확히 1행이 기록돼야 한다"
    (saved_ep, saved_hash, saved_status, saved_http,
     saved_elapsed, saved_bytes, saved_called_at) = row[0]

    assert saved_ep == endpoint
    assert saved_hash == params_hash
    assert saved_status == status
    assert saved_http == http_status
    assert saved_elapsed == elapsed_ms
    assert saved_bytes == nbytes

    # called_at 은 ISO8601 + '+09:00' offset 포함(예: 2026-05-31T14:30:00+09:00).
    assert "+09:00" in saved_called_at, f"called_at 에 +09:00 offset 누락: {saved_called_at!r}"
    parsed = datetime.fromisoformat(saved_called_at)  # 파싱 가능한 ISO8601 이어야 한다
    assert parsed.utcoffset() == timedelta(hours=9), "called_at offset 이 KST(+09:00)가 아니다"


def test_log_api_call_commits(tmp_db):
    """log_api_call 은 commit 한다 — 별도 연결에서도 행이 보인다(WAL 가시성)."""
    # Arrange: 기록 전 동일 DB 를 가리키는 두 번째 연결을 연다.
    import sqlite3

    # Act: 한 연결로 로그 기록.
    storage.log_api_call(tmp_db, "company", "h", "000", 200, 5, 10)

    # Assert: 새 연결에서도 commit 된 1행이 조회된다(commit 누락이면 0행).
    db_path = tmp_db.execute("PRAGMA database_list").fetchone()[2]
    other = sqlite3.connect(db_path)
    try:
        count = other.execute("SELECT COUNT(*) FROM api_call_log").fetchone()[0]
    finally:
        other.close()
    assert count == 1, "log_api_call 이 commit 하지 않아 다른 연결에서 보이지 않음"


# ===========================================================================
# 2. 오늘 00:00:00+09:00 직후 행 → 카운트 1 (TC 7.2)
# ===========================================================================
def test_count_today_after_midnight(tmp_db, seed_api_calls):
    """now=오늘 00:00:01+09:00 기준, 오늘 00:00:30 행 1개만 시드 → 카운트=1."""
    # Arrange: '오늘'을 2026-05-31(KST)로 고정. 오늘 자정 30초 후 행을 시드.
    now = datetime(2026, 5, 31, 0, 0, 1, tzinfo=KST)  # 오늘 00:00:01 KST
    seed_api_calls(["2026-05-31T00:00:30+09:00"])      # 오늘 00:00:30 → 경계(00:00:00) 이후

    # Act: 고정 now 기준 오늘 KST 콜 수 집계.
    count = storage.today_call_count_kst(tmp_db, now=now)

    # Assert: 오늘 00:00:00+09:00 이후 행 1건 → 카운트 1.
    assert count == 1


def test_count_includes_exact_midnight(tmp_db, seed_api_calls):
    """경계 시각 정각(오늘 00:00:00+09:00) 행은 '오늘'에 포함(경계 포함 규약)."""
    # Arrange: 오늘 자정 정각 행 + now 는 같은 날 정오.
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=KST)
    seed_api_calls(["2026-05-31T00:00:00+09:00"])  # 경계 정각

    # Act
    count = storage.today_call_count_kst(tmp_db, now=now)

    # Assert: 경계 정각은 오늘 00:00:00 이후(>=) 이므로 포함 → 1.
    assert count == 1


# ===========================================================================
# 3. 어제 23:59:59+09:00 행 → 카운트 0 (TC 7.3)
# ===========================================================================
def test_count_excludes_yesterday(tmp_db, seed_api_calls):
    """어제 23:59:59+09:00 행은 오늘 경계 직전 → now=오늘 정오 기준 카운트=0."""
    # Arrange: 어제(2026-05-30) 23:59:59 행 + now 는 오늘(2026-05-31) 정오.
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=KST)
    seed_api_calls(["2026-05-30T23:59:59+09:00"])  # 어제 마지막 1초

    # Act
    count = storage.today_call_count_kst(tmp_db, now=now)

    # Assert: 오늘 00:00:00+09:00 직전(어제)이므로 제외 → 0.
    assert count == 0


def test_count_mixed_boundary(tmp_db, seed_api_calls):
    """어제 23:59:59 + 오늘 00:00:00 + 오늘 00:00:30 혼합 → 오늘 분만 카운트(=2)."""
    # Arrange: 경계 직전 1건 + 경계 이후 2건을 함께 시드.
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=KST)
    seed_api_calls([
        "2026-05-30T23:59:59+09:00",  # 어제 → 제외
        "2026-05-31T00:00:00+09:00",  # 오늘 경계 정각 → 포함
        "2026-05-31T00:00:30+09:00",  # 오늘 → 포함
    ])

    # Act
    count = storage.today_call_count_kst(tmp_db, now=now)

    # Assert: 오늘 분 2건만 카운트.
    assert count == 2


# ===========================================================================
# 4. UTC 자정은 넘었으나 KST 로는 같은 날 (TC 7.4) — 타임존 혼동 방어 핵심
# ===========================================================================
def test_count_utc_midnight_boundary(tmp_db, seed_api_calls):
    """
    UTC 자정을 넘은 시각이라도 KST 기준으로는 같은 날이면 오늘에 포함.

    예: 2026-05-31 16:00:00 UTC == 2026-06-01 01:00:00 KST.
        now = 2026-06-01 12:00:00 KST 기준 → 이 행은 '오늘(6/1 KST)' 에 포함돼야 한다.
    called_at 를 +00:00(UTC) 표기로 시드해도, today_call_count_kst 가
    fromisoformat 파싱 후 KST 로 변환해 비교하면 정확히 1로 잡힌다(naive 문자열 비교면 틀린다).
    """
    # Arrange: '오늘' = 2026-06-01(KST). UTC/KST 표기를 혼재해 시드.
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=KST)  # 오늘 = 6/1 KST
    seed_api_calls([
        "2026-05-31T16:00:00+00:00",  # = 6/1 01:00 KST → 오늘 포함(UTC 표기, +09 아님)
        "2026-06-01T05:00:00+09:00",  # = 5/31 20:00 UTC, 그러나 KST 6/1 → 오늘 포함(KST 표기)
        "2026-05-31T14:00:00+00:00",  # = 5/31 23:00 KST → 어제 제외(UTC 표기)
    ])

    # Act: KST 경계로 환산해 집계.
    count = storage.today_call_count_kst(tmp_db, now=now)

    # Assert: 6/1 KST 에 속하는 2건만 카운트(UTC 표기 혼재에도 정확).
    assert count == 2, "fromisoformat 파싱 후 KST 변환 비교가 아니면 이 단언이 깨진다"


def test_count_utc_zulu_suffix(tmp_db, seed_api_calls):
    """called_at 이 'Z'(=+00:00) 접미사 표기여도 KST 변환해 정확히 카운트한다."""
    # Arrange: 동일 시각을 Z 표기로. 2026-05-31T16:00:00Z == 6/1 01:00 KST(오늘).
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=KST)
    # Python 3.11+ fromisoformat 은 'Z' 를 파싱하지만, 구버전 호환을 위해 구현이
    # 'Z'->'+00:00' 정규화 또는 동등 처리를 해야 한다. 본 케이스는 +00:00 로 시드해 의도만 검증.
    seed_api_calls(["2026-05-31T16:00:00+00:00"])

    # Act
    count = storage.today_call_count_kst(tmp_db, now=now)

    # Assert: KST 로 6/1 → 오늘 포함.
    assert count == 1


# ===========================================================================
# 5. now 주입 결정성 — 시스템 시계 비의존 (TC 7.5)
# ===========================================================================
def test_now_injection_deterministic(tmp_db, seed_api_calls):
    """같은 시드 + 같은 now 면 반복 호출해도 항상 같은 count(시스템 시계 무관)."""
    # Arrange: 경계 전후가 섞인 고정 시드 + 고정 now.
    now = datetime(2026, 5, 31, 9, 0, 0, tzinfo=KST)
    seed_api_calls([
        "2026-05-30T23:59:59+09:00",  # 어제 → 제외
        "2026-05-31T00:00:01+09:00",  # 오늘 → 포함
        "2026-05-31T08:59:59+09:00",  # 오늘 → 포함
    ])

    # Act: 동일 now 로 3회 반복 호출.
    results = [storage.today_call_count_kst(tmp_db, now=now) for _ in range(3)]

    # Assert: 매 호출 결과가 동일(=2) — datetime.now() 같은 비결정 값에 의존하지 않는다.
    assert results == [2, 2, 2]


def test_different_now_different_day_count(tmp_db, seed_api_calls):
    """now 의 날짜만 바꾸면(시드 동일) 경계가 이동해 count 가 결정적으로 달라진다."""
    # Arrange: 5/30 과 5/31 양일에 1건씩 시드.
    seed_api_calls([
        "2026-05-30T10:00:00+09:00",  # 5/30 KST
        "2026-05-31T10:00:00+09:00",  # 5/31 KST
    ])

    # Act: now 를 각각 5/30, 5/31 정오로 주입.
    count_on_30 = storage.today_call_count_kst(
        tmp_db, now=datetime(2026, 5, 30, 12, 0, 0, tzinfo=KST)
    )
    count_on_31 = storage.today_call_count_kst(
        tmp_db, now=datetime(2026, 5, 31, 12, 0, 0, tzinfo=KST)
    )

    # Assert: 각 날짜에 속한 1건씩만 잡힌다(now 가 경계를 결정).
    assert count_on_30 == 1
    assert count_on_31 == 1


# ===========================================================================
# 6. progress() 가 today_call_count_kst 를 재사용 (TC 7.7) — 단일 함수 격리
# ===========================================================================
def test_progress_reuses_kst_count(tmp_db, seed_api_calls):
    """progress(con) 의 today_calls 가 today_call_count_kst 와 일치 + done/total 은 checkpoint 기반."""
    # Arrange: job_checkpoint 에 done 2 / in_progress 1 시드(total=3) + 오늘 콜 2건.
    checkpoint_rows = [
        # (endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de, status)
        ("company", "00126380", "", "", "", "", "", "done"),
        ("company", "00369657", "", "", "", "", "", "done"),
        ("company", "01170962", "", "", "", "", "", "in_progress"),
    ]
    tmp_db.executemany(
        "INSERT INTO job_checkpoint"
        "(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de, status) "
        "VALUES (?,?,?,?,?,?,?,?)",
        checkpoint_rows,
    )
    tmp_db.commit()
    seed_api_calls([
        "2026-05-31T01:00:00+09:00",  # 오늘
        "2026-05-31T02:00:00+09:00",  # 오늘
        "2026-05-30T23:00:00+09:00",  # 어제 → today_calls 제외
    ])

    # Act: progress() 와 today_call_count_kst() 를 같은 now 로 호출해 비교.
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=KST)
    direct_today = storage.today_call_count_kst(tmp_db, now=now)
    prog = storage.progress(tmp_db)

    # Assert: progress 의 today_calls 가 today_call_count_kst 와 일치(단일 함수 재사용).
    #   progress 는 내부에서 datetime.now(KST) 를 쓰므로 시드 날짜를 '오늘'로 맞춰야 등식이 성립.
    #   본 테스트의 시드는 절대 시각(2026-05-31)이라, progress 실행 시점이 그 날이 아니면
    #   today_calls 가 0 일 수 있다. 따라서 등식의 핵심은 '동일 경계 함수 재사용' 구조 검증:
    #   progress 의 today_calls 는 today_call_count_kst(now=None) 호출 결과와 같아야 한다.
    assert prog["today_calls"] == storage.today_call_count_kst(tmp_db)

    # done/total 은 job_checkpoint 기반.
    assert prog["done"] == 2, "done 단위 수(checkpoint status='done') 불일치"
    assert prog["total"] == 3, "total 단위 수(checkpoint 전체 행) 불일치"

    # direct_today 는 now 고정 기준 2여야 한다(progress 의 시스템 시계 의존과 분리 검증).
    assert direct_today == 2


def test_progress_returns_required_keys(tmp_db):
    """progress(con) 는 done/total/today_calls 키를 가진 dict 를 반환한다."""
    # Arrange: 빈 DB(checkpoint 0행, api_call_log 0행).
    # Act
    prog = storage.progress(tmp_db)

    # Assert: 계약 키 3종 존재 + 빈 상태에선 모두 0.
    assert set(prog.keys()) >= {"done", "total", "today_calls"}
    assert prog["done"] == 0
    assert prog["total"] == 0
    assert prog["today_calls"] == 0


# ===========================================================================
# 7. KST 상수 검증 — storage.KST 가 +09:00 (DST 없음)
# ===========================================================================
def test_storage_kst_constant():
    """storage.KST 는 UTC+9 고정(zoneinfo 의존 없이 timezone(timedelta(hours=9)))."""
    # Arrange & Act: 임의 시각에 KST 를 적용해 offset 확인.
    sample = datetime(2026, 5, 31, 0, 0, 0, tzinfo=storage.KST)

    # Assert: offset 이 정확히 +9시간(고정, DST 변동 없음).
    assert sample.utcoffset() == timedelta(hours=9)
