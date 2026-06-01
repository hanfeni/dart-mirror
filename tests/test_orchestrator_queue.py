#!/usr/bin/env python3
"""
test_orchestrator_queue.py — Slice 8(corp 갱신 UPSERT + 상폐 전환 + build_queue 큐 생성) TDD 정답지

대상(아직 미구현 → AttributeError 로 RED 가 정상):
  1. storage.upsert_corp_master(con, corp_rows) — corp 마스터 UPSERT + 상폐 is_listed=0 전환
  2. build_queue(con, mode='full') -> list[Unit] — 분모(corp WHERE is_listed=1) × 의존성 순서 7축 단위 전개

검증 범위(PLAN.md Slice 8 done 조건 + QA TC):
  - 1.1.1 빈 corp 초기 적재(상장 is_listed=1)
  - 1.1.3 동일 목록 재적재 멱등(행 수 불변)
  - 1.1.4 / UC-1-A1 상폐 전환(빠진 상장사 is_listed=0, DELETE 안 함, CP 보존)
  - 6.6.1 신규 상장 추가
  - 6.1.1 full 큐 전개(company→list→financials→stock 의존성 순서)
  - 6.1.2 done/skipped 단위 큐 제외
  - 6.6.x failed/in_progress 단위는 큐 포함(재시도)
  - 6.3.3 분모 없음(is_listed=1 == 0) → 빈 큐

────────────────────────────────────────────────────────────────────────────
build_queue 위치 결정 (test-writer → 구현자 지시)
────────────────────────────────────────────────────────────────────────────
  02_run_batch.py 는 파일명이 숫자로 시작해 `import 02_run_batch` 가 불가능하다.
  따라서 build_queue 는 **import 가능한 모듈**에 두어야 한다.

  >>> 권장(구현자 지시): build_queue 를 scripts/storage.py 에 둔다. <<<

  이 테스트는 storage.build_queue 를 1순위로 찾고, 없으면 import 가능한
  scripts/batch.py(또는 scripts/orchestrator.py)의 build_queue 를 fallback 으로
  탐색한다(_resolve_build_queue). 어느 모듈에 두든 테스트는 통과하지만,
  단일 SSOT 유지를 위해 storage.py 를 권장한다.

  upsert_corp_master 는 corp 마스터를 다루므로 명세대로 storage.py 에 둔다.

────────────────────────────────────────────────────────────────────────────
재무 매트릭스 / 날짜창 (PRD 기준)
────────────────────────────────────────────────────────────────────────────
  fnlttSinglAcntAll = 연도(N개) × 보고서 4종(11011 사업/11012 반기/11013 1분기/11014 3분기)
                      × fs_div 2종(CFS·OFS).  → 연도당 8단위, 연도 2개면 16단위.
  list 는 날짜창 분할(date_windows). 한 날짜창 = 한 단위(bgn_de/end_de 축).
  지분은 majorstock / elestock 2단위.

  이 테스트는 build_queue 가 사용하는 **재무 연도 집합 / 보고서 코드 / fs_div / list 날짜창 수**를
  구현 상수에 하드코딩 가정하지 않는다. 대신 큐 결과에서 **그 단위들이 실제로 들어있는지**를
  endpoint·corp_code·의존성 순서로 검증한다(구현 의존 회피). 연도·창 개수 등 정확 카운트가
  필요한 곳은 큐에서 직접 집계해 등식을 세운다.

모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.
upsert_corp_master / build_queue 부재로 AttributeError → RED 가 정상이다.
"""
import importlib

import pytest

# storage 는 conftest.py 가 sys.path 에 추가한 scripts/ 에서 import.
# upsert_corp_master / build_queue 미구현 시점엔 모듈은 있으나 속성이 없어 AttributeError → RED.
import storage


