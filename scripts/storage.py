#!/usr/bin/env python3
"""
storage.py — DART Mirror 영속 계층 (SQLite staging SSOT + Parquet 빌드)

설계(아키텍처 리뷰 PASS 반영):
  - 멱등성의 단일 SSOT는 SQLite staging 테이블(financials_stage / disclosure_meta /
    company / major_stock_stage / elestock_stage). 모든 적재는 ON CONFLICT DO UPDATE
    (또는 corp_code 단위 delete-then-insert)로 멱등하다.
  - checkpoint 단위 키는 복합 자연키 7축(Unit). params_hash는 PK가 아니라 api_call_log
    관측용 컬럼으로만 둔다.
  - 대용량(예: 삼성 elestock 2,620행)은 executemany 1회 일괄 처리(행 단위 insert 금지).
  - WAL 모드 + synchronous=NORMAL 로 crash 저항성 확보(NFR-1/NFR-5).

이 슬라이스(Slice 1)는 DDL·연결·staging UPSERT 헬퍼·Unit 자료형까지 담당한다.
원자 쓰기(Slice 2)·KST 한도(Slice 3)·Parquet 빌드(Slice 7)는 후속 슬라이스에서 추가한다.
"""
import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

# KST 고정 오프셋(DST 없음 — zoneinfo/tzdata 의존 불필요, NFR-4)
KST = timezone(timedelta(hours=9))


# ---------------------------------------------------------------------------
# Unit — checkpoint 복합 자연키 7축. 미사용 축은 '' 규약.
# ---------------------------------------------------------------------------
class Unit(NamedTuple):
    endpoint: str
    corp_code: str
    bsns_year: str = ""
    reprt_code: str = ""
    fs_div: str = ""
    bgn_de: str = ""
    end_de: str = ""


