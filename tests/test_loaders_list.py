#!/usr/bin/env python3
"""
test_loaders_list.py — Slice 5(list loader: 날짜창 분할 + 페이지네이션) TDD 정답지

대상: scripts/loaders.py 에 추가될 예정 함수들(현재 부재 → RED 정상).
  - date_windows(bgn, end) -> list[(bgn, end)]
        : 반열림 [bgn,end) 날짜범위를 분기/반기 단위로 분할. 경계 중복 허용
          (인접 창 경계일 공시는 disclosure_meta PK=rcept_no 가 흡수).
  - load_list_window(con, client, unit, raw_dir) -> str
        : 한 날짜창 단위 적재. checkpoint_in_progress(write-ahead) →
          page_no 1..total_page 순회(client.get(list, page_count=100)) →
          페이지별 write_raw_atomic → 전 페이지 rows 모아 upsert_disclosure →
          **모든 페이지 끝낸 뒤에만** checkpoint_done. 부분 페이지 done 금지.
          status=013 → checkpoint_skipped, disclosure_meta 행 0.

Slice 5 시점에는 scripts/loaders.py 가 아직 없으므로, 이 모듈을 import 하는 순간
ModuleNotFoundError(또는 함수 부재 시 AttributeError)로 실패(RED)하는 것이 정상이다.
(storage 모듈은 Slice 1~2 에서 존재하므로 import 가능.)

검증 범위(PLAN.md Slice 5 done 조건 + QA TC 3.1.1/3.1.3/3.1.4/3.2.1/3.2.2/3.3.1):
  - TC 3.1.1: 단일 페이지 → in_progress → raw → upsert_disclosure → CP=done, MCC=1
  - TC 3.1.3: 2페이지(FX-list-multipage) → page1·page2 둘 다 호출(MCC=2),
              마지막 페이지 UPSERT 후에만 CP=done. 두 페이지 동일 7축 단위.
  - TC 3.1.4: page1+page2 의 rcept_no 중복 1건 → disclosure_meta distinct 5(중복 흡수).
  - TC 3.2.1: page1 처리 후 page2 client.get 예외 → CP=done 아님(in_progress 유지).
  - TC 3.2.2: date_windows 분기/반기 경계 — 누락 0·중복 허용·전체 범위 커버.
  - TC 3.3.1: status=013 → checkpoint_skipped, disclosure_meta 행 0.

모든 테스트는 AAA(Arrange-Act-Assert) 패턴을 따른다.

주의(7축 단위 규약):
  - list 단위의 Unit 은 endpoint='list', bgn_de/end_de 축만 채우고 나머지 축은 '' 규약.
    (corp 단위가 아니라 날짜창 단위이므로 corp_code 도 '' — 한 날짜창=한 단위.)
"""
import sqlite3

import pytest

# storage 는 conftest.py 가 sys.path 에 추가한 scripts/ 에서 import (Slice 1~2 에 존재).
import storage

# loaders 는 Slice 5 에서 신규 생성될 모듈. 현재 부재 → 이 import 가 실패(RED)한다.
# pytest collect 단계에서 ModuleNotFoundError 로 이 파일 전체가 RED 가 되는 것이 정상.
import loaders