# ===========================================================================
# 헬퍼 — 구현 의존 회피용 공통 유틸
# ===========================================================================
def _resolve_build_queue():
    """
    build_queue 함수를 찾는다(위치 유연성).
      1순위: storage.build_queue   (권장 위치)
      2순위: batch.build_queue / orchestrator.build_queue (import 가능 별칭 모듈)
    어디에도 없으면 None → 해당 테스트는 RED(미구현 정상).
    """
    fn = getattr(storage, "build_queue", None)
    if fn is not None:
        return fn
    for mod_name in ("batch", "orchestrator", "run_batch"):
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        fn = getattr(mod, "build_queue", None)
        if fn is not None:
            return fn
    return None


def _build_queue(con, mode="full"):
    """build_queue 를 호출한다(미구현이면 pytest.fail 로 RED 명시)."""
    fn = _resolve_build_queue()
    if fn is None:
        pytest.fail(
            "build_queue 미구현(RED 정상): storage.py(권장) 또는 import 가능한 "
            "batch.py/orchestrator.py 에 build_queue(con, mode) 를 추가하라."
        )
    return fn(con, mode)


def _corp_rows(*triples):
    """
    (corp_code, corp_name, stock_code) 튜플들을 upsert_corp_master 입력 dict 리스트로 변환.
    modify_date 는 고정 더미. stock_code 가 비면 비상장(is_listed=0).
    """
    return [
        {
            "corp_code": cc,
            "corp_name": nm,
            "stock_code": sc,
            "modify_date": "20240101",
        }
        for (cc, nm, sc) in triples
    ]


def _corp_state(con):
    """corp 테이블 전체를 {corp_code: (stock_code, is_listed)} 로 반환(검증 편의)."""
    return {
        row[0]: (row[1], row[2])
        for row in con.execute(
            "SELECT corp_code, stock_code, is_listed FROM corp"
        )
    }


def _seed_checkpoint(con, unit, status):
    """job_checkpoint 에 (unit 7축, status) 단위를 직접 시드(큐 제외/포함 검증용)."""
    con.execute(
        "INSERT INTO job_checkpoint "
        "(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de, "
        " status, attempt, raw_path, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de) "
        "DO UPDATE SET status=excluded.status",
        (*unit, status, 0, None, "2026-05-31T00:00:00+09:00"),
    )
    con.commit()


def _endpoints_for_corp(queue, corp_code):
    """queue 중 해당 corp_code 단위들의 endpoint 멀티셋(리스트, 순서 보존)."""
    return [u.endpoint for u in queue if u.corp_code == corp_code]


def _index_of_endpoint(queue, corp_code, endpoint):
    """queue 에서 (corp_code, endpoint) 첫 등장 인덱스(의존성 순서 검증용). 없으면 -1."""
    for i, u in enumerate(queue):
        if u.corp_code == corp_code and u.endpoint == endpoint:
            return i
    return -1


# corp 픽스처(FX-corp)의 상장 분모 3사. 비상장(00999999)은 제외.
LISTED_CORPS = ("00126380", "00369657", "01170962")
DELISTED_CORP = "00999999"
FINANCIAL_REPRT_CODES = {"11011", "11012", "11013", "11014"}
FINANCIAL_FS_DIVS = {"CFS", "OFS"}