# ---------------------------------------------------------------------------
# 연결 — WAL 영구 설정 + 연결별 PRAGMA
# ---------------------------------------------------------------------------
def connect(db_path: Path) -> sqlite3.Connection:
    """WAL 모드(영구) + synchronous=NORMAL + busy_timeout 으로 연결을 연다."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    # journal_mode=WAL 은 DB 파일에 1회 영구 기록된다. 나머지는 연결별 설정.
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


# ---------------------------------------------------------------------------
# DDL — staging/meta 테이블 + 인덱스 (corp 는 IF NOT EXISTS 로 공존)
# ---------------------------------------------------------------------------
def init_db(con: sqlite3.Connection) -> None:
    """모든 staging/meta 테이블과 인덱스를 생성한다(멱등: IF NOT EXISTS)."""
    con.executescript(
        """
        -- corp: 00_fetch_corpcode.py 가 생성. 여기서는 공존 보장만.
        CREATE TABLE IF NOT EXISTS corp (
            corp_code   TEXT PRIMARY KEY,
            corp_name   TEXT,
            stock_code  TEXT,
            modify_date TEXT,
            is_listed   INTEGER
        );

        -- company: 기업개황 flat 17필드. PK corp_code.
        CREATE TABLE IF NOT EXISTS company (
            corp_code     TEXT PRIMARY KEY,
            corp_name     TEXT,
            corp_name_eng TEXT,
            stock_name    TEXT,
            stock_code    TEXT,
            ceo_nm        TEXT,
            corp_cls      TEXT,
            jurir_no      TEXT,
            bizr_no       TEXT,
            adres         TEXT,
            hm_url        TEXT,
            ir_url        TEXT,
            phn_no        TEXT,
            fax_no        TEXT,
            induty_code   TEXT,
            est_dt        TEXT,
            acc_mt        TEXT
        );

        -- disclosure_meta: 공시목록. PK rcept_no(중복 흡수의 근거).
        CREATE TABLE IF NOT EXISTS disclosure_meta (
            rcept_no   TEXT PRIMARY KEY,
            corp_code  TEXT,
            corp_name  TEXT,
            stock_code TEXT,
            corp_cls   TEXT,
            report_nm  TEXT,
            flr_nm     TEXT,
            rcept_dt   TEXT,
            rm         TEXT
        );

        -- financials_stage: 재무 Long staging SSOT. 복합 PK 5축.
        -- DART 재무 행은 자연 유일키가 없다(같은 sj_div+account_id가 SCE 등에서 최대 8회 반복).
        -- 응답 내 행순번(row_idx)을 PK 축으로 써야 유일성·멱등이 보장된다(같은 단위 재처리 시
        -- 같은 순서로 같은 행이 와 row_idx 동일 → 덮어쓰기). account_id 는 일반 컬럼(분석용).
        CREATE TABLE IF NOT EXISTS financials_stage (
            corp_code       TEXT NOT NULL,
            bsns_year       TEXT NOT NULL,
            reprt_code      TEXT NOT NULL,
            fs_div          TEXT NOT NULL,
            row_idx         INTEGER NOT NULL,
            sj_div          TEXT,
            account_id      TEXT,
            rcept_no        TEXT,
            sj_nm           TEXT,
            account_nm      TEXT,
            account_detail  TEXT,
            thstrm_nm       TEXT,
            thstrm_amount   TEXT,
            frmtrm_nm       TEXT,
            frmtrm_amount   TEXT,
            bfefrmtrm_nm    TEXT,
            bfefrmtrm_amount TEXT,
            ord             TEXT,
            currency        TEXT,
            PRIMARY KEY (corp_code, bsns_year, reprt_code, fs_div, row_idx)
        );

        -- major_stock_stage: 대량보유 상황보고. 복합 PK 3축.
        CREATE TABLE IF NOT EXISTS major_stock_stage (
            corp_code  TEXT NOT NULL,
            rcept_no   TEXT NOT NULL,
            row_ord    INTEGER NOT NULL,
            rcept_dt   TEXT,
            corp_name  TEXT,
            report_tp  TEXT,
            repror     TEXT,
            stkqy      TEXT,
            stkqy_irds TEXT,
            stkrt      TEXT,
            stkrt_irds TEXT,
            ctr_stkqy  TEXT,
            ctr_stkrt  TEXT,
            PRIMARY KEY (corp_code, rcept_no, row_ord)
        );

        -- elestock_stage: 임원·주요주주 소유보고. 복합 PK 3축(대용량 2,620행 대비).
        CREATE TABLE IF NOT EXISTS elestock_stage (
            corp_code            TEXT NOT NULL,
            rcept_no             TEXT NOT NULL,
            row_ord              INTEGER NOT NULL,
            rcept_dt             TEXT,
            corp_name            TEXT,
            repror               TEXT,
            isu_exctv_rgist_at   TEXT,
            isu_exctv_ofcps      TEXT,
            isu_main_shrholdr    TEXT,
            sp_stock_lmp_cnt     TEXT,
            sp_stock_lmp_irds_cnt  TEXT,
            sp_stock_lmp_rate    TEXT,
            sp_stock_lmp_irds_rate TEXT,
            PRIMARY KEY (corp_code, rcept_no, row_ord)
        );

        -- job_checkpoint: 복합 자연키 7축 PK + 진행상태.
        CREATE TABLE IF NOT EXISTS job_checkpoint (
            endpoint    TEXT NOT NULL,
            corp_code   TEXT NOT NULL,
            bsns_year   TEXT NOT NULL DEFAULT '',
            reprt_code  TEXT NOT NULL DEFAULT '',
            fs_div      TEXT NOT NULL DEFAULT '',
            bgn_de      TEXT NOT NULL DEFAULT '',
            end_de      TEXT NOT NULL DEFAULT '',
            status      TEXT NOT NULL,
            attempt     INTEGER NOT NULL DEFAULT 0,
            raw_path    TEXT,
            updated_at  TEXT,
            PRIMARY KEY (endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de)
        );

        -- api_call_log: 모든 호출 관측 로그. params_hash 는 여기서만(관측용).
        CREATE TABLE IF NOT EXISTS api_call_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            endpoint    TEXT,
            params_hash TEXT,
            status      TEXT,
            http_status INTEGER,
            elapsed_ms  INTEGER,
            bytes       INTEGER,
            called_at   TEXT
        );

        -- 인덱스(NFR-5): 큐 생성·한도 집계 성능.
        CREATE INDEX IF NOT EXISTS idx_checkpoint_status ON job_checkpoint(status);
        CREATE INDEX IF NOT EXISTS idx_apicall_called_at ON api_call_log(called_at);
        """
    )
    con.commit()


# ---------------------------------------------------------------------------
# UPSERT 헬퍼 — 모두 ON CONFLICT DO UPDATE 로 멱등.
#   컬럼/PK 정의를 한 곳에서 관리하기 위해 _upsert_many 공용 헬퍼를 둔다.
# ---------------------------------------------------------------------------
def _upsert_many(con, table, columns, pk_columns, rows):
    """columns 순서로 rows 를 executemany 1회 일괄 UPSERT(ON CONFLICT(pk) DO UPDATE)."""
    if not rows:
        return
    placeholders = ",".join("?" for _ in columns)
    update_cols = [c for c in columns if c not in pk_columns]
    set_clause = ",".join(f"{c}=excluded.{c}" for c in update_cols)
    conflict = ",".join(pk_columns)
    sql = (
        f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders}) "
        f"ON CONFLICT({conflict}) DO UPDATE SET {set_clause}"
        if set_clause
        else f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders}) "
        f"ON CONFLICT({conflict}) DO NOTHING"
    )
    params = [tuple(r.get(c) for c in columns) for r in rows]
    cur = con.cursor()
    cur.executemany(sql, params)
    con.commit()


_COMPANY_COLS = [
    "corp_code", "corp_name", "corp_name_eng", "stock_name", "stock_code",
    "ceo_nm", "corp_cls", "jurir_no", "bizr_no", "adres", "hm_url", "ir_url",
    "phn_no", "fax_no", "induty_code", "est_dt", "acc_mt",
]
_DISCLOSURE_COLS = [
    "rcept_no", "corp_code", "corp_name", "stock_code", "corp_cls",
    "report_nm", "flr_nm", "rcept_dt", "rm",
]
_FINANCIALS_COLS = [
    "corp_code", "bsns_year", "reprt_code", "fs_div", "row_idx",
    "sj_div", "account_id", "rcept_no", "sj_nm", "account_nm", "account_detail",
    "thstrm_nm", "thstrm_amount", "frmtrm_nm", "frmtrm_amount",
    "bfefrmtrm_nm", "bfefrmtrm_amount", "ord", "currency",
]
_ELESTOCK_COLS = [
    "corp_code", "rcept_no", "row_ord", "rcept_dt", "corp_name", "repror",
    "isu_exctv_rgist_at", "isu_exctv_ofcps", "isu_main_shrholdr",
    "sp_stock_lmp_cnt", "sp_stock_lmp_irds_cnt",
    "sp_stock_lmp_rate", "sp_stock_lmp_irds_rate",
]
_MAJOR_STOCK_COLS = [
    "corp_code", "rcept_no", "row_ord", "rcept_dt", "corp_name", "report_tp",
    "repror", "stkqy", "stkqy_irds", "stkrt", "stkrt_irds",
    "ctr_stkqy", "ctr_stkrt",
]


def upsert_company(con, row: dict) -> None:
    """company flat 단일 row UPSERT(PK corp_code)."""
    _upsert_many(con, "company", _COMPANY_COLS, ["corp_code"], [row])


def upsert_disclosure(con, rows: list) -> None:
    """공시목록 rows UPSERT(PK rcept_no — 중복 흡수)."""
    _upsert_many(con, "disclosure_meta", _DISCLOSURE_COLS, ["rcept_no"], rows)


def upsert_financials(con, rows: list) -> None:
    """재무 Long rows UPSERT(복합 PK 5축: …+row_idx — 멱등)."""
    pk = ["corp_code", "bsns_year", "reprt_code", "fs_div", "row_idx"]
    _upsert_many(con, "financials_stage", _FINANCIALS_COLS, pk, rows)


def upsert_elestock(con, rows: list) -> None:
    """임원·주요주주 rows 일괄 UPSERT(복합 PK 3축, executemany 1회 — 대용량 대비)."""
    pk = ["corp_code", "rcept_no", "row_ord"]
    _upsert_many(con, "elestock_stage", _ELESTOCK_COLS, pk, rows)


def upsert_major_stock(con, rows: list) -> None:
    """대량보유 상황보고 rows 일괄 UPSERT(복합 PK 3축)."""
    pk = ["corp_code", "rcept_no", "row_ord"]
    _upsert_many(con, "major_stock_stage", _MAJOR_STOCK_COLS, pk, rows)


# ===========================================================================
# Slice 2 — raw 원자 쓰기 + write-ahead 4단계 checkpoint + in_progress 복구 (FR-4)
# ===========================================================================
_CHECKPOINT_PK = (
    "endpoint", "corp_code", "bsns_year", "reprt_code", "fs_div", "bgn_de", "end_de",
)


def _now_kst_iso() -> str:
    """현재 KST 시각 ISO8601(+09:00 포함)."""
    return datetime.now(KST).isoformat()


def _checkpoint_where(unit: Unit):
    """7축 자연키 WHERE 절 + 파라미터 튜플."""
    where = " AND ".join(f"{c}=?" for c in _CHECKPOINT_PK)
    return where, tuple(unit)


def checkpoint_in_progress(con, unit: Unit, raw_path: str) -> None:
    """1단계: job_checkpoint UPSERT status='in_progress' + raw_path → commit(write-ahead intent)."""
    cols = (*_CHECKPOINT_PK, "status", "raw_path", "updated_at")
    placeholders = ",".join("?" for _ in cols)
    conflict = ",".join(_CHECKPOINT_PK)
    con.execute(
        f"INSERT INTO job_checkpoint ({','.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT({conflict}) DO UPDATE SET "
        f"status=excluded.status, raw_path=excluded.raw_path, updated_at=excluded.updated_at",
        (*unit, "in_progress", raw_path, _now_kst_iso()),
    )
    con.commit()


def _set_checkpoint_status(con, unit: Unit, status: str) -> None:
    """해당 7축 단위 status UPDATE → commit. commit 실패 시 전이 미반영(안전 측 실패)."""
    where, params = _checkpoint_where(unit)
    con.execute(
        f"UPDATE job_checkpoint SET status=?, updated_at=? WHERE {where}",
        (status, _now_kst_iso(), *params),
    )
    con.commit()


def checkpoint_done(con, unit: Unit) -> None:
    """4단계: status='done' UPDATE → commit."""
    _set_checkpoint_status(con, unit, "done")


def checkpoint_skipped(con, unit: Unit) -> None:
    """013(데이터없음) → skipped 기록(재호출 방지)."""
    _set_checkpoint_status(con, unit, "skipped")


def checkpoint_failed(con, unit: Unit) -> None:
    """_retry_exhausted/_nonjson 등 → failed 기록(재실행 시 재시도 대상)."""
    _set_checkpoint_status(con, unit, "failed")


def write_raw_atomic(path: Path, data: dict) -> None:
    """
    2단계: raw JSON 원자 쓰기.
    tempfile(같은 디렉토리) → json.dumps(ensure_ascii=False) → flush → fsync → os.replace.
    os.replace 는 동일 FS 원자 rename 이라 부분 쓰기가 최종 경로로 노출되지 않는다.
    실패 시 tmp 파일은 정리하고 예외를 전파한다(최종 경로는 생성 안 됨).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)  # 원자 rename
    except BaseException:
        # 실패 시 tmp 정리 후 전파 — 최종 경로는 절대 부분 파일로 남지 않는다.
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass
        raise


