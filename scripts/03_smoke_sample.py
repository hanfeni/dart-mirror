#!/usr/bin/env python3
"""
03_smoke_sample.py — 본 배치 전 1% 실호출 검증 (slice 10)

목적: 목킹 테스트(104개)는 코드 로직만 검증한다. 본 배치(8만 콜·5~6일) 전에
상장사 1%(~40곳)를 실제 DART API 로 적재해 (a) 목킹 가정 vs 실응답 갭,
(b) 실제 한도/status 동작, (c) 실데이터 정합성(파싱 실패 0)을 검증한다.

오케스트레이터(batch.run_batch)를 그대로 재사용하되 분모만 1% 샘플로 한정한다.
결정적 샘플링: corp_code 해시 mod (100/pct) == 0 → 재실행해도 같은 샘플(멱등 검증 가능).

사용:
  python3 scripts/03_smoke_sample.py --pct 1
산출:
  db/smoke.sqlite, raw/(실 raw), parquet/, SMOKE_RESULT.md
"""
import argparse
import hashlib
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import storage  # noqa: E402
import batch  # noqa: E402
from dart_client import DartClient, load_api_key  # noqa: E402

SMOKE_DB = ROOT / "db" / "smoke.sqlite"
SMOKE_RAW = ROOT / "_smoke" / "raw"
SMOKE_PARQUET = ROOT / "_smoke" / "parquet"


def load_corp_master(con, api_key):
    """corp 마스터가 비면 corpCode 적재. 상장사 수 반환."""
    listed = con.execute(
        "SELECT COUNT(*) FROM corp WHERE is_listed=1"
    ).fetchone()[0]
    if listed:
        return listed

    spec_path = ROOT / "scripts" / "00_fetch_corpcode.py"
    import importlib.util
    spec = importlib.util.spec_from_file_location("fetch_corpcode", str(spec_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    xml_bytes = mod.fetch_corpcode_xml(api_key)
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
    return stats["listed"]


def deterministic_sample(con, pct):
    """corp_code 해시 mod (100/pct)==0 인 상장사 corp_code 집합(결정적)."""
    mod = max(1, round(100 / pct))
    sample = set()
    for (cc,) in con.execute("SELECT corp_code FROM corp WHERE is_listed=1"):
        h = int(hashlib.sha256(cc.encode()).hexdigest(), 16)
        if h % mod == 0:
            sample.add(cc)
    return sample


def write_report(con, sample, listed, elapsed_s):
    """SMOKE_RESULT.md 생성 — 실측 vs 목킹 추정 갭."""
    # status 분포
    status_rows = con.execute(
        "SELECT status, COUNT(*) FROM api_call_log GROUP BY status"
    ).fetchall()
    total_calls = con.execute("SELECT COUNT(*) FROM api_call_log").fetchone()[0]
    # checkpoint 분포
    cp_rows = con.execute(
        "SELECT status, COUNT(*) FROM job_checkpoint GROUP BY status"
    ).fetchall()
    # CFS/OFS 비율
    cfs = con.execute(
        "SELECT COUNT(DISTINCT corp_code) FROM financials_stage WHERE fs_div='CFS'"
    ).fetchone()[0]
    ofs = con.execute(
        "SELECT COUNT(DISTINCT corp_code) FROM financials_stage WHERE fs_div='OFS'"
    ).fetchone()[0]
    fin_rows = con.execute("SELECT COUNT(*) FROM financials_stage").fetchone()[0]
    comp_rows = con.execute("SELECT COUNT(*) FROM company").fetchone()[0]
    disc_rows = con.execute("SELECT COUNT(*) FROM disclosure_meta").fetchone()[0]
    failed = con.execute(
        "SELECT COUNT(*) FROM job_checkpoint WHERE status='failed'"
    ).fetchone()[0]

    n = len(sample)
    calls_per_corp = total_calls / n if n else 0
    est_total = calls_per_corp * listed

    lines = [
        "# DART Mirror — 1% Live Smoke 결과", "",
        f"> 본 배치 전 실호출 검증. 샘플 {n}곳 / 상장사 {listed:,}곳 ({n/listed*100:.2f}%). "
        f"소요 {elapsed_s:.0f}s.", "",
        "## 호출 결과", "",
        f"- 총 API 콜: **{total_calls:,}** (건당 {calls_per_corp:.1f}콜/기업)",
        f"- 실패(failed) 단위: **{failed}**",
        "", "### status 분포", "",
        "| status | 건수 |", "|---|---|",
    ]
    for s, c in status_rows:
        lines.append(f"| {s} | {c} |")
    lines += ["", "### checkpoint 분포", "", "| status | 건수 |", "|---|---|"]
    for s, c in cp_rows:
        lines.append(f"| {s} | {c} |")
    lines += [
        "", "## 데이터 정합성", "",
        f"- company 행: {comp_rows} (샘플 {n}곳 대비 {comp_rows/n*100:.0f}%)",
        f"- financials_stage 행: {fin_rows:,}",
        f"- disclosure_meta 행: {disc_rows:,}",
        f"- 재무 보유 기업: CFS {cfs}곳 / OFS {ofs}곳",
        "", "## 본 배치 재추정 (실측 기반)", "",
        f"- 건당 콜: **{calls_per_corp:.1f}** (목킹 추정 ~20)",
        f"- 상장사 {listed:,}곳 전체 ≈ **{est_total:,.0f}콜**",
        f"- 일 20,000 한도 → **{est_total/20000:.1f}일** "
        f"(재시도 여유 포함 ~{est_total/20000*1.4:.0f}일)",
        "", "## GO 판정", "",
        f"- 파싱 실패(failed): {failed} {'✅ 0' if failed == 0 else '⚠️ >0 — 조사 필요'}",
        f"- company 완전성: {comp_rows}/{n} "
        f"{'✅' if comp_rows == n else '⚠️ 누락 있음'}",
    ]
    (ROOT / "SMOKE_RESULT.md").write_text("\n".join(lines), encoding="utf-8")
    return {
        "total_calls": total_calls, "calls_per_corp": calls_per_corp,
        "est_total": est_total, "failed": failed, "comp_rows": comp_rows,
        "cfs": cfs, "ofs": ofs, "sample": n,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pct", type=float, default=1.0)
    args = ap.parse_args()

    api_key = load_api_key(ROOT)
    con = storage.connect(SMOKE_DB)
    storage.init_db(con)

    print("[1/4] corpCode 분모 확보...")
    listed = load_corp_master(con, api_key)
    print(f"      상장사 {listed:,}곳")

    print(f"[2/4] {args.pct}% 결정적 샘플링...")
    sample = deterministic_sample(con, args.pct)
    print(f"      샘플 {len(sample)}곳: {sorted(sample)[:5]}...")

    print(f"[3/4] 실호출 적재(batch.run_batch, 분모={len(sample)})...")
    client = DartClient(api_key)
    import time
    t0 = time.monotonic()
    code = batch.run_batch(
        con, client, SMOKE_RAW, SMOKE_PARQUET,
        mode="full", daily_cap=19500, sample_corp_codes=sample,
    )
    elapsed = time.monotonic() - t0
    print(f"      exit={code}, 소요 {elapsed:.0f}s")

    print("[4/4] SMOKE_RESULT.md 작성...")
    stats = write_report(con, sample, listed, elapsed)
    print(f"      총 {stats['total_calls']:,}콜 / 건당 {stats['calls_per_corp']:.1f} / "
          f"실패 {stats['failed']} / 본배치 추정 {stats['est_total']:,.0f}콜")
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