# ===========================================================================
# 1. corp 갱신 — storage.upsert_corp_master  (TC 1.1.1 / 1.1.3 / 1.1.4 / 6.6.1 / UC-1-A1)
# ===========================================================================
class TestUpsertCorpMaster:
    """corp 마스터 UPSERT + 상폐 is_listed=0 전환(DELETE 금지, CP 보존)."""

    def test_upsert_corp_initial(self, tmp_db):
        """TC 1.1.1 — 빈 corp 에 상장 3개 UPSERT → is_listed=1 3건."""
        # Arrange: 빈 corp 테이블에 상장 3사 입력 행 구성(stock_code 보유)
        rows = _corp_rows(
            ("00126380", "삼성전자", "005930"),
            ("00369657", "리노공업", "058470"),
            ("01170962", "GRT", "900290"),
        )

        # Act: 초기 적재
        stats = storage.upsert_corp_master(tmp_db, rows)

        # Assert: 3행 적재 + 전부 상장(is_listed=1)
        state = _corp_state(tmp_db)
        assert len(state) == 3
        assert all(is_listed == 1 for (_sc, is_listed) in state.values())

    def test_upsert_corp_initial_stats(self, tmp_db):
        """TC 1.1.1 — 반환 통계 {total, listed, delisted}: 초기 적재는 listed=3, delisted=0."""
        # Arrange
        rows = _corp_rows(
            ("00126380", "삼성전자", "005930"),
            ("00369657", "리노공업", "058470"),
            ("01170962", "GRT", "900290"),
        )

        # Act
        stats = storage.upsert_corp_master(tmp_db, rows)

        # Assert: 통계 등식(초기엔 상폐 0)
        assert stats["total"] == 3
        assert stats["listed"] == 3
        assert stats["delisted"] == 0

    def test_upsert_corp_idempotent(self, tmp_db):
        """TC 1.1.3 — 같은 목록 2회 적재 → 행 수 불변, 중복 0."""
        # Arrange: 동일 입력 목록
        rows = _corp_rows(
            ("00126380", "삼성전자", "005930"),
            ("00369657", "리노공업", "058470"),
            ("01170962", "GRT", "900290"),
        )

        # Act: 1차 적재 후 동일 목록으로 2차 적재
        storage.upsert_corp_master(tmp_db, rows)
        count_after_first = tmp_db.execute("SELECT COUNT(*) FROM corp").fetchone()[0]
        storage.upsert_corp_master(tmp_db, rows)
        count_after_second = tmp_db.execute("SELECT COUNT(*) FROM corp").fetchone()[0]

        # Assert: 행 수 불변(중복 누적 0) + 여전히 3건 상장
        assert count_after_first == 3
        assert count_after_second == 3
        assert all(
            is_listed == 1 for (_sc, is_listed) in _corp_state(tmp_db).values()
        )

    def test_corp_delisting(self, tmp_db):
        """
        TC 1.1.4 / UC-1-A1 — 1차 상장 3개 적재 후 2차에 2개만(1개 빠짐)
          → 빠진 기업 is_listed=0(삭제 안 됨), 나머지 is_listed=1, delisted=1.
        """
        # Arrange: 1차 상장 3사 적재
        first = _corp_rows(
            ("00126380", "삼성전자", "005930"),
            ("00369657", "리노공업", "058470"),
            ("01170962", "GRT", "900290"),
        )
        storage.upsert_corp_master(tmp_db, first)

        # 2차: GRT(01170962)가 목록에서 빠짐(상폐 시뮬레이션)
        second = _corp_rows(
            ("00126380", "삼성전자", "005930"),
            ("00369657", "리노공업", "058470"),
        )

        # Act
        stats = storage.upsert_corp_master(tmp_db, second)

        # Assert: 빠진 GRT 는 삭제되지 않고 is_listed=0 전환, 나머지는 1
        state = _corp_state(tmp_db)
        assert "01170962" in state, "상폐 기업은 DELETE 되지 않고 보존되어야 한다"
        assert state["01170962"][1] == 0, "목록에서 빠진 상장사는 is_listed=0 전환"
        assert state["00126380"][1] == 1
        assert state["00369657"][1] == 1
        assert stats["delisted"] == 1

    def test_corp_delisting_row_preserved(self, tmp_db):
        """TC 1.1.4 — 상폐 전환 시 전체 행 수 보존(DELETE 아님): 3행 유지."""
        # Arrange: 1차 상장 3사
        storage.upsert_corp_master(
            tmp_db,
            _corp_rows(
                ("00126380", "삼성전자", "005930"),
                ("00369657", "리노공업", "058470"),
                ("01170962", "GRT", "900290"),
            ),
        )

        # Act: 2차에 1개 빠진 목록
        storage.upsert_corp_master(
            tmp_db,
            _corp_rows(
                ("00126380", "삼성전자", "005930"),
                ("00369657", "리노공업", "058470"),
            ),
        )

        # Assert: 전체 행은 여전히 3(상폐 전환은 DELETE 아님)
        total = tmp_db.execute("SELECT COUNT(*) FROM corp").fetchone()[0]
        assert total == 3
        # 상장 분모만 2로 줄어듦
        listed = tmp_db.execute(
            "SELECT COUNT(*) FROM corp WHERE is_listed=1"
        ).fetchone()[0]
        assert listed == 2

    def test_corp_new_listing(self, tmp_db):
        """TC 6.6.1 — 2차에 신규 1개 추가 → is_listed=1 추가, 기존 유지."""
        # Arrange: 1차 상장 3사
        storage.upsert_corp_master(
            tmp_db,
            _corp_rows(
                ("00126380", "삼성전자", "005930"),
                ("00369657", "리노공업", "058470"),
                ("01170962", "GRT", "900290"),
            ),
        )

        # Act: 2차에 기존 3 + 신규 1(00111111)
        second = _corp_rows(
            ("00126380", "삼성전자", "005930"),
            ("00369657", "리노공업", "058470"),
            ("01170962", "GRT", "900290"),
            ("00111111", "신규상장", "123456"),
        )
        stats = storage.upsert_corp_master(tmp_db, second)

        # Assert: 신규 행 추가 + is_listed=1, 기존 3사 유지
        state = _corp_state(tmp_db)
        assert "00111111" in state
        assert state["00111111"][1] == 1
        assert len(state) == 4
        assert all(is_listed == 1 for (_sc, is_listed) in state.values())
        assert stats["listed"] == 4
        assert stats["delisted"] == 0

    def test_corp_relisting_clears_delisted_flag(self, tmp_db):
        """
        UC-1-A1 보강 — 한 번 상폐(is_listed=0)된 기업이 다음 목록에 stock_code 와 함께
        다시 등장하면 is_listed=1 로 복귀해야 한다(상폐 플래그가 영구 고착되면 안 됨).
        """
        # Arrange: 1차 3사 → 2차에 GRT 빠져 상폐
        full = _corp_rows(
            ("00126380", "삼성전자", "005930"),
            ("00369657", "리노공업", "058470"),
            ("01170962", "GRT", "900290"),
        )
        storage.upsert_corp_master(tmp_db, full)
        storage.upsert_corp_master(
            tmp_db,
            _corp_rows(
                ("00126380", "삼성전자", "005930"),
                ("00369657", "리노공업", "058470"),
            ),
        )
        assert _corp_state(tmp_db)["01170962"][1] == 0  # 상폐 확인

        # Act: 3차에 GRT 재등장(재상장)
        storage.upsert_corp_master(tmp_db, full)

        # Assert: 상폐 플래그 해제 → is_listed=1 복귀
        assert _corp_state(tmp_db)["01170962"][1] == 1

    def test_corp_preserves_checkpoint(self, tmp_db):
        """
        UC-1-A1 — 상폐된 기업의 job_checkpoint done 행이 corp 갱신 후에도 보존된다.
          (corp 갱신은 checkpoint 를 건드리지 않는다 — 과거 적재 데이터/CP 보존.)
        """
        # Arrange: 1차 상장 3사 적재 후, GRT 의 company done CP 를 시드
        storage.upsert_corp_master(
            tmp_db,
            _corp_rows(
                ("00126380", "삼성전자", "005930"),
                ("00369657", "리노공업", "058470"),
                ("01170962", "GRT", "900290"),
            ),
        )
        grt_unit = storage.Unit(endpoint="company", corp_code="01170962")
        _seed_checkpoint(tmp_db, grt_unit, "done")

        # Act: 2차에 GRT 가 빠진 목록으로 갱신(GRT 상폐)
        storage.upsert_corp_master(
            tmp_db,
            _corp_rows(
                ("00126380", "삼성전자", "005930"),
                ("00369657", "리노공업", "058470"),
            ),
        )

        # Assert: GRT 상폐(is_listed=0) 됐어도 done checkpoint 는 그대로 보존
        assert _corp_state(tmp_db)["01170962"][1] == 0
        cp = tmp_db.execute(
            "SELECT status FROM job_checkpoint "
            "WHERE endpoint='company' AND corp_code='01170962'"
        ).fetchone()
        assert cp is not None, "corp 갱신이 checkpoint 행을 삭제하면 안 된다"
        assert cp[0] == "done", "상폐된 기업의 done checkpoint 는 보존되어야 한다"

    def test_corp_non_listed_input_flagged_zero(self, tmp_db):
        """
        TC 1.2.3/1.1.1 보강 — 입력 행 중 stock_code 빈 행은 is_listed=0 으로 적재.
          (상장 분모는 stock_code 보유 행만.)
        """
        # Arrange: 상장 2 + 비상장 1(stock_code="")
        rows = _corp_rows(
            ("00126380", "삼성전자", "005930"),
            ("00369657", "리노공업", "058470"),
            ("00999999", "비상장테스트", ""),
        )

        # Act
        stats = storage.upsert_corp_master(tmp_db, rows)

        # Assert: 비상장은 is_listed=0, listed 통계 2
        state = _corp_state(tmp_db)
        assert state["00999999"][1] == 0
        assert stats["listed"] == 2
        assert stats["total"] == 3