def recover_unit(con, unit: Unit):
    """
    in_progress 단위 복구 신호.
      - in_progress + raw_path 파일 존재  → "reprocess" (API 재호출 없이 raw 에서 2~4단계)
      - in_progress + raw_path 부재        → "recall"    (API 재호출)
      - 그 외(done/skipped/failed/미존재)  → 해당 status 또는 None
    """
    where, params = _checkpoint_where(unit)
    row = con.execute(
        f"SELECT status, raw_path FROM job_checkpoint WHERE {where}", params
    ).fetchone()
    if row is None:
        return None
    status, raw_path = row[0], row[1]
    if status != "in_progress":
        return status
    if raw_path and Path(raw_path).exists():
        return "reprocess"
    return "recall"


# ===========================================================================
# Slice 3 — KST 경계 일일 한도 카운트 + api_call_log 기록 + 진행률 (FR-2, NFR-2)
# ===========================================================================
def log_api_call(con, endpoint, params_hash, status, http_status, elapsed_ms,
                 bytes, now=None) -> None:
    """
    모든 호출 관측 로그. called_at=KST ISO8601(+09:00) → commit.
    now 주입 시 그 시각을, 아니면 실시각(datetime.now(KST))을 기록한다.
    한도 카운트(today_call_count_kst)와 같은 now 기준을 써야 graceful stop 이
    정확하므로, 오케스트레이터는 동일 now 를 전파한다.
    """
    called_at = (now.astimezone(KST).isoformat() if now is not None
                 else _now_kst_iso())
    con.execute(
        "INSERT INTO api_call_log "
        "(endpoint, params_hash, status, http_status, elapsed_ms, bytes, called_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (endpoint, params_hash, status, http_status, elapsed_ms, bytes, called_at),
    )
    con.commit()