# ===========================================================================
# mock DartClient — 페이지네이션 흉내 (실 HTTP 0)
#   get(endpoint, page_no=N, page_count=100, ...) 호출 시:
#     - N(1-base)에 해당하는 페이지 rows 를 반환
#     - json 에 total_page / page_no / page_count 를 실제 응답 구조대로 포함
#     - calls 리스트에 호출 파라미터를 기록 → MCC = len(client.calls)
#   raise_on_page 옵션: 해당 page_no 호출 시 예외를 던진다(TC 3.2.1 page2 중단용).
#
#   conftest 의 make_mock_client 헬퍼(slice 4 test-writer 예정)가 생기면 그것을 쓰되,
#   부재 시 이 파일 로컬 정의를 사용한다.
# ===========================================================================
class _MockListClient:
    """list 엔드포인트의 페이지네이션을 흉내내는 mock client.

    pages: 페이지별 rows 리스트의 리스트. pages[0]=page_no1, pages[1]=page_no2 ...
    status: 응답 status 코드(기본 000). 013 주입 시 rows 무시하고 빈 list 반환.
    raise_on_page: 지정 page_no 호출 시 RuntimeError 를 던진다(중단 시뮬레이션).
    """

    def __init__(self, pages, status="000", raise_on_page=None):
        self._pages = pages
        self._status = status
        self._raise_on_page = raise_on_page
        self.calls = []  # 호출 파라미터 기록 → MCC

    def get(self, endpoint, **params):
        # 호출 기록(MCC 측정의 단일 근거).
        self.calls.append({"endpoint": endpoint, **params})

        page_no = int(params.get("page_no", 1))

        # 중단 시뮬레이션: 지정 페이지 호출 직후 예외 → 그 창은 미완 상태로 남아야 한다.
        if self._raise_on_page is not None and page_no == self._raise_on_page:
            raise RuntimeError(f"injected failure at page_no={page_no}")

        total_page = max(1, len(self._pages))

        # 013(데이터 없음): rows=[] + total_page=0 형태로 반환(게이트웨이 정규화 결과 모사).
        if self._status == storage_no_data_status():
            return {
                "endpoint": endpoint,
                "status": self._status,
                "message": "조회된 데이터가 없습니다.",
                "json": {"status": self._status, "page_no": page_no,
                         "page_count": params.get("page_count", 100),
                         "total_count": 0, "total_page": 0},
                "rows": [],
                "row_count": 0,
                "fields": [],
                "bytes": 0,
                "elapsed_ms": 1,
                "http_status": 200,
            }

        rows = self._pages[page_no - 1] if 1 <= page_no <= len(self._pages) else []
        return {
            "endpoint": endpoint,
            "status": self._status,
            "message": "정상",
            # json 은 실제 small_list.json 구조(page_no/page_count/total_count/total_page/list).
            "json": {
                "status": self._status,
                "message": "정상",
                "page_no": page_no,
                "page_count": params.get("page_count", 100),
                "total_count": sum(len(p) for p in self._pages),
                "total_page": total_page,
                "list": rows,
            },
            "rows": rows,
            "row_count": len(rows),
            "fields": sorted(rows[0].keys()) if rows else [],
            "bytes": 1000,
            "elapsed_ms": 5,
            "http_status": 200,
        }


def storage_no_data_status():
    """013(데이터 없음) status 코드. dart_client 상수에 의존하지 않고 리터럴로 둔다."""
    return "013"


def _list_unit(bgn="20241001", end="20250101"):
    """list 날짜창 단위(7축). endpoint='list', bgn_de/end_de 만 채우고 나머지는 '' 규약.

    한 날짜창=한 단위이므로 corp_code/bsns_year/reprt_code/fs_div 모두 '' 이다.
    """
    return storage.Unit(endpoint="list", corp_code="", bgn_de=bgn, end_de=end)


def _checkpoint_status(con, unit):
    """해당 7축 단위의 job_checkpoint status 를 반환(없으면 None)."""
    row = con.execute(
        "SELECT status FROM job_checkpoint "
        "WHERE endpoint=? AND corp_code=? AND bsns_year=? AND reprt_code=? "
        "AND fs_div=? AND bgn_de=? AND end_de=?",
        tuple(unit),
    ).fetchone()
    return row[0] if row else None


def _disclosure_count(con):
    """disclosure_meta 행 수(distinct rcept_no — PK 이므로 행 수==distinct)."""
    return con.execute("SELECT COUNT(*) FROM disclosure_meta").fetchone()[0]


def _call_load(con, client, unit, raw_dir):
    """load_list_window 호출 어댑터.

    지시문 시그니처는 (con, client, unit, raw_dir) 이고 PLAN.md 는 (con, client, unit) 이라
    구현이 raw_dir 를 받는지 여부와 무관하게 호출되도록 흡수한다(테스트 견고성).
    """
    try:
        return loaders.load_list_window(con, client, unit, raw_dir)
    except TypeError:
        return loaders.load_list_window(con, client, unit)


