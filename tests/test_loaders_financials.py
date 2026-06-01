#!/usr/bin/env python3
"""
test_loaders_financials.py — Slice 4(financials loader, CFS/OFS Long 정규화) TDD 정답지

대상: scripts/loaders.py 에 추가될 예정 함수들.
  - parse_financials(rows, fs_div) -> list[stage_row]
      게이트웨이 rows(list형 Long)를 financials_stage 6축 PK row 로 정규화.
      account_id 빈값이면 보조키(예: f"_ord{ord}")로 대체해 PK 충돌을 방지하고,
      fs_div 인자를 각 row 에 채운다(CFS/OFS 는 엔드포인트 파라미터라 rows 엔 없다).
  - load_financials_unit(con, client, unit, raw_dir) -> status
      4단계 적재(checkpoint_in_progress → client.get(fnlttSinglAcntAll) → write_raw_atomic
      → parse_financials → upsert_financials → checkpoint_done).
      status=000 → done, 013 → checkpoint_skipped 후 "skipped" 반환.
      log_api_call 도 호출한다. 반환은 결과 status 문자열.

Slice 4 시점에는 scripts/loaders.py 가 아직 없으므로, 이 모듈을 import 하는 순간
ModuleNotFoundError 로 실패(RED)하는 것이 정상이다.

검증 범위(PLAN.md Slice 4 done 조건 + QA TC 4.1.1/4.1.2/4.1.4/4.2.1/4.3.1/4.3.5/4.3.6):
  - TC 4.1.1: 단위 적재 4단계(in_progress→raw→stage UPSERT→done), ACL+1, MCC=1
  - TC 4.1.2/AC-3: 삼성 CFS 행>0
  - TC 4.1.4/AC-3: 리노 CFS=013(skipped, 행0) + OFS=000(행>0)
  - TC 4.2.1/AC-5: 같은 단위 raw 2회 reprocess → stage 행 수 불변(6축 PK UPSERT), 2회차 MCC=0
  - TC 4.3.1: 013 → skipped, stage 행 0, 재실행 시 재호출 안 함
  - account_id 빈값 PK 충돌 방지(보조키 정규화)
  - parse_financials Long 정규화(6축 PK + 금액 컬럼 + fs_div 인자 주입)

모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.
실 HTTP 는 발생하지 않는다 — DartClient.get() 은 make_mock_client 픽스처로 목킹한다.

mock 검증 약어:
  - MCC = len(client.calls)              : DartClient.get mock 호출 수(resume·멱등 검증 핵심)
  - CP  = job_checkpoint.status          : 단위 7축 자연키별 상태
  - ACL = api_call_log 행 수             : 관측 로그(호출 1건당 +1)
  - stage = financials_stage 행 수
"""
import storage

# loaders 는 conftest.py 가 sys.path 에 추가한 scripts/ 에서 import.
# Slice 4 시점에는 loaders.py 가 아직 없어 이 import 자체가 ModuleNotFoundError → RED.
import loaders


# ===========================================================================
# 공통 헬퍼 — Unit 정의 / checkpoint·stage 조회 / raw 경로 규약
#   raw 경로 규약: raw_dir / "<corp>_<year>_<reprt>_<fs_div>.json"
# ===========================================================================
def _unit(corp_code, bsns_year="2023", reprt_code="11011", fs_div="CFS"):
    """재무 단위(7축). endpoint=fnlttSinglAcntAll 고정, 날짜축은 미사용('')."""
    return storage.Unit(
        endpoint="fnlttSinglAcntAll",
        corp_code=corp_code,
        bsns_year=bsns_year,
        reprt_code=reprt_code,
        fs_div=fs_div,
    )


def _checkpoint_status(con, unit):
    """해당 7축 단위 job_checkpoint.status(없으면 None)."""
    row = con.execute(
        "SELECT status FROM job_checkpoint "
        "WHERE endpoint=? AND corp_code=? AND bsns_year=? AND reprt_code=? "
        "AND fs_div=? AND bgn_de=? AND end_de=?",
        tuple(unit),
    ).fetchone()
    return row[0] if row else None


def _stage_count(con, corp_code, fs_div=None):
    """financials_stage 에서 corp(+선택 fs_div) 행 수."""
    if fs_div is None:
        return con.execute(
            "SELECT COUNT(*) FROM financials_stage WHERE corp_code=?",
            (corp_code,),
        ).fetchone()[0]
    return con.execute(
        "SELECT COUNT(*) FROM financials_stage WHERE corp_code=? AND fs_div=?",
        (corp_code, fs_div),
    ).fetchone()[0]