def params_hash(**params) -> str:
    """관측용 params 해시(SHA256). resume 단위 식별엔 미사용."""
    key = "&".join(f"{k}={params[k]}" for k in sorted(params))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def today_call_count_kst(con, now=None) -> int:
    """
    오늘(KST) 00:00:00+09:00 이후의 api_call_log 행 수.
    called_at 을 fromisoformat 으로 파싱해 KST 로 변환 후 경계 비교(타임존 혼동 방어).
    now 주입 가능 → 결정적 테스트(시스템 시계 비의존).
    """
    now = now or datetime.now(KST)
    now_kst = now.astimezone(KST)
    midnight = now_kst.replace(hour=0, minute=0, second=0, microsecond=0)
    next_midnight = midnight + timedelta(days=1)
    count = 0
    for (called_at,) in con.execute("SELECT called_at FROM api_call_log"):
        if not called_at:
            continue
        dt = datetime.fromisoformat(called_at).astimezone(KST)
        # 당일 구간 [오늘 0시, 다음날 0시) — 미래 시각 데이터 방어용 상한 포함.
        if midnight <= dt < next_midnight:
            count += 1
    return count


def progress(con) -> dict:
    """진행률: {done, total, today_calls}. today_calls 는 today_call_count_kst 재사용."""
    done = con.execute(
        "SELECT COUNT(*) FROM job_checkpoint WHERE status='done'"
    ).fetchone()[0]
    total = con.execute("SELECT COUNT(*) FROM job_checkpoint").fetchone()[0]
    return {"done": done, "total": total, "today_calls": today_call_count_kst(con)}


