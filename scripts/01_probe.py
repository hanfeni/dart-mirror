#!/usr/bin/env python3
"""
01_probe.py — 대표 3사 정찰: 응답 스키마 검증 + 건당 콜 수 실측

목적(전략 검증):
  1) 각 엔드포인트 응답 필드 ↔ 설계 스키마 일치 여부
  2) 재무제표 기업당 '유효 콜 수'(013 데이터없음 제외) 실측
  3) status/응답크기/소요시간 측정 → 본 배치 총량·기간 정교화

DB 는 건드리지 않는다(read-only 정찰).
산출물:
  _probe/raw/{tier}_{corp}_{endpoint}[_{reprt}].json   원본 보존
  _probe/probe_report.json                              집계 메타
  표준출력에 요약 리포트
실행:
  python3 scripts/01_probe.py
"""
import json
from pathlib import Path

from dart_client import DartClient, load_api_key, STATUS_OK, STATUS_NO_DATA

ROOT = Path(__file__).resolve().parent.parent
PROBE_RAW = ROOT / "_probe" / "raw"
REPORT = ROOT / "_probe" / "probe_report.json"

# 대표 3사 (01_fetch_corpcode 결과에서 확정)
SAMPLES = [
    {"tier": "large",  "corp_code": "00126380", "name": "삼성전자", "stock": "005930"},
    {"tier": "medium", "corp_code": "00369657", "name": "리노공업", "stock": "058470"},
    {"tier": "small",  "corp_code": "01170962", "name": "GRT",      "stock": "900290"},
]

# 재무제표: 최근 2년 × 4보고서
YEARS = ["2024", "2023"]
REPRT = {"11011": "사업(연간)", "11012": "반기", "11013": "1분기", "11014": "3분기"}

# 공시목록 조회용 날짜창 (최근 90일 가정 — 본 배치는 더 넓게)
LIST_BGN, LIST_END = "20240101", "20241231"


def save_raw(name: str, data: dict):
    PROBE_RAW.mkdir(parents=True, exist_ok=True)
    (PROBE_RAW / f"{name}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    client = DartClient(load_api_key(ROOT))
    records = []  # 모든 콜의 메타

    def call(tag, endpoint, **params):
        r = client.get(endpoint, **params)
        save_raw(tag, r["json"])
        rec = {k: r[k] for k in
               ("endpoint", "status", "message", "row_count", "fields", "bytes", "elapsed_ms")}
        rec["tag"] = tag
        records.append(rec)
        flag = "OK " if r["status"] == STATUS_OK else f"[{r['status']}]"
        print(f"  {flag} {tag:42s} rows={r['row_count']:>4} "
              f"{r['bytes']:>7,}B {r['elapsed_ms']:>5}ms  fields={len(r['fields'])}")
        return r

    for s in SAMPLES:
        cc, tier = s["corp_code"], s["tier"]
        print(f"\n=== {tier.upper()} : {s['name']} ({cc}) ===")

        # 1) 기업개황
        call(f"{tier}_company", "company", corp_code=cc)

        # 2) 공시목록 (해당 기업, 1년치)
        call(f"{tier}_list", "list",
             corp_code=cc, bgn_de=LIST_BGN, end_de=LIST_END, page_count=100)

        # 3) 재무제표 전체명세 (2년 × 4보고서 = 8콜 시도)
        for year in YEARS:
            for rc, rc_name in REPRT.items():
                call(f"{tier}_fnlttAll_{year}_{rc}", "fnlttSinglAcntAll",
                     corp_code=cc, bsns_year=year, reprt_code=rc, fs_div="CFS")

        # 4) 상세 샘플: 지분(대량보유), 주요사항 일부
        call(f"{tier}_majorstock", "majorstock", corp_code=cc)
        call(f"{tier}_elestock", "elestock", corp_code=cc)

    # ---- 집계 ----
    REPORT.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    summarize(records)


def summarize(records):
    print("\n" + "=" * 70)
    print("집계 리포트")
    print("=" * 70)

    # 재무제표 유효 콜 수 (tier별)
    for tier in ("large", "medium", "small"):
        fin = [r for r in records if r["tag"].startswith(f"{tier}_fnlttAll")]
        ok = [r for r in fin if r["status"] == STATUS_OK]
        nodata = [r for r in fin if r["status"] == STATUS_NO_DATA]
        print(f"\n[{tier}] 재무제표 시도 {len(fin)}콜 중 "
              f"유효(데이터있음) {len(ok)}콜 / 데이터없음 {len(nodata)}콜")

    # 본 배치 호출량 추정
    n_listed = 3967
    per_company_calls = []
    for tier in ("large", "medium", "small"):
        recs = [r for r in records if r["tag"].startswith(f"{tier}_")]
        # 데이터없음(013)도 콜은 1회 소모되므로 전부 카운트
        per_company_calls.append(len(recs))
    avg_calls = sum(per_company_calls) / len(per_company_calls)
    print(f"\n[추정] 샘플 건당 콜 수: {per_company_calls} → 평균 {avg_calls:.1f}콜/기업")
    total = avg_calls * n_listed
    print(f"[추정] 상장사 {n_listed:,}곳 전체 ≈ {total:,.0f}콜")
    print(f"[추정] 일 20,000건 한도 → 최소 {total/20000:.1f}일 "
          f"(재시도·여유 포함 약 {total/20000*1.3:.0f}~{total/20000*1.6:.0f}일)")

    # 응답 크기 → 저장량 추정
    total_bytes = sum(r["bytes"] for r in records)
    avg_bytes = total_bytes / max(len(records), 1)
    print(f"\n[추정] 평균 응답 {avg_bytes:,.0f}B → "
          f"전체 raw ≈ {avg_bytes*total/1e9:.1f}GB (압축 전)")


if __name__ == "__main__":
    main()
