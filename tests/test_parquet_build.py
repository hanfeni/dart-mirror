#!/usr/bin/env python3
"""
test_parquet_build.py — Slice 7(Parquet 빌드: staging → 산출물 재생성) TDD 정답지

대상: scripts/storage.build_parquet (아직 미구현 → AttributeError 로 RED 상태가 정상)

검증 범위(PLAN.md Slice 7 done 조건 + QA TC 9.1~9.7):
  - build_parquet(con, parquet_dir, year_filter=None) -> dict 매니페스트
  - staging(financials_stage / disclosure_meta)만 읽음 — **API 콜 0**(api_call_log 불변, TC 9.1)
  - financials_stage → parquet/financials/year=<bsns_year>/ 파티션
  - disclosure_meta → parquet/disclosures/year=<rcept_dt 앞4자리>/ 파티션
  - 파티션 덮어쓰기(append 절대 금지) → 재빌드 멱등(TC 9.2, AC-5 핵심)
  - staging 행 수 == Parquet 산출 행 수(TC 9.3)
  - year_filter 부분 재빌드(TC 9.4)
  - 빈 staging → 에러 없이 빈 결과(TC 9.7)

검증 방법:
  - pyarrow.parquet / pyarrow.dataset 로 산출 Parquet 을 직접 읽어 행 수·내용 검증.
  - 파티션 디렉토리(year=YYYY) 존재 확인.
  - ACL(api_call_log 행 수)이 build 전후 불변 — build_parquet 이 API 를 안 부르는지 검증.

모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.
build_parquet 부재로 AttributeError → RED 가 정상이다.
"""
import pyarrow.dataset as ds
import pyarrow.parquet as pq

# storage 는 conftest.py 가 sys.path 에 추가한 scripts/ 에서 import.
# build_parquet 미구현 시점엔 storage 모듈은 있으나 속성이 없어 AttributeError → RED.
import storage


# ---------------------------------------------------------------------------
# 헬퍼 — 테스트 공통 유틸 (구현 의존 회피: 산출물 자체를 pyarrow 로 직접 검증)
# ---------------------------------------------------------------------------
def _acl_count(con) -> int:
    """현재 api_call_log 행 수. build 전후 불변 검증용(API 콜 0 판정)."""
    return con.execute("SELECT COUNT(*) FROM api_call_log").fetchone()[0]


def _stage_count(con, table: str) -> int:
    """staging 테이블 행 수(분모)."""
    return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _read_parquet_rows(part_dir) -> int:
    """파티션 디렉토리 하위 모든 Parquet 의 총 행 수(pyarrow.dataset 로 재귀 스캔)."""
    if not part_dir.exists():
        return 0
    dataset = ds.dataset(str(part_dir), format="parquet")
    return dataset.count_rows()


def _read_parquet_table(part_dir):
    """파티션 디렉토리 하위 Parquet 전체를 단일 pyarrow.Table 로 로드."""
    dataset = ds.dataset(str(part_dir), format="parquet")
    return dataset.to_table()


def _make_2024_rows(rows_2023: list) -> list:
    """
    2023 재무 long rows 를 복제해 bsns_year='2024'로 바꾼 2024 데이터를 만든다.
    row_idx 는 그대로 유지(같은 단위 내 행순번) → PK(corp_code, bsns_year, ...) 의
    bsns_year 축만 달라 2023/2024 가 staging 에 공존한다.
    """
    return [{**r, "bsns_year": "2024"} for r in rows_2023]