# ===========================================================================
# Slice 7 — Parquet 빌드 (staging → year= 파티션 재생성, append 금지) (FR-5, UC-7)
# ===========================================================================
def _write_partitioned(rows, columns, parquet_root: Path, year_filter):
    """
    rows(dict 리스트, 각 row 에 'year' 키 포함)를 year= 파티션 Parquet 으로 전량 재생성.
    existing_data_behavior='delete_matching' 로 대상 파티션을 덮어쓴다(append 금지 → 멱등).
    반환: 기록된 행 수.
    """
    import pyarrow as pa
    import pyarrow.dataset as ds

    if year_filter is not None:
        rows = [r for r in rows if r["year"] == str(year_filter)]
    if not rows:
        return 0

    parquet_root.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist([{c: r.get(c) for c in columns} for r in rows])
    ds.write_dataset(
        table,
        base_dir=str(parquet_root),
        format="parquet",
        partitioning=["year"],
        partitioning_flavor="hive",          # year=YYYY/ 디렉토리
        existing_data_behavior="delete_matching",  # 파티션 덮어쓰기(append 아님)
    )
    return len(rows)


def build_parquet(con, parquet_dir: Path, year_filter=None) -> dict:
    """
    staging(financials_stage / disclosure_meta)을 year= 파티션 Parquet 으로 재생성.
    API 콜 0(staging 만 읽음). 재빌드 멱등(delete_matching).
    year_filter 주면 해당 연도 파티션만 재빌드.
    반환: {'financials_rows': N, 'disclosures_rows': M}.
    """
    parquet_dir = Path(parquet_dir)

    # financials: bsns_year 를 파티션 키(year)로.
    fin_cols = ["year"] + _FINANCIALS_COLS
    fin_rows = []
    for r in con.execute(
        f"SELECT bsns_year AS year, {','.join(_FINANCIALS_COLS)} FROM financials_stage"
    ):
        d = {"year": str(r[0])}
        d.update({c: r[i + 1] for i, c in enumerate(_FINANCIALS_COLS)})
        fin_rows.append(d)
    fin_n = _write_partitioned(
        fin_rows, fin_cols, parquet_dir / "financials", year_filter
    )

    # disclosures: rcept_dt 앞 4자리를 파티션 키(year)로.
    dis_cols = ["year"] + _DISCLOSURE_COLS
    dis_rows = []
    for r in con.execute(
        f"SELECT substr(rcept_dt,1,4) AS year, {','.join(_DISCLOSURE_COLS)} "
        f"FROM disclosure_meta"
    ):
        d = {"year": str(r[0])}
        d.update({c: r[i + 1] for i, c in enumerate(_DISCLOSURE_COLS)})
        dis_rows.append(d)
    dis_n = _write_partitioned(
        dis_rows, dis_cols, parquet_dir / "disclosures", year_filter
    )

    return {"financials_rows": fin_n, "disclosures_rows": dis_n}