def _acl_count(con):
    """api_call_log 행 수(ACL)."""
    return con.execute("SELECT COUNT(*) FROM api_call_log").fetchone()[0]


def _expected_raw_path(raw_dir, unit):
    """raw 경로 규약: raw_dir/<corp>_<year>_<reprt>_<fs_div>.json."""
    return (
        raw_dir
        / f"{unit.corp_code}_{unit.bsns_year}_{unit.reprt_code}_{unit.fs_div}.json"
    )


# ===========================================================================
# 1. test_load_financials_unit_success (TC 4.1.1)
#    mock get status=000 + rows → in_progress→raw 생성→stage UPSERT→CP=done. MCC=1, ACL+1.
# ===========================================================================
def test_load_financials_unit_success(tmp_db, tmp_path, fx_samsung_cfs_rows, make_mock_client):
    """
    TC 4.1.1: 단위(year×reprt×fs_div) status=000 주입 →
      in_progress → raw 원자 저장 → financials_stage UPSERT(PK 6축) → CP=done.
      ACL +1, MCC=1.
    """
    # Arrange: 삼성 CFS 단위 + status=000 응답 mock + raw 디렉토리.
    unit = _unit("00126380", fs_div="CFS")
    raw_dir = tmp_path / "raw" / "fnlttSinglAcntAll"
    client = make_mock_client({"status": "000", "rows": fx_samsung_cfs_rows})
    acl_before = _acl_count(tmp_db)

    # Act: 단위 적재.
    result = loaders.load_financials_unit(tmp_db, client, unit, raw_dir)

    # Assert: 반환 status, CP=done, raw 파일 생성, stage 적재, MCC=1, ACL+1.
    assert result == "done", "status=000 단위는 done 으로 종결되어야 한다"
    assert _checkpoint_status(tmp_db, unit) == "done", "CP=done 이어야 한다"
    assert _expected_raw_path(raw_dir, unit).exists(), (
        "raw 파일이 raw_dir/<corp>_<year>_<reprt>_<fs_div>.json 규약으로 생성돼야 한다"
    )
    assert _stage_count(tmp_db, "00126380", "CFS") == len(fx_samsung_cfs_rows), (
        "financials_stage 에 rows 전부가 UPSERT 돼야 한다"
    )
    assert len(client.calls) == 1, "성공 단위는 get 1회만 호출(MCC=1)"
    assert _acl_count(tmp_db) == acl_before + 1, "호출 1건당 api_call_log +1(ACL)"


# ===========================================================================
# 2. test_samsung_cfs_rows_exist (TC 4.1.2 / AC-3)
#    삼성 CFS rows → financials_stage 에 fs_div=CFS 행>0.
# ===========================================================================
def test_samsung_cfs_rows_exist(tmp_db, tmp_path, fx_samsung_cfs_rows, make_mock_client):
    """
    TC 4.1.2 / AC-3: 삼성(00126380) CFS 적재 후
    financials_stage 에서 corp=삼성, fs_div=CFS 행 수 > 0.
    """
    # Arrange: 삼성 CFS 단위 + 실측 CFS rows mock.
    unit = _unit("00126380", fs_div="CFS")
    raw_dir = tmp_path / "raw" / "fnlttSinglAcntAll"
    client = make_mock_client({"status": "000", "rows": fx_samsung_cfs_rows})

    # Act: 적재.
    loaders.load_financials_unit(tmp_db, client, unit, raw_dir)

    # Assert: 삼성 CFS 행이 0보다 크다(AC-3 — CFS 존재 분기).
    cfs_rows = _stage_count(tmp_db, "00126380", "CFS")
    assert cfs_rows > 0, "삼성 CFS 적재 후 financials_stage fs_div=CFS 행>0 이어야 한다(AC-3)"