# ===========================================================================
# TC 9.1 — staging 시드 후 빌드 → Parquet 생성 + ACL 불변(API 콜 0)
# ===========================================================================
def test_build_creates_parquet(tmp_db, tmp_path, fx_financials_rows):
    """
    financials_stage 시드 → build_parquet → parquet/financials/ Parquet 생성.
    pyarrow 로 읽은 행 수 == staging 행 수, api_call_log 는 build 전후 불변(ACL = 0).
    """
    # Arrange: 재무 long rows(2023, 3건)를 staging 에 upsert. parquet_dir 는 tmp_path 하위.
    storage.upsert_financials(tmp_db, fx_financials_rows)
    parquet_dir = tmp_path / "parquet"
    staging_rows = _stage_count(tmp_db, "financials_stage")
    acl_before = _acl_count(tmp_db)

    # Act: build_parquet 실행(staging 만 읽음, API 콜 0 이어야 함).
    storage.build_parquet(tmp_db, parquet_dir)

    # Assert: financials 파티션 생성 + 행 수 == staging 행 수 + ACL 불변.
    financials_dir = parquet_dir / "financials"
    assert financials_dir.exists(), "parquet/financials/ 디렉토리가 생성되지 않았다"
    assert _read_parquet_rows(financials_dir) == staging_rows
    assert _acl_count(tmp_db) == acl_before, "build 중 api_call_log 가 변했다(API 콜 발생)"


def test_build_creates_year_partition(tmp_db, tmp_path, fx_financials_rows):
    """financials 파티션 경로가 year=<bsns_year> 형태로 생성된다(fx 는 bsns_year='2023')."""
    # Arrange: 2023 재무 rows 시드.
    storage.upsert_financials(tmp_db, fx_financials_rows)
    parquet_dir = tmp_path / "parquet"

    # Act
    storage.build_parquet(tmp_db, parquet_dir)

    # Assert: year=2023 파티션 디렉토리 존재.
    year_part = parquet_dir / "financials" / "year=2023"
    assert year_part.exists(), "parquet/financials/year=2023/ 파티션이 없다"


# ===========================================================================
# TC 9.2 — 재빌드 멱등(delete_matching, append 아님) — 핵심 테스트
# ===========================================================================
def test_rebuild_idempotent(tmp_db, tmp_path, fx_financials_rows):
    """
    같은 staging 으로 build 2회 → Parquet 총 행 수 동일(누적 0).
    append 라면 2배가 되지만, delete_matching 파티션 덮어쓰기이므로 행 수 불변이어야 한다.
    """
    # Arrange: 재무 rows 시드 + 1회차 빌드.
    storage.upsert_financials(tmp_db, fx_financials_rows)
    parquet_dir = tmp_path / "parquet"
    financials_dir = parquet_dir / "financials"
    storage.build_parquet(tmp_db, parquet_dir)
    rows_after_first = _read_parquet_rows(financials_dir)

    # Act: 동일 staging 으로 2회차 빌드(파티션 덮어쓰기).
    storage.build_parquet(tmp_db, parquet_dir)
    rows_after_second = _read_parquet_rows(financials_dir)

    # Assert: 1회·2회 후 행 수 동일(append 누적 0).
    assert rows_after_first == rows_after_second
    assert rows_after_second == _stage_count(tmp_db, "financials_stage")


def test_rebuild_content_identical(tmp_db, tmp_path, fx_financials_rows):
    """재빌드 후 Parquet 내용(account_id 집합)이 동일하다(결정적 재빌드, AC-5)."""
    # Arrange: 시드 + 1회차 빌드 후 account_id 집합 수집.
    storage.upsert_financials(tmp_db, fx_financials_rows)
    parquet_dir = tmp_path / "parquet"
    financials_dir = parquet_dir / "financials"
    storage.build_parquet(tmp_db, parquet_dir)
    first = set(_read_parquet_table(financials_dir).column("account_id").to_pylist())

    # Act: 2회차 빌드.
    storage.build_parquet(tmp_db, parquet_dir)
    second = set(_read_parquet_table(financials_dir).column("account_id").to_pylist())

    # Assert: 내용 동일.
    expected = {r["account_id"] for r in fx_financials_rows}
    assert first == second == expected


# ===========================================================================
# TC 9.3 — staging 행 수 == Parquet 산출 행 수(파생물 = f(staging) 결정적 일치)
# ===========================================================================
def test_staging_count_equals_parquet(tmp_db, tmp_path, fx_financials_rows):
    """financials_stage 행 수 == parquet/financials 총 행 수."""
    # Arrange: 재무 rows 시드.
    storage.upsert_financials(tmp_db, fx_financials_rows)
    parquet_dir = tmp_path / "parquet"

    # Act: 빌드.
    storage.build_parquet(tmp_db, parquet_dir)

    # Assert: staging 분모 == Parquet 산출 행 수.
    staging_rows = _stage_count(tmp_db, "financials_stage")
    parquet_rows = _read_parquet_rows(parquet_dir / "financials")
    assert parquet_rows == staging_rows