# ===========================================================================
# Slice 8 — corp 마스터 갱신(UPSERT + 상폐 전환) + 큐 생성 (UC-1, UC-6, FR-7)
# ===========================================================================
def upsert_corp_master(con, corp_rows: list) -> dict:
    """
    corpCode 목록을 corp 테이블에 UPSERT + 상폐 전환.
      - 각 row UPSERT(PK corp_code). stock_code 있으면 is_listed=1, 없으면 0.
      - 상폐 전환(UC-1-A1): 이번 입력에 없는 기존 is_listed=1 기업은 is_listed=0.
        DELETE 하지 않아 과거 데이터·job_checkpoint 가 보존된다.
      - 재상장: stock_code 와 함께 재등장하면 is_listed=1 복귀.
    반환: {'total', 'listed', 'delisted'(이번에 새로 상폐 전환된 수)}.
    """
    incoming_codes = {r["corp_code"] for r in corp_rows}

    # 1) 상폐 전환 대상: 기존 is_listed=1 중 이번 입력에 없는 기업.
    delisted = 0
    if incoming_codes:
        placeholders = ",".join("?" for _ in incoming_codes)
        cur = con.execute(
            f"UPDATE corp SET is_listed=0 "
            f"WHERE is_listed=1 AND corp_code NOT IN ({placeholders})",
            tuple(incoming_codes),
        )
        delisted = cur.rowcount

    # 2) 입력 UPSERT(stock_code 유무로 is_listed 결정).
    params = [
        (
            r["corp_code"], r.get("corp_name"), r.get("stock_code", ""),
            r.get("modify_date"), 1 if (r.get("stock_code") or "").strip() else 0,
        )
        for r in corp_rows
    ]
    con.executemany(
        "INSERT INTO corp(corp_code, corp_name, stock_code, modify_date, is_listed) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(corp_code) DO UPDATE SET "
        "corp_name=excluded.corp_name, stock_code=excluded.stock_code, "
        "modify_date=excluded.modify_date, is_listed=excluded.is_listed",
        params,
    )
    con.commit()

    total = con.execute("SELECT COUNT(*) FROM corp").fetchone()[0]
    listed = con.execute(
        "SELECT COUNT(*) FROM corp WHERE is_listed=1"
    ).fetchone()[0]
    return {"total": total, "listed": listed, "delisted": delisted}