# ===========================================================================
# 3. test_rino_cfs_skipped_ofs_loaded (TC 4.1.4 / AC-3)
#    리노 CFS=013(skipped, 행0) + OFS=000(행>0). 두 단위 각각 load.
# ===========================================================================
def test_rino_cfs_skipped_ofs_loaded(tmp_db, tmp_path, fx_rino_ofs_rows, make_mock_client):
    """
    TC 4.1.4 / AC-3: 리노공업(00369657) — CFS 는 013(데이터없음 → skipped, 행0),
    OFS 는 000(행>0). 같은 (year,reprt)에 CFS·OFS 각각 독립 단위로 적재.
      → CFS 단위 CP=skipped & stage CFS 행=0; OFS 단위 CP=done & stage OFS 행>0.
    """
    # Arrange: 두 단위 + 각각의 mock(CFS=013 rows=[], OFS=000 rows).
    raw_dir = tmp_path / "raw" / "fnlttSinglAcntAll"
    cfs_unit = _unit("00369657", fs_div="CFS")
    ofs_unit = _unit("00369657", fs_div="OFS")
    cfs_client = make_mock_client({"status": "013", "rows": []})
    ofs_client = make_mock_client({"status": "000", "rows": fx_rino_ofs_rows})

    # Act: CFS(013) → OFS(000) 순서로 각각 독립 적재.
    cfs_result = loaders.load_financials_unit(tmp_db, cfs_client, cfs_unit, raw_dir)
    ofs_result = loaders.load_financials_unit(tmp_db, ofs_client, ofs_unit, raw_dir)

    # Assert: CFS 는 skipped(행0), OFS 는 done(행>0) — 한쪽 013이어도 다른 쪽 적재됨(독립).
    assert cfs_result == "skipped", "리노 CFS 013 → skipped 반환"
    assert _checkpoint_status(tmp_db, cfs_unit) == "skipped", "CFS 단위 CP=skipped"
    assert _stage_count(tmp_db, "00369657", "CFS") == 0, "CFS 013 → financials_stage 행 0"

    assert ofs_result == "done", "리노 OFS 000 → done 반환"
    assert _checkpoint_status(tmp_db, ofs_unit) == "done", "OFS 단위 CP=done"
    assert _stage_count(tmp_db, "00369657", "OFS") > 0, "OFS 000 → financials_stage 행>0(AC-3)"


# ===========================================================================
# 4. test_financials_idempotent_reprocess (TC 4.2.1 / AC-5)
#    같은 단위 raw 2회 처리 → stage 행 수 불변(6축 PK UPSERT).
#    2회차는 recover_unit "reprocess" 라 client.get 미호출(MCC=0).
# ===========================================================================
def test_financials_idempotent_reprocess(tmp_db, tmp_path, fx_samsung_cfs_rows, make_mock_client):
    """
    TC 4.2.1 / AC-5: 같은 재무 단위를 2회 적재해도 financials_stage 행 수가 불변(중복 0).
    1회차는 정상 done(MCC=1). 그 후 단위를 강제로 in_progress 로 되돌리면(crash 모사),
    raw 파일이 존재하므로 recover_unit 이 "reprocess" → 2회차는 API 재호출 없이(MCC=0)
    raw 에서 2~4단계만 재수행한다. 6축 PK UPSERT 이므로 행 수는 1회차와 동일.
    """
    # Arrange: 단위 + 1회차 정상 적재(done, MCC=1).
    unit = _unit("00126380", fs_div="CFS")
    raw_dir = tmp_path / "raw" / "fnlttSinglAcntAll"
    client1 = make_mock_client({"status": "000", "rows": fx_samsung_cfs_rows})
    loaders.load_financials_unit(tmp_db, client1, unit, raw_dir)
    count_after_first = _stage_count(tmp_db, "00126380", "CFS")
    assert count_after_first == len(fx_samsung_cfs_rows)  # 전제 보강

    # crash 모사: done → in_progress 로 강제 되돌림(raw 파일은 디스크에 그대로 존재).
    storage.checkpoint_in_progress(
        tmp_db, unit, str(_expected_raw_path(raw_dir, unit))
    )
    assert storage.recover_unit(tmp_db, unit) == "reprocess"  # 전제: raw 존재 → reprocess

    # Act: 2회차 적재. reprocess 경로라 get 미호출이어야 한다.
    client2 = make_mock_client({"status": "000", "rows": fx_samsung_cfs_rows})
    loaders.load_financials_unit(tmp_db, client2, unit, raw_dir)

    # Assert: stage 행 수 불변(중복 0) + 2회차 MCC=0(API 재호출 없음) + 최종 done.
    assert _stage_count(tmp_db, "00126380", "CFS") == count_after_first, (
        "6축 PK UPSERT 이므로 reprocess 후에도 stage 행 수가 불변이어야 한다(멱등)"
    )
    assert len(client2.calls) == 0, "reprocess(raw 존재)는 API 재호출 없이 처리(MCC=0)"
    assert _checkpoint_status(tmp_db, unit) == "done", "reprocess 후 최종 CP=done"