# ===========================================================================
# 1. TC 3.1.1 — 단일 페이지: in_progress → raw → upsert → done, MCC=1
# ===========================================================================
def test_load_list_single_page(tmp_db, tmp_path):
    """total_page=1, status=000 → CP=done, disclosure_meta 행=페이지 rows 수, MCC=1."""
    # Arrange: 단일 페이지 3행 + 1페이지 응답을 주는 mock client.
    page1 = [
        {"corp_code": "01170962", "corp_name": "GRT", "stock_code": "900290",
         "corp_cls": "K", "report_nm": "보고서A", "rcept_no": "20241227900001",
         "flr_nm": "GRT", "rcept_dt": "20241227", "rm": "코정"},
        {"corp_code": "01170962", "corp_name": "GRT", "stock_code": "900290",
         "corp_cls": "K", "report_nm": "보고서B", "rcept_no": "20241227900002",
         "flr_nm": "GRT", "rcept_dt": "20241227", "rm": ""},
        {"corp_code": "01170962", "corp_name": "GRT", "stock_code": "900290",
         "corp_cls": "K", "report_nm": "보고서C", "rcept_no": "20241227900003",
         "flr_nm": "GRT", "rcept_dt": "20241227", "rm": ""},
    ]
    client = _MockListClient(pages=[page1], status="000")
    unit = _list_unit("20241001", "20250101")
    raw_dir = tmp_path / "raw"

    # Act: 한 날짜창 적재.
    _call_load(tmp_db, client, unit, raw_dir)

    # Assert: CP=done(모든 페이지 끝낸 뒤에만 done).
    assert _checkpoint_status(tmp_db, unit) == "done"
    # disclosure_meta 에 3행(중복 없음).
    assert _disclosure_count(tmp_db) == 3
    # MCC=1 (단일 페이지이므로 client.get 1회).
    assert len(client.calls) == 1


# ===========================================================================
# 2. TC 3.1.3 — 2페이지(FX-list-multipage): MCC=2, 마지막 후에만 done, 동일 7축 단위
# ===========================================================================
def test_load_list_multipage_mcc2(tmp_db, tmp_path, fx_list_multipage):
    """total_page=2 → page1,page2 둘 다 호출(MCC=2); 두 페이지 동일 7축 단위; 마지막 후 done."""
    # Arrange: FX-list-multipage 의 page1/page2 를 그대로 2페이지로 주입.
    client = _MockListClient(
        pages=[fx_list_multipage["page1"], fx_list_multipage["page2"]],
        status="000",
    )
    unit = _list_unit("20241001", "20250101")
    raw_dir = tmp_path / "raw"

    # Act
    _call_load(tmp_db, client, unit, raw_dir)

    # Assert: 두 페이지 모두 호출(MCC=2).
    assert len(client.calls) == 2, "page1·page2 모두 호출되어야 한다(total_page=2)"
    # 두 페이지가 동일 7축 단위(같은 날짜창) — page_no 만 1,2 로 다르고 나머지 동일해야 함.
    page_nos = sorted(int(c.get("page_no", 1)) for c in client.calls)
    assert page_nos == [1, 2], "page_no 1,2 로 순회해야 한다"
    # CP=done — 마지막 페이지까지 끝낸 뒤에만 done 전이.
    assert _checkpoint_status(tmp_db, unit) == "done"


# ===========================================================================
# 3. TC 3.1.4 — rcept_no 중복 흡수: distinct 5 (page1+page2 총 6행, 중복 1건)
# ===========================================================================
def test_list_rcept_no_dedup(tmp_db, tmp_path, fx_list_multipage):
    """page1+page2 의 rcept_no 중복 1건 → disclosure_meta distinct 5(PK 흡수, 행 중복 0)."""
    # Arrange: 총 6행(distinct rcept_no=5) 픽스처.
    assert fx_list_multipage["total_rows"] == 6  # 픽스처 전제 확인(중복 1건 포함).
    client = _MockListClient(
        pages=[fx_list_multipage["page1"], fx_list_multipage["page2"]],
        status="000",
    )
    unit = _list_unit("20241001", "20250101")
    raw_dir = tmp_path / "raw"

    # Act
    _call_load(tmp_db, client, unit, raw_dir)

    # Assert: disclosure_meta 행 수 == distinct rcept_no(=5) — 중복 rcept_no 흡수.
    assert _disclosure_count(tmp_db) == fx_list_multipage["distinct_rcept_no"] == 5