# ===========================================================================
# 2. 큐 생성 — build_queue  (TC 6.1.1 / 6.1.2 / 6.6.x / 6.3.3)
# ===========================================================================
class TestBuildQueueFull:
    """full 모드 큐 전개 — 분모(is_listed=1) × 의존성 순서 7축 단위."""

    def test_build_queue_returns_units(self, fx_corp):
        """TC 6.1.1 — full 모드는 비어있지 않은 Unit 리스트를 반환한다."""
        # Arrange: fx_corp = 상장 3 + 비상장 1 시드됨

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 리스트 + 원소는 storage.Unit
        assert isinstance(queue, list)
        assert len(queue) > 0
        assert all(isinstance(u, storage.Unit) for u in queue)

    def test_build_queue_only_listed_denominator(self, fx_corp):
        """TC 6.1.1 — 큐에는 상장 분모(3사)만 등장, 비상장(00999999) 단위는 없다."""
        # Arrange: fx_corp

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 등장 corp_code 집합 == 상장 3사(비상장 제외)
        corp_codes = {u.corp_code for u in queue}
        assert corp_codes == set(LISTED_CORPS)
        assert DELISTED_CORP not in corp_codes

    def test_build_queue_all_endpoints_per_corp(self, fx_corp):
        """
        TC 6.1.1 — 각 상장사마다 7축 엔드포인트가 모두 전개된다:
          company / list / fnlttSinglAcntAll(재무) / majorstock / elestock.
        """
        # Arrange: fx_corp

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 각 상장사가 5종 엔드포인트를 모두 보유
        for cc in LISTED_CORPS:
            endpoints = set(_endpoints_for_corp(queue, cc))
            assert "company" in endpoints, f"{cc}: company 단위 누락"
            assert "list" in endpoints, f"{cc}: list 단위 누락"
            assert "fnlttSinglAcntAll" in endpoints, f"{cc}: 재무 단위 누락"
            assert "majorstock" in endpoints, f"{cc}: majorstock 단위 누락"
            assert "elestock" in endpoints, f"{cc}: elestock 단위 누락"

    def test_build_queue_company_before_dependents(self, fx_corp):
        """
        TC 6.1.1 — 의존성 순서: 각 상장사에 대해 company 단위가
          list/재무/지분 단위보다 앞에 온다(company → 나머지).
        """
        # Arrange: fx_corp

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: company 인덱스 < (list/financials/majorstock/elestock) 인덱스
        for cc in LISTED_CORPS:
            i_company = _index_of_endpoint(queue, cc, "company")
            assert i_company >= 0, f"{cc}: company 단위 없음"
            for dep in ("list", "fnlttSinglAcntAll", "majorstock", "elestock"):
                i_dep = _index_of_endpoint(queue, cc, dep)
                assert i_dep >= 0, f"{cc}: {dep} 단위 없음"
                assert i_company < i_dep, (
                    f"{cc}: company({i_company}) 가 {dep}({i_dep}) 보다 앞서야 한다"
                )

    def test_build_queue_company_is_single_unit(self, fx_corp):
        """TC 6.1.1 — company 는 corp 당 정확히 1단위(corp_code 만 채움, 나머지 축 '')."""
        # Arrange: fx_corp

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 각 상장사 company 단위는 1개, 7축 중 corp_code 외 전부 ''
        for cc in LISTED_CORPS:
            company_units = [
                u for u in queue if u.corp_code == cc and u.endpoint == "company"
            ]
            assert len(company_units) == 1, f"{cc}: company 단위는 1개여야 한다"
            u = company_units[0]
            assert u.bsns_year == ""
            assert u.reprt_code == ""
            assert u.fs_div == ""
            assert u.bgn_de == ""
            assert u.end_de == ""

    def test_build_queue_financial_matrix_axes(self, fx_corp):
        """
        TC 6.1.1 / AC-3 — 재무 단위는 reprt_code(11011~11014) × fs_div(CFS/OFS) 매트릭스로
          전개된다. 각 재무 단위는 bsns_year/reprt_code/fs_div 축이 채워져 있다.
        """
        # Arrange: fx_corp

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 삼성(00126380) 재무 단위들의 축 검증
        fin_units = [
            u
            for u in queue
            if u.corp_code == "00126380" and u.endpoint == "fnlttSinglAcntAll"
        ]
        assert len(fin_units) > 0, "재무 단위가 전개되지 않았다"
        for u in fin_units:
            assert u.bsns_year != "", "재무 단위는 bsns_year 가 채워져야 한다"
            assert u.reprt_code in FINANCIAL_REPRT_CODES, (
                f"reprt_code 는 11011~11014 중 하나여야 한다(got {u.reprt_code!r})"
            )
            assert u.fs_div in FINANCIAL_FS_DIVS, (
                f"fs_div 는 CFS/OFS 중 하나여야 한다(got {u.fs_div!r})"
            )

    def test_build_queue_financial_full_cross_product(self, fx_corp):
        """
        TC 6.1.1 / 4.1.5 — 한 상장사의 재무 단위 수 == 연도수 × 4(보고서) × 2(fs_div).
          연도수는 큐에 등장한 distinct bsns_year 로 역산(구현 상수 비의존).
        """
        # Arrange: fx_corp

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 삼성 재무 단위의 (year,reprt,fs_div) 조합이 완전 곱집합
        fin_units = [
            u
            for u in queue
            if u.corp_code == "00126380" and u.endpoint == "fnlttSinglAcntAll"
        ]
        years = {u.bsns_year for u in fin_units}
        assert len(years) >= 1, "재무 단위에 최소 1개 연도가 있어야 한다"
        # 곱집합 등식: 단위 수 == years × 4 × 2
        assert len(fin_units) == len(years) * len(FINANCIAL_REPRT_CODES) * len(
            FINANCIAL_FS_DIVS
        ), "재무 단위는 연도 × 보고서4 × fs_div2 완전 곱집합이어야 한다"
        # 각 (reprt, fs_div) 조합이 모든 연도에 존재
        combos = {(u.bsns_year, u.reprt_code, u.fs_div) for u in fin_units}
        expected = {
            (y, r, f)
            for y in years
            for r in FINANCIAL_REPRT_CODES
            for f in FINANCIAL_FS_DIVS
        }
        assert combos == expected

    def test_build_queue_stock_two_endpoints(self, fx_corp):
        """TC 6.1.1 — 지분은 corp 당 majorstock 1 + elestock 1 = 2단위(corp_code 만 채움)."""
        # Arrange: fx_corp

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 삼성의 majorstock/elestock 각 1단위
        for endpoint in ("majorstock", "elestock"):
            units = [
                u
                for u in queue
                if u.corp_code == "00126380" and u.endpoint == endpoint
            ]
            assert len(units) == 1, f"{endpoint} 는 corp 당 1단위여야 한다"
            u = units[0]
            assert u.bsns_year == ""
            assert u.reprt_code == ""
            assert u.fs_div == ""

    def test_build_queue_list_has_date_window(self, fx_corp):
        """TC 6.1.1 — list 단위는 날짜창 축(bgn_de/end_de)이 채워지고, 재무 축은 ''."""
        # Arrange: fx_corp

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 삼성 list 단위들의 축 검증
        list_units = [
            u for u in queue if u.corp_code == "00126380" and u.endpoint == "list"
        ]
        assert len(list_units) > 0, "list 단위가 전개되지 않았다"
        for u in list_units:
            assert u.bgn_de != "", "list 단위는 bgn_de 가 채워져야 한다"
            assert u.end_de != "", "list 단위는 end_de 가 채워져야 한다"
            assert u.bsns_year == ""
            assert u.reprt_code == ""
            assert u.fs_div == ""