def test_manifest_reports_financials_rows(tmp_db, tmp_path, fx_financials_rows):
    """build_parquet 반환 매니페스트의 financials 행 수가 staging 행 수와 일치한다."""
    # Arrange
    storage.upsert_financials(tmp_db, fx_financials_rows)
    parquet_dir = tmp_path / "parquet"
    staging_rows = _stage_count(tmp_db, "financials_stage")

    # Act
    manifest = storage.build_parquet(tmp_db, parquet_dir)

    # Assert: 매니페스트는 dict 이고 financials 산출 행 수를 보고한다.
    assert isinstance(manifest, dict)
    assert manifest.get("financials_rows") == staging_rows


# ===========================================================================
# TC 9.4 — 부분 재빌드(year_filter): 지정 연도 파티션만 갱신
# ===========================================================================
def test_partial_rebuild(tmp_db, tmp_path, fx_financials_rows):
    """
    2개 연도(2023/2024) staging → year_filter='2023'로 부분 빌드 →
    2023 파티션만 생성/갱신, 2024 파티션은 미생성(부분 재빌드가 전체를 안 건드림).
    """
    # Arrange: 2023(원본 3건) + 2024(복제 3건) staging 시드.
    rows_2023 = fx_financials_rows
    rows_2024 = _make_2024_rows(rows_2023)
    storage.upsert_financials(tmp_db, rows_2023)
    storage.upsert_financials(tmp_db, rows_2024)
    parquet_dir = tmp_path / "parquet"

    # Act: 2023 연도만 부분 빌드.
    storage.build_parquet(tmp_db, parquet_dir, year_filter="2023")

    # Assert: 2023 파티션만 존재(행 수 == 2023 staging 행 수), 2024 파티션은 미생성.
    year_2023 = parquet_dir / "financials" / "year=2023"
    year_2024 = parquet_dir / "financials" / "year=2024"
    assert year_2023.exists(), "year=2023 파티션이 생성되지 않았다"
    assert _read_parquet_rows(year_2023) == len(rows_2023)
    assert not year_2024.exists(), "year_filter='2023'인데 2024 파티션이 생성됐다"


def test_partial_rebuild_preserves_other_partition(tmp_db, tmp_path, fx_financials_rows):
    """
    2023/2024 전체 빌드 후 year_filter='2023' 재빌드 →
    2023 파티션만 덮어쓰고 2024 파티션은 그대로 보존된다(부분 재빌드 격리).
    """
    # Arrange: 2023+2024 시드 후 전체 빌드(두 파티션 모두 생성).
    rows_2023 = fx_financials_rows
    rows_2024 = _make_2024_rows(rows_2023)
    storage.upsert_financials(tmp_db, rows_2023)
    storage.upsert_financials(tmp_db, rows_2024)
    parquet_dir = tmp_path / "parquet"
    storage.build_parquet(tmp_db, parquet_dir)  # 전체 빌드
    year_2024 = parquet_dir / "financials" / "year=2024"
    rows_2024_before = _read_parquet_rows(year_2024)

    # Act: 2023 연도만 부분 재빌드.
    storage.build_parquet(tmp_db, parquet_dir, year_filter="2023")

    # Assert: 2024 파티션 행 수 불변(부분 재빌드가 다른 파티션을 건드리지 않음).
    assert _read_parquet_rows(year_2024) == rows_2024_before == len(rows_2024)


# ===========================================================================
# TC 9.7 — 빈 staging → 에러 없이 빈 결과
# ===========================================================================
def test_empty_staging_no_error(tmp_db, tmp_path):
    """빈 staging(행 0) → build_parquet 에러 없이 빈 결과(매니페스트 행 수 0)."""
    # Arrange: 아무것도 시드하지 않은 빈 staging. parquet_dir 준비.
    parquet_dir = tmp_path / "parquet"
    assert _stage_count(tmp_db, "financials_stage") == 0
    assert _stage_count(tmp_db, "disclosure_meta") == 0

    # Act: 빈 staging 빌드(예외 없어야 함).
    manifest = storage.build_parquet(tmp_db, parquet_dir)

    # Assert: 예외 없이 빈 결과(financials/disclosures 행 수 0).
    assert isinstance(manifest, dict)
    assert manifest.get("financials_rows", 0) == 0
    assert manifest.get("disclosures_rows", 0) == 0
    # 빈 financials 파티션은 산출 행 0 이어야 한다(파일이 없거나 비어 있음).
    assert _read_parquet_rows(parquet_dir / "financials") == 0