# 재무 적재 매트릭스 상수
FIN_YEARS = ["2025", "2024", "2023"]  # 최근 3개 연도(현재 2026 기준 2025 결산 포함)
FIN_REPRT_CODES = ["11011", "11012", "11013", "11014"]  # 사업/반기/1분기/3분기
FIN_FS_DIVS = ["CFS", "OFS"]


def _settled_units(con) -> set:
    """checkpoint 가 done/skipped 인 7축 단위 집합(큐에서 제외 대상)."""
    rows = con.execute(
        "SELECT endpoint, corp_code, bsns_year, reprt_code, fs_div, bgn_de, end_de "
        "FROM job_checkpoint WHERE status IN ('done','skipped')"
    ).fetchall()
    return {tuple(r) for r in rows}


def build_queue(con, mode: str = "full", list_bgn="20230101", list_end="20260101",
                sample_corp_codes=None):
    """
    분모(corp WHERE is_listed=1) × 의존성 순서로 7축 Unit 큐를 생성한다.
    순서: company → list(날짜창) → fnlttSinglAcntAll(year×reprt×fs_div) → majorstock → elestock.
    checkpoint done/skipped 단위는 제외(이미 완료). in_progress/failed/미존재는 포함(재시도/신규).
    sample_corp_codes(집합) 주면 분모를 그 corp_code 로만 한정(1% smoke 용).
    """
    from loaders import date_windows  # 지연 import(순환 회피)

    settled = _settled_units(con)
    listed = [
        r[0] for r in con.execute(
            "SELECT corp_code FROM corp WHERE is_listed=1 ORDER BY corp_code"
        )
    ]
    if sample_corp_codes is not None:
        listed = [cc for cc in listed if cc in sample_corp_codes]
    windows = date_windows(list_bgn, list_end)

    queue = []

    def add(unit: Unit):
        if tuple(unit) not in settled:
            queue.append(unit)

    for cc in listed:
        # 1) company
        add(Unit(endpoint="company", corp_code=cc))
        # 2) list (날짜창 단위 — corp_code 별 공시목록)
        for bgn, end in windows:
            add(Unit(endpoint="list", corp_code=cc, bgn_de=bgn, end_de=end))
        # 3) financials (year × reprt × fs_div)
        for year in FIN_YEARS:
            for reprt in FIN_REPRT_CODES:
                for fs in FIN_FS_DIVS:
                    add(Unit(
                        endpoint="fnlttSinglAcntAll", corp_code=cc,
                        bsns_year=year, reprt_code=reprt, fs_div=fs,
                    ))
        # 4) 지분
        add(Unit(endpoint="majorstock", corp_code=cc))
        add(Unit(endpoint="elestock", corp_code=cc))

    return queue