# ===========================================================================
# 3. 큐 생성 — checkpoint 상태별 포함/제외 (TC 6.1.2 / 6.6.x)
# ===========================================================================
class TestBuildQueueCheckpointFilter:
    """done/skipped 제외, in_progress/failed/미존재 포함."""

    def test_build_queue_excludes_done(self, fx_corp):
        """TC 6.1.2 — checkpoint done 단위는 큐에서 제외된다."""
        # Arrange: 먼저 큐를 만들어 삼성 company 단위를 얻고, 그것을 done 으로 기록
        baseline = _build_queue(fx_corp, mode="full")
        samsung_company = next(
            u
            for u in baseline
            if u.corp_code == "00126380" and u.endpoint == "company"
        )
        _seed_checkpoint(fx_corp, samsung_company, "done")

        # Act: done 기록 후 다시 큐 생성
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 삼성 company 단위가 큐에 더 이상 없다
        assert samsung_company not in queue, "done 단위는 큐에서 제외되어야 한다"
        # 다른 상장사의 company 단위는 여전히 큐에 있음(전체 제외가 아님)
        assert any(
            u.corp_code == "00369657" and u.endpoint == "company" for u in queue
        )

    def test_build_queue_excludes_skipped(self, fx_corp):
        """TC 6.1.2 — checkpoint skipped 단위(013 데이터없음)도 큐에서 제외된다."""
        # Arrange: 리노 재무 단위 하나를 skipped 로 기록
        baseline = _build_queue(fx_corp, mode="full")
        rino_fin = next(
            u
            for u in baseline
            if u.corp_code == "00369657" and u.endpoint == "fnlttSinglAcntAll"
        )
        _seed_checkpoint(fx_corp, rino_fin, "skipped")

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: skipped 단위 제외
        assert rino_fin not in queue, "skipped 단위는 큐에서 제외되어야 한다"

    def test_build_queue_excludes_done_count_drops_by_one(self, fx_corp):
        """TC 6.1.2 — done 단위 1개 기록 시 큐 길이가 정확히 1 감소(나머지 불변)."""
        # Arrange: 기준 큐 길이 측정
        baseline = _build_queue(fx_corp, mode="full")
        base_len = len(baseline)
        target = next(
            u
            for u in baseline
            if u.corp_code == "01170962" and u.endpoint == "majorstock"
        )

        # Act: 단위 1개만 done 기록 후 재생성
        _seed_checkpoint(fx_corp, target, "done")
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 정확히 1개만 줄어듦
        assert len(queue) == base_len - 1

    def test_build_queue_includes_failed(self, fx_corp):
        """TC 6.6.x — failed 단위는 재시도 대상 → 큐에 포함된다."""
        # Arrange: 삼성 elestock 단위를 failed 로 기록
        baseline = _build_queue(fx_corp, mode="full")
        target = next(
            u
            for u in baseline
            if u.corp_code == "00126380" and u.endpoint == "elestock"
        )
        _seed_checkpoint(fx_corp, target, "failed")

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: failed 단위는 여전히 큐에 포함(재시도)
        assert target in queue, "failed 단위는 재시도 대상으로 큐에 포함되어야 한다"

    def test_build_queue_includes_in_progress(self, fx_corp):
        """TC 6.6.x / UC-6-E4 — in_progress 단위(크래시 윈도우)는 재처리 대상 → 큐 포함."""
        # Arrange: 리노 list 단위를 in_progress 로 기록
        baseline = _build_queue(fx_corp, mode="full")
        target = next(
            u for u in baseline if u.corp_code == "00369657" and u.endpoint == "list"
        )
        _seed_checkpoint(fx_corp, target, "in_progress")

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: in_progress 단위는 큐에 포함(복구 재처리)
        assert target in queue, "in_progress 단위는 복구 재처리 대상으로 큐에 포함"

    def test_build_queue_no_duplicate_units(self, fx_corp):
        """TC 6.1.1 보강 — 큐에 동일 7축 단위 중복이 없다(각 단위 유일)."""
        # Arrange: fx_corp

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 튜플(7축)로 변환 시 중복 없음
        as_tuples = [tuple(u) for u in queue]
        assert len(as_tuples) == len(set(as_tuples)), "큐에 중복 단위가 있으면 안 된다"


