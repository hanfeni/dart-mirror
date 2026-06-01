#!/usr/bin/env python3
"""
00_fetch_corpcode.py — DART corpCode 전체 다운로드 (1콜)

DART의 corpCode.do 는 다른 엔드포인트와 달리 ZIP(→ CORPCODE.xml)을 반환한다.
약 10만 기업의 {corp_code, corp_name, stock_code, modify_date} 를 담고 있으며,
stock_code 가 비어있지 않은 행이 '상장사'다.

산출물:
  - raw/corp_code/CORPCODE.xml         (원본 보존, ELT L0)
  - db/dart.sqlite : corp 테이블        (전체) + 상장사 뷰
실행:
  python3 scripts/00_fetch_corpcode.py
"""
import io
import os
import sqlite3
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "raw" / "corp_code"
DB_PATH = ROOT / "db" / "dart.sqlite"
API_URL = "https://opendart.fss.or.kr/api/corpCode.xml"


def load_api_key() -> str:
    env = ROOT / ".env"
    for line in env.read_text(encoding="utf-8").splitlines():
        if line.startswith("DART_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"')
    raise RuntimeError("DART_API_KEY not found in .env")


def fetch_corpcode_xml(api_key: str) -> bytes:
    """corpCode ZIP 다운로드 → CORPCODE.xml 바이트 반환 + raw 보존."""
    resp = requests.get(API_URL, params={"crtfc_key": api_key}, timeout=60)
    resp.raise_for_status()
    # ZIP 인지 검증 (한도초과/키오류 시 JSON status 가 ZIP 대신 올 수 있음)
    if resp.content[:2] != b"PK":
        raise RuntimeError(f"ZIP 아님 — 응답 선두: {resp.content[:120]!r}")
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        name = zf.namelist()[0]  # CORPCODE.xml
        xml_bytes = zf.read(name)
    (RAW_DIR / "CORPCODE.xml").write_bytes(xml_bytes)
    return xml_bytes


def parse_and_store(xml_bytes: bytes) -> dict:
    root = ET.fromstring(xml_bytes)
    rows = []
    for el in root.iter("list"):
        rows.append((
            (el.findtext("corp_code") or "").strip(),
            (el.findtext("corp_name") or "").strip(),
            (el.findtext("stock_code") or "").strip(),
            (el.findtext("modify_date") or "").strip(),
        ))

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS corp (
            corp_code   TEXT PRIMARY KEY,
            corp_name   TEXT,
            stock_code  TEXT,        -- 빈 문자열이면 비상장
            modify_date TEXT,
            is_listed   INTEGER      -- 1=상장, 0=비상장
        )
    """)
    con.execute("DELETE FROM corp")  # 전체 갱신(마스터)
    con.executemany(
        "INSERT INTO corp(corp_code,corp_name,stock_code,modify_date,is_listed) "
        "VALUES (?,?,?,?,?)",
        [(c, n, s, m, 1 if s else 0) for (c, n, s, m) in rows],
    )
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM corp").fetchone()[0]
    listed = con.execute("SELECT COUNT(*) FROM corp WHERE is_listed=1").fetchone()[0]
    con.close()
    return {"total": total, "listed": listed}


def main():
    api_key = load_api_key()
    print("[1/3] corpCode ZIP 다운로드 중...")
    xml_bytes = fetch_corpcode_xml(api_key)
    print(f"      raw 보존: {RAW_DIR/'CORPCODE.xml'} ({len(xml_bytes):,} bytes)")
    print("[2/3] XML 파싱 + SQLite 적재 중...")
    stats = parse_and_store(xml_bytes)
    print(f"[3/3] 완료 — 전체 {stats['total']:,}개 / 상장사 {stats['listed']:,}개")


if __name__ == "__main__":
    main()