# ===========================================================================
# 5. test_013_marks_skipped (TC 4.3.1)
#    status=013 → checkpoint_skipped, stage 행 0, 재실행 시 skipped 라 재호출 안 함.
# ===========================================================================
def test_013_marks_skipped(tmp_db, tmp_path, make_mock_client):
    """
    TC 4.3.1: status=013(데이터없음) 단위 →
      CP=skipped, financials_stage 행 0.
      재실행 시 단위가 이미 skipped 라 API 재호출 안 함(MCC=0, 콜 낭비 방지).
    """
    # Arrange: 단위 + 013 응답 mock.
    unit = _unit("00126380", fs_div="OFS")
    raw_dir = tmp_path / "raw" / "fnlttSinglAcntAll"
    client = make_mock_client({"status": "013", "rows": []})

    # Act (1회차): 013 단위 적재.
    result = loaders.load_financials_unit(tmp_db, client, unit, raw_dir)

    # Assert: skipped 반환 + CP=skipped + stage 행 0 + MCC=1(1회차는 호출 발생).
    assert result == "skipped", "013 → skipped 반환"
    assert _checkpoint_status(tmp_db, unit) == "skipped", "013 → CP=skipped"
    assert _stage_count(tmp_db, "00126380", "OFS") == 0, "013 단위는 financials_stage 행 0"
    assert len(client.calls) == 1, "1회차 013 단위는 get 1회 호출"

    # Act (2회차): 이미 skipped 인 단위 재실행 → 재호출 금지(MCC=0).
    client2 = make_mock_client({"status": "013", "rows": []})
    loaders.load_financials_unit(tmp_db, client2, unit, raw_dir)

    # Assert: 재실행 시 skipped 라 API 미호출.
    assert len(client2.calls) == 0, "skipped 단위 재실행 시 API 재호출 안 함(MCC=0)"
    assert _checkpoint_status(tmp_db, unit) == "skipped", "재실행 후에도 CP=skipped 유지"


# ===========================================================================
# 6. test_account_id_empty_no_pk_collision
#    account_id 빈값 rows 2건(같은 sj_div, 다른 ord) → PK 충돌 없이 2행 적재.
# ===========================================================================
def test_account_id_empty_no_pk_collision(tmp_db, tmp_path, make_mock_client):
    """
    account_id 가 빈값인 rows 2건(같은 sj_div=BS, 서로 다른 ord)을 parse_financials 가
    보조키로 정규화해 6축 PK 충돌 없이 2행 모두 적재한다.
    (빈 account_id 가 둘 다 "" 그대로면 6축 PK 가 동일해져 1행으로 덮어써지는 결함을 잡는다.)
    """
    # Arrange: account_id 빈값 2건(sj_div 동일, ord 만 다름) — 게이트웨이 rows 형(fs_div 미포함).
    rows = [
        {
            "corp_code": "00126380",
            "bsns_year": "2023",
            "reprt_code": "11011",
            "rcept_no": "20240315000123",
            "sj_div": "BS",
            "sj_nm": "재무상태표",
            "account_id": "",                # 빈 account_id (#1)
            "account_nm": "기타자산A",
            "account_detail": "-",
            "thstrm_nm": "제 55 기",
            "thstrm_amount": "1000",
            "frmtrm_nm": "제 54 기",
            "frmtrm_amount": "900",
            "bfefrmtrm_nm": "제 53 기",
            "bfefrmtrm_amount": "800",
            "ord": "10",
            "currency": "KRW",
        },
        {
            "corp_code": "00126380",
            "bsns_year": "2023",
            "reprt_code": "11011",
            "rcept_no": "20240315000123",
            "sj_div": "BS",
            "sj_nm": "재무상태표",
            "account_id": "",                # 빈 account_id (#2, 같은 sj_div / 다른 ord)
            "account_nm": "기타자산B",
            "account_detail": "-",
            "thstrm_nm": "제 55 기",
            "thstrm_amount": "2000",
            "frmtrm_nm": "제 54 기",
            "frmtrm_amount": "1900",
            "bfefrmtrm_nm": "제 53 기",
            "bfefrmtrm_amount": "1800",
            "ord": "11",
            "currency": "KRW",
        },
    ]
    unit = _unit("00126380", fs_div="CFS")
    raw_dir = tmp_path / "raw" / "fnlttSinglAcntAll"
    client = make_mock_client({"status": "000", "rows": rows})

    # Act: 적재(parse_financials 가 빈 account_id 를 보조키로 정규화).
    loaders.load_financials_unit(tmp_db, client, unit, raw_dir)

    # Assert: 같은(빈) account_id 2건이 row_idx 로 분리돼 손실 없이 2행 모두 적재된다.
    #   (PK 가 row_idx 이므로 account_id 가 같아도/빈값이어도 행이 덮어써지지 않는다.
    #    실데이터의 SCE 자본변동표처럼 같은 계정코드가 반복되는 케이스의 손실 방지.)
    assert _stage_count(tmp_db, "00126380", "CFS") == 2, (
        "같은(빈) account_id 2건이 row_idx 로 분리돼 2행 모두 적재돼야 한다(손실 0)"
    )
    stored = [
        (r[0], r[1])
        for r in tmp_db.execute(
            "SELECT row_idx, account_nm FROM financials_stage "
            "WHERE corp_code=? AND fs_div=? ORDER BY row_idx",
            ("00126380", "CFS"),
        )
    ]
    row_idxs = [s[0] for s in stored]
    assert len(set(row_idxs)) == 2, "row_idx 2개가 서로 달라야 한다(PK 분리)"
    # 두 행이 원본 계정명을 그대로 보존(덮어쓰기로 한 행이 사라지지 않음).
    assert {s[1] for s in stored} == {"기타자산A", "기타자산B"}, (
        "같은 account_id 라도 두 행(기타자산A/B)이 모두 보존돼야 한다"
    )