# ===========================================================================
# 4. 큐 생성 — 분모 변동 / 빈 분모 (TC 6.3.3 / 6.6.1 / 6.6.2)
# ===========================================================================
class TestBuildQueueDenominator:
    """분모(is_listed=1) 변동에 따른 큐 반응."""

    def test_build_queue_empty_denominator(self, tmp_db):
        """TC 6.3.3 — is_listed=1 기업 0건 → 빈 큐(분모 없음)."""
        # Arrange: corp 테이블에 비상장만 시드(상장 0건)
        #   corp 직접 INSERT — upsert_corp_master 구현 여부와 무관하게 분모 검증 가능.
        tmp_db.execute(
            "INSERT INTO corp(corp_code, corp_name, stock_code, modify_date, is_listed) "
            "VALUES ('00999999', '비상장', '', '20240101', 0)"
        )
        tmp_db.commit()

        # Act
        queue = _build_queue(tmp_db, mode="full")

        # Assert: 분모 없음 → 빈 큐
        assert queue == [] or len(queue) == 0, "상장 분모 0이면 빈 큐여야 한다"

    def test_build_queue_grows_on_new_listing(self, fx_corp):
        """
        TC 6.6.1 / UC-6-EC4 — 신규 상장사 추가 시 그 corp_code 단위가 자동 큐잉된다.
        """
        # Arrange: 기준 큐(상장 3사)
        baseline = _build_queue(fx_corp, mode="full")
        assert all(u.corp_code != "00111111" for u in baseline)

        # 신규 상장사 1건 추가(corp 직접 INSERT — is_listed=1)
        fx_corp.execute(
            "INSERT INTO corp(corp_code, corp_name, stock_code, modify_date, is_listed) "
            "VALUES ('00111111', '신규상장', '123456', '20240101', 1)"
        )
        fx_corp.commit()

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 신규 corp_code 의 단위가 큐에 등장(최소 company 포함)
        new_endpoints = set(_endpoints_for_corp(queue, "00111111"))
        assert "company" in new_endpoints, "신규 상장사 단위가 큐잉되어야 한다"
        assert len(queue) > len(baseline)

    def test_build_queue_excludes_delisted(self, fx_corp):
        """
        TC 6.6.2 / UC-6-EC4 — 상폐(is_listed=0) 전환 corp 는 큐(순회)에서 제외된다.
          (기존 적재 데이터·CP 는 보존되지만 신규 순회 대상은 아님.)
        """
        # Arrange: GRT(01170962)를 상폐(is_listed=0) 전환
        fx_corp.execute(
            "UPDATE corp SET is_listed=0 WHERE corp_code='01170962'"
        )
        fx_corp.commit()

        # Act
        queue = _build_queue(fx_corp, mode="full")

        # Assert: 상폐된 GRT 단위는 큐에 없음, 나머지 2사는 있음
        corp_codes = {u.corp_code for u in queue}
        assert "01170962" not in corp_codes, "상폐 corp 는 순회 제외"
        assert "00126380" in corp_codes
        assert "00369657" in corp_codes
