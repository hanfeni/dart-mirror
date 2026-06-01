#!/usr/bin/env python3
"""
loaders.py — 엔드포인트별 적재 함수 (파싱/정규화 + 4단계 write-ahead)

각 loader 는 storage 의 4단계(checkpoint_in_progress → write_raw_atomic →
staging UPSERT → checkpoint_done)를 따른다. 모든 loader 공통 규칙:
  - 이미 done/skipped 단위는 즉시 반환(API 재호출 0).
  - in_progress + raw 존재(crash 복구)면 reprocess: API 재호출 없이 raw 에서 파싱~done.
  - status 000 → done, 013(데이터없음) → skipped(재호출 방지), 그 외 → 호출자 처리.
모든 호출은 dart_client.DartClient.get() 게이트웨이를 경유한다(FR-6).

1000줄 초과 시 loaders/ 패키지(company/list/financials/stock)로 분리하되,
호출부 인터페이스(load_*_unit)는 유지한다.
"""
import json
from pathlib import Path

import storage

# DART status 코드
STATUS_OK = "000"
STATUS_NO_DATA = "013"   # 데이터 없음(정상) — 이때만 skipped 허용


class TransientLoadError(Exception):
    """
    일시적/비정상 응답으로 적재 실패. batch 가 이를 잡아 failed 로 기록 → 다음 턴 재시도.
    ⚠️ 절대 skipped 로 처리하면 안 된다(skipped 는 큐에서 영구 제외되어 데이터 누락).
    skipped 는 오직 DART 가 명시적으로 013(데이터없음)을 반환한 경우에만 허용한다.
    """


def _check_status(resp) -> str:
    """
    응답 status 를 검증해 다음 분기로 분류한다(skipped 오분류 방지):
      - "000"(정상)      → "ok"
      - "013"(데이터없음) → "no_data"  (이때만 skipped 허용)
      - 그 외(_retry_exhausted/_nonjson/알 수 없는 코드) → TransientLoadError(failed 처리)
    """
    status = resp.get("status")
    if status == STATUS_OK:
        return "ok"
    if status == STATUS_NO_DATA:
        return "no_data"
    raise TransientLoadError(
        f"{resp.get('endpoint')}: 비정상 status={status} "
        f"(msg={resp.get('message', '')[:80]}) → failed(다음 턴 재시도)"
    )


# ---------------------------------------------------------------------------
# 공통 — 재진입 가드 / raw 읽기 / 호출 로깅
# ---------------------------------------------------------------------------
def _already_settled(con, unit) -> bool:
    """이미 done/skipped 단위면 True(재호출 불필요)."""
    return storage.recover_unit(con, unit) in ("done", "skipped")


def _should_reprocess(con, unit) -> bool:
    """in_progress + raw 존재 → True(API 재호출 없이 raw 에서 재처리)."""
    return storage.recover_unit(con, unit) == "reprocess"