# ===========================================================================
# 7. test_parse_financials_long_format
#    parse_financials 가 6축 PK 필드 + 금액 컬럼을 정규화하고 fs_div 인자를 채운다.
# ===========================================================================
def test_parse_financials_long_format(fx_samsung_cfs_rows):
    """
    parse_financials(rows, fs_div) 는 게이트웨이 Long rows 를 financials_stage stage_row 로
    정규화한다.
      - 6축 PK 필드(corp_code, bsns_year, reprt_code, fs_div, sj_div, account_id) 보유
      - fs_div 인자가 각 row 에 채워짐(게이트웨이 rows 엔 fs_div 가 없음)
      - 금액 컬럼(thstrm/frmtrm/bfefrmtrm_amount) 보존
      - 행 수 보존(입력 rows == 출력 rows)
    """
    # Arrange: 게이트웨이 rows(fs_div 없음) + 주입할 fs_div.
    rows = fx_samsung_cfs_rows
    assert "fs_div" not in rows[0], "전제: 게이트웨이 rows 에는 fs_div 가 없다(엔드포인트 파라미터)"

    # Act: CFS 로 정규화.
    parsed = loaders.parse_financials(rows, "CFS")

    # Assert: 행 수 보존 + 6축 PK 필드 + fs_div 주입 + 금액 컬럼 보존.
    assert len(parsed) == len(rows), "정규화는 행 수를 보존해야 한다(Long→Long)"
    pk_fields = ("corp_code", "bsns_year", "reprt_code", "fs_div", "sj_div", "account_id")
    first = parsed[0]
    for field in pk_fields:
        assert field in first, f"정규화 row 에 6축 PK 필드 '{field}' 가 있어야 한다"
    assert all(r["fs_div"] == "CFS" for r in parsed), (
        "fs_div 인자가 모든 row 에 채워져야 한다(게이트웨이 rows 엔 없으므로 loader 가 주입)"
    )
    for amount_col in ("thstrm_amount", "frmtrm_amount", "bfefrmtrm_amount"):
        assert amount_col in first, f"금액 컬럼 '{amount_col}' 가 보존돼야 한다"
    # 원본 첫 행과 금액·계정명이 일치(정규화가 값을 훼손하지 않음).
    assert first["thstrm_amount"] == rows[0]["thstrm_amount"], "금액 값이 보존돼야 한다"
    assert first["account_nm"] == rows[0]["account_nm"], "계정명이 보존돼야 한다"