def test_empty_staging_acl_unchanged(tmp_db, tmp_path):
    """빈 staging 빌드도 API 콜 0 — api_call_log 불변."""
    # Arrange
    parquet_dir = tmp_path / "parquet"
    acl_before = _acl_count(tmp_db)

    # Act
    storage.build_parquet(tmp_db, parquet_dir)

    # Assert: ACL 불변.
    assert _acl_count(tmp_db) == acl_before


# ===========================================================================
# disclosures 파티션 — disclosure_meta → parquet/disclosures/year=<rcept_dt 앞4자리>/
# ===========================================================================
def test_disclosures_partition(tmp_db, tmp_path, fx_list_multipage):
    """
    disclosure_meta 시드(fx_list_multipage page1+page2 upsert, rcept_no 중복 흡수) →
    parquet/disclosures/ 생성, 행 수 == staging distinct rcept_no, rcept_dt 앞4자리 연도 파티션.
    """
    # Arrange: page1 + page2 를 upsert_disclosure 로 적재(PK rcept_no → 중복 1건 흡수).
    storage.upsert_disclosure(tmp_db, fx_list_multipage["page1"])
    storage.upsert_disclosure(tmp_db, fx_list_multipage["page2"])
    parquet_dir = tmp_path / "parquet"
    staging_rows = _stage_count(tmp_db, "disclosure_meta")
    # fx 의 distinct rcept_no = 5 (page2 의 1건이 page1 과 중복).
    assert staging_rows == fx_list_multipage["distinct_rcept_no"]

    # Act: 빌드.
    storage.build_parquet(tmp_db, parquet_dir)

    # Assert: disclosures 파티션 생성 + 행 수 == staging distinct rcept_no.
    disclosures_dir = parquet_dir / "disclosures"
    assert disclosures_dir.exists(), "parquet/disclosures/ 디렉토리가 생성되지 않았다"
    assert _read_parquet_rows(disclosures_dir) == staging_rows
    # rcept_dt='20241227' 앞 4자리 → year=2024 파티션.
    year_part = disclosures_dir / "year=2024"
    assert year_part.exists(), "disclosures year=2024 파티션이 없다(rcept_dt 앞4자리)"


def test_disclosures_acl_unchanged(tmp_db, tmp_path, fx_list_multipage):
    """disclosure_meta 빌드도 API 콜 0 — api_call_log 불변."""
    # Arrange: 공시 staging 시드.
    storage.upsert_disclosure(tmp_db, fx_list_multipage["page1"])
    storage.upsert_disclosure(tmp_db, fx_list_multipage["page2"])
    parquet_dir = tmp_path / "parquet"
    acl_before = _acl_count(tmp_db)

    # Act
    storage.build_parquet(tmp_db, parquet_dir)

    # Assert: ACL 불변(빌드는 staging 만 읽고 API 를 부르지 않는다).
    assert _acl_count(tmp_db) == acl_before


def test_disclosures_manifest_rows(tmp_db, tmp_path, fx_list_multipage):
    """build_parquet 매니페스트의 disclosures 행 수가 staging distinct rcept_no 와 일치한다."""
    # Arrange
    storage.upsert_disclosure(tmp_db, fx_list_multipage["page1"])
    storage.upsert_disclosure(tmp_db, fx_list_multipage["page2"])
    parquet_dir = tmp_path / "parquet"
    staging_rows = _stage_count(tmp_db, "disclosure_meta")

    # Act
    manifest = storage.build_parquet(tmp_db, parquet_dir)

    # Assert: 매니페스트 disclosures 행 수 == staging 행 수.
    assert manifest.get("disclosures_rows") == staging_rows
