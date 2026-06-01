#!/usr/bin/env python3
"""
02_run_batch.py — 본 배치 entry point (얇은 CLI 래퍼)

핵심 로직은 import 가능한 batch.py(run_batch)에 있다. 이 파일은 파일명이 숫자로
시작해 import 불가하므로 CLI 진입점 역할만 한다:
  - corp 마스터가 비어 있으면 corpCode(단계1) 선행 적재(분모 확보).
  - DartClient + storage.connect 구성 후 batch.run_batch 호출.
  - exit code 그대로 반환(완료/graceful stop=0, 복구불가=!=0).

사용:
  python3 scripts/02_run_batch.py --mode full
  python3 scripts/02_run_batch.py --mode incremental
  python3 scripts/02_run_batch.py --sample-corp-codes 00126380,00369657   # 1% smoke(slice 10)
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import storage  # noqa: E402
import batch  # noqa: E402
from dart_client import DartClient, load_api_key  # noqa: E402

DB_PATH = ROOT / "db" / "dart.sqlite"
RAW_DIR = ROOT / "raw"
PARQUET_DIR = ROOT / "parquet"


def ensure_corp_master(con) -> int:
    """corp 마스터가 비어 있으면 corpCode 선행 적재(분모 확보). 상장사 수 반환."""
    listed = con.execute(
        "SELECT COUNT(*) FROM corp WHERE is_listed=1"
    ).fetchone()[0]
    if listed > 0:
        return listed

    # 단계1: corpCode ZIP 다운로드 → corp UPSERT(상폐 전환).
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "fetch_corpcode", str(ROOT / "scripts" / "00_fetch_corpcode.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    api_key = load_api_key(ROOT)
    xml_bytes = mod.fetch_corpcode_xml(api_key)
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml_bytes)
    rows = [
        {
            "corp_code": (el.findtext("corp_code") or "").strip(),
            "corp_name": (el.findtext("corp_name") or "").strip(),
            "stock_code": (el.findtext("stock_code") or "").strip(),
            "modify_date": (el.findtext("modify_date") or "").strip(),
        }
        for el in root.iter("list")
    ]
    stats = storage.upsert_corp_master(con, rows)
    storage.checkpoint_done(con, storage.Unit(endpoint="corpCode", corp_code="*"))
    print(f"[단계1] corpCode 적재: 상장 {stats['listed']:,} / 전체 {stats['total']:,}")
    return stats["listed"]


def main() -> int:
    ap = argparse.ArgumentParser(description="DART Mirror 본 배치")
    ap.add_argument("--mode", choices=["full", "incremental"], default="full")
    ap.add_argument("--daily-cap", type=int, default=19500)
    ap.add_argument("--sample-corp-codes", default=None,
                    help="쉼표구분 corp_code 리스트(1%% smoke 용 — 분모 한정)")
    args = ap.parse_args()

    con = storage.connect(DB_PATH)
    storage.init_db(con)

    listed = ensure_corp_master(con)
    if listed == 0:
        print("[에러] 상장사 분모가 0 — corpCode 적재 실패", file=sys.stderr)
        return 2

    client = DartClient(load_api_key(ROOT))

    # 1% smoke: 분모를 샘플 corp_code 로 한정(나머지는 is_listed=0 임시 전환은 하지 않고
    # build_queue 가 보는 분모를 좁히기 위해 batch 에 sample 인자를 전달).
    sample = None
    if args.sample_corp_codes:
        sample = set(args.sample_corp_codes.split(","))

    progress = storage.progress(con)
    print(f"[시작] mode={args.mode} 분모={listed:,} "
          f"진행={progress['done']}/{progress['total']} "
          f"오늘콜={progress['today_calls']}")

    code = batch.run_batch(
        con, client, RAW_DIR, PARQUET_DIR,
        mode=args.mode, daily_cap=args.daily_cap,
        sample_corp_codes=sample,
    )

    progress = storage.progress(con)
    print(f"[종료] exit={code} 진행={progress['done']}/{progress['total']} "
          f"오늘콜={progress['today_calls']}")
    return code


if __name__ == "__main__":
    sys.exit(main())