# ===========================================================================
# 4. TC 3.2.1 — 부분 페이지 done 금지: page2 중단 시 in_progress 유지(done 아님)
# ===========================================================================
def test_partial_page_no_done(tmp_db, tmp_path, fx_list_multipage):
    """page1 처리 후 page2 client.get 에서 예외 → CP=done 아님(in_progress 유지)."""
    # Arrange: page_no=2 호출 시 예외를 던지는 mock(첫 페이지는 정상 반환).
    client = _MockListClient(
        pages=[fx_list_multipage["page1"], fx_list_multipage["page2"]],
        status="000",
        raise_on_page=2,
    )
    unit = _list_unit("20241001", "20250101")
    raw_dir = tmp_path / "raw"

    # Act: page2 에서 예외 → 호출자(테스트) 까지 전파될 수 있으므로 흡수한다.
    #      핵심 검증은 "예외 발생 후 CP 가 done 으로 전이되지 않았다" 이다.
    with pytest.raises(Exception):
        _call_load(tmp_db, client, unit, raw_dir)

    # Assert: CP 는 done 이 아니어야 한다(부분 페이지 done 금지).
    status = _checkpoint_status(tmp_db, unit)
    assert status != "done", "page2 중단 시 done 으로 전이되면 안 된다(부분 페이지 done 금지)"
    # write-ahead intent 는 기록됐으므로 in_progress 로 남아 있어야 한다(재처리 대상).
    assert status == "in_progress", "착수 시 in_progress 가 기록되고 중단 시 유지돼야 한다"


# ===========================================================================
# 5. TC 3.2.2 — date_windows 분기/반기 경계: 누락 0·중복 허용·전체 범위 커버
# ===========================================================================
def test_date_windows_split():
    """date_windows('20230101','20240101') → 분기/반기 경계 리스트, 전 범위 커버·인접 연속."""
    # Arrange / Act: 1년 범위를 분할.
    windows = loaders.date_windows("20230101", "20240101")

    # Assert: 최소 1개 이상의 (bgn, end) 튜플.
    assert len(windows) >= 1
    assert all(len(w) == 2 for w in windows), "각 원소는 (bgn, end) 튜플이어야 한다"
    # 모든 경계는 YYYYMMDD 8자리 문자열.
    for bgn, end in windows:
        assert isinstance(bgn, str) and isinstance(end, str)
        assert len(bgn) == 8 and len(end) == 8, "경계는 YYYYMMDD 8자리 문자열이어야 한다"
        assert bgn.isdigit() and end.isdigit()
        assert bgn < end, "각 창은 bgn < end 여야 한다(반열림 [bgn,end))"

    # 전체 범위 커버: 첫 창 시작 == 전체 시작, 마지막 창 끝 == 전체 끝.
    assert windows[0][0] == "20230101", "첫 창 시작이 전체 시작과 일치해야 한다"
    assert windows[-1][1] == "20240101", "마지막 창 끝이 전체 끝과 일치해야 한다"

    # 인접 창 연속성: 이전 창의 end == 다음 창의 bgn (경계 중복 허용 — 누락 0).
    #   경계일 공시는 rcept_no PK 가 흡수하므로 end==다음 bgn 의 경계 중복은 허용한다.
    for (prev_bgn, prev_end), (next_bgn, next_end) in zip(windows, windows[1:]):
        assert prev_end == next_bgn, (
            "인접 창은 prev_end == next_bgn 으로 연결되어야 한다(누락 0, 경계 중복 허용)"
        )


# ===========================================================================
# 6. TC 3.3.1 — status=013: checkpoint_skipped, disclosure_meta 행 0
# ===========================================================================
def test_list_013_skipped(tmp_db, tmp_path):
    """status=013(데이터 없음) → CP=skipped, disclosure_meta 행 0(재호출 방지 대상)."""
    # Arrange: 013 을 반환하는 mock(rows 무시, 빈 list).
    client = _MockListClient(pages=[[]], status="013")
    unit = _list_unit("20200101", "20200401")  # 상장 이전 등 공시 없는 창 가정.
    raw_dir = tmp_path / "raw"

    # Act
    _call_load(tmp_db, client, unit, raw_dir)

    # Assert: CP=skipped(013 → 재호출 방지).
    assert _checkpoint_status(tmp_db, unit) == "skipped"
    # disclosure_meta 행 0(데이터 없음).
    assert _disclosure_count(tmp_db) == 0