def _read_raw(path: Path) -> dict:
    """raw JSON 파일을 읽어 dict 로 반환."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _rows_from_payload(payload: dict) -> list:
    """게이트웨이 json payload 에서 rows 추출(list형/flat형)."""
    if "list" in payload:
        rows = payload.get("list") or []
        return [rows] if isinstance(rows, dict) else rows
    body = {k: v for k, v in payload.items() if k not in ("status", "message")}
    return [body] if body else []


def _log(con, resp, now=None):
    """게이트웨이 응답을 api_call_log 에 기록(관측). now 는 한도 카운트와 일관용."""
    storage.log_api_call(
        con,
        resp.get("endpoint", ""),
        storage.params_hash(**{k: v for k, v in resp.items() if k == "endpoint"}),
        resp.get("status", ""),
        resp.get("http_status", 0),
        resp.get("elapsed_ms", 0),
        resp.get("bytes", 0),
        now=now,
    )


# ===========================================================================
# financials (Slice 4) — CFS/OFS Long 정규화
# ===========================================================================
def parse_financials(rows: list, fs_div: str,
                     corp_code=None, bsns_year=None, reprt_code=None) -> list:
    """
    게이트웨이 Long rows 를 financials_stage stage_row 로 정규화한다.
      - fs_div 인자를 각 row 에 주입(게이트웨이 rows 엔 없음 — 엔드포인트 파라미터).
      - PK 축(corp_code/bsns_year/reprt_code)은 실제 응답에 있으면 그 값, 없으면 unit
        값으로 보장한다(PK NOT NULL 안전 — 요청 기준 정규화).
      - row_idx(응답 행순번)를 PK 축으로 부여. DART 재무 행은 자연 유일키가 없어
        (sj_div+account_id 가 SCE 등에서 반복) 응답 순번만이 유일성을 보장한다.
        같은 단위 재처리 시 같은 순서로 같은 행이 와 row_idx 동일 → 멱등(덮어쓰기).
      - 행 수 보존(Long→Long).
    """
    parsed = []
    for i, r in enumerate(rows):
        row = dict(r)
        row["fs_div"] = fs_div
        row["row_idx"] = i
        if corp_code is not None and not row.get("corp_code"):
            row["corp_code"] = corp_code
        if bsns_year is not None and not row.get("bsns_year"):
            row["bsns_year"] = bsns_year
        if reprt_code is not None and not row.get("reprt_code"):
            row["reprt_code"] = reprt_code
        parsed.append(row)
    return parsed


def _raw_path_financials(raw_dir: Path, unit) -> Path:
    """raw 경로: raw_dir/<corp>_<year>_<reprt>_<fs_div>.json."""
    return Path(raw_dir) / (
        f"{unit.corp_code}_{unit.bsns_year}_{unit.reprt_code}_{unit.fs_div}.json"
    )


def load_financials_unit(con, client, unit, raw_dir, now=None) -> str:
    """재무 단위 1개 적재(4단계 + 재진입 가드). 반환: done/skipped."""
    if _already_settled(con, unit):
        return storage.recover_unit(con, unit)

    raw_path = _raw_path_financials(raw_dir, unit)

    if _should_reprocess(con, unit):
        # crash 복구: API 재호출 없이 raw 에서 파싱~done.
        payload = _read_raw(raw_path)
        rows = _rows_from_payload(payload)
        storage.upsert_financials(con, parse_financials(
            rows, unit.fs_div, unit.corp_code, unit.bsns_year, unit.reprt_code))
        storage.checkpoint_done(con, unit)
        return "done"

    # 정상 1회차: write-ahead → get → raw → parse → upsert → done.
    storage.checkpoint_in_progress(con, unit, str(raw_path))
    resp = client.get(
        "fnlttSinglAcntAll",
        corp_code=unit.corp_code, bsns_year=unit.bsns_year,
        reprt_code=unit.reprt_code, fs_div=unit.fs_div,
    )
    _log(con, resp, now)

    # 013(데이터없음)만 skipped, 그 외 비정상 status 는 TransientLoadError → failed.
    if _check_status(resp) == "no_data":
        storage.checkpoint_skipped(con, unit)
        return "skipped"

    storage.write_raw_atomic(raw_path, resp["json"])
    storage.upsert_financials(con, parse_financials(
        resp["rows"], unit.fs_div, unit.corp_code, unit.bsns_year, unit.reprt_code))
    storage.checkpoint_done(con, unit)
    return "done"


# ===========================================================================
# list (Slice 5) — 날짜창 분할 + 페이지네이션
# ===========================================================================
def date_windows(bgn: str, end: str):
    """
    [bgn, end) 날짜범위를 분기(3개월) 단위로 분할. YYYYMMDD 문자열.
    인접 창은 prev_end == next_bgn(경계 중복 허용 — rcept_no PK 가 흡수, 누락 0).
    """
    from datetime import date

    def _d(s):
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))

    def _s(d):
        return f"{d.year:04d}{d.month:02d}{d.day:02d}"

    start, stop = _d(bgn), _d(end)
    windows = []
    cur = start
    while cur < stop:
        # 다음 분기 경계(3개월 후 1일)로 이동.
        y, m = cur.year, cur.month + 3
        while m > 12:
            y += 1
            m -= 12
        nxt = date(y, m, 1)
        if nxt > stop:
            nxt = stop
        windows.append((_s(cur), _s(nxt)))
        cur = nxt
    return windows or [(bgn, end)]


def _raw_path_list(raw_dir: Path, unit, page_no: int) -> Path:
    """raw 경로: raw_dir/list/<corp>_<bgn>_<end>_p<page>.json."""
    cc = unit.corp_code or "all"
    return Path(raw_dir) / "list" / (
        f"{cc}_{unit.bgn_de}_{unit.end_de}_p{page_no}.json"
    )


def load_list_window(con, client, unit, raw_dir, now=None) -> str:
    """한 날짜창 공시목록 적재(전 페이지 순회 후에만 done). 반환: done/skipped."""
    if _already_settled(con, unit):
        return storage.recover_unit(con, unit)

    first_raw = _raw_path_list(raw_dir, unit, 1)
    storage.checkpoint_in_progress(con, unit, str(first_raw))

    params = {"bgn_de": unit.bgn_de, "end_de": unit.end_de, "page_count": 100}
    if unit.corp_code:
        params["corp_code"] = unit.corp_code

    page_no = 1
    total_page = 1
    while page_no <= total_page:
        resp = client.get("list", page_no=page_no, **params)
        _log(con, resp, now)

        # 013(데이터없음)만 skipped, 그 외 비정상 status 는 TransientLoadError → failed.
        kind = _check_status(resp)
        if page_no == 1 and kind == "no_data":
            storage.checkpoint_skipped(con, unit)
            return "skipped"

        storage.write_raw_atomic(_raw_path_list(raw_dir, unit, page_no), resp["json"])
        storage.upsert_disclosure(con, resp["rows"])

        total_page = int(resp["json"].get("total_page", 1) or 1)
        page_no += 1

    # 모든 페이지를 끝낸 뒤에만 done(부분 페이지 done 금지).
    storage.checkpoint_done(con, unit)
    return "done"


# ===========================================================================
# company (Slice 6) — 기업개황 flat
# ===========================================================================
def _raw_path_simple(raw_dir: Path, endpoint: str, corp_code: str) -> Path:
    """raw 경로: raw_dir/<endpoint>/<corp_code>.json."""
    return Path(raw_dir) / endpoint / f"{corp_code}.json"


def load_company_unit(con, client, unit, raw_dir, now=None) -> str:
    """기업개황 단위 적재(4단계 + 재진입 가드). 반환: done/skipped."""
    if _already_settled(con, unit):
        return storage.recover_unit(con, unit)

    raw_path = _raw_path_simple(raw_dir, "company", unit.corp_code)

    if _should_reprocess(con, unit):
        payload = _read_raw(raw_path)
        rows = _rows_from_payload(payload)
        if rows:
            storage.upsert_company(con, rows[0])
        storage.checkpoint_done(con, unit)
        return "done"

    storage.checkpoint_in_progress(con, unit, str(raw_path))
    resp = client.get("company", corp_code=unit.corp_code)
    _log(con, resp, now)

    # 013(데이터없음)만 skipped, 그 외 비정상 status 는 TransientLoadError → failed.
    if _check_status(resp) == "no_data":
        storage.checkpoint_skipped(con, unit)
        return "skipped"

    # status=000 인데 rows 가 비면 일시적 이상 → failed(skip 금지, 다음 턴 재시도).
    rows = resp.get("rows") or []
    if not rows:
        raise TransientLoadError(
            f"company {unit.corp_code}: status=000 인데 rows 비어있음 → failed"
        )

    storage.write_raw_atomic(raw_path, resp["json"])
    storage.upsert_company(con, rows[0])
    storage.checkpoint_done(con, unit)
    return "done"


# ===========================================================================
# stock (Slice 6) — 지분(majorstock/elestock)
# ===========================================================================
def _attach_row_ord(rows: list, corp_code: str) -> list:
    """응답 rows 에 corp_code + row_ord(enumerate)를 부여한다."""
    out = []
    for i, r in enumerate(rows):
        row = dict(r)
        row.setdefault("corp_code", corp_code)
        if "row_ord" not in row:
            row["row_ord"] = i
        out.append(row)
    return out


def load_stock_unit(con, client, unit, raw_dir, endpoint: str, now=None) -> str:
    """지분(majorstock/elestock) 단위 적재. 반환: done/skipped."""
    if _already_settled(con, unit):
        return storage.recover_unit(con, unit)

    raw_path = _raw_path_simple(raw_dir, endpoint, unit.corp_code)
    upsert = (
        storage.upsert_elestock if endpoint == "elestock"
        else storage.upsert_major_stock
    )

    if _should_reprocess(con, unit):
        payload = _read_raw(raw_path)
        rows = _attach_row_ord(_rows_from_payload(payload), unit.corp_code)
        upsert(con, rows)
        storage.checkpoint_done(con, unit)
        return "done"

    storage.checkpoint_in_progress(con, unit, str(raw_path))
    resp = client.get(endpoint, corp_code=unit.corp_code)
    _log(con, resp, now)

    # 013(데이터없음)만 skipped, 그 외 비정상 status 는 TransientLoadError → failed.
    if _check_status(resp) == "no_data":
        storage.checkpoint_skipped(con, unit)
        return "skipped"

    storage.write_raw_atomic(raw_path, resp["json"])
    upsert(con, _attach_row_ord(resp["rows"], unit.corp_code))
    storage.checkpoint_done(con, unit)
    return "done"
