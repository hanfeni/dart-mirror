#!/usr/bin/env python3
"""
batch.py — 본 배치 오케스트레이터 (큐 순회 + status 분기 + graceful stop)

run_batch 는 build_queue 로 만든 7축 단위 큐를 의존성 순서대로 순회하며
endpoint 별 loader 로 디스패치한다. 일일 한도(daily_cap) graceful stop 과
status 분기(부록 A 결정표)를 담당한다.

graceful stop 규약:
  - 매 단위 처리 전 today_call_count_kst(con, now) >= daily_cap → 즉시 return 0(콜 0).
  - loader 가 DailyLimitReached(020) raise → return 0(checkpoint in_progress 보존).
  - loader 가 그 외 예외(_nonjson/_retry_exhausted 등) raise → 그 단위 checkpoint_failed
    후 다음 단위로 진행(전체 중단 금지).
  - 큐 소진 시 build_parquet 호출 후 return 0.
모든 정상/graceful stop 경로는 exit code 0. 복구불가(분모 없음)만 호출자가 != 0 처리.

파일명이 숫자로 시작하는 02_run_batch.py 는 import 불가라, 핵심 로직은 이 모듈에 둔다.
"""
import storage
import loaders
from dart_client import DailyLimitReached


def _dispatch(con, client, unit, raw_dir, now=None) -> str:
    """단위 endpoint 에 맞는 loader 호출. 반환: loader 의 status 문자열."""
    ep = unit.endpoint
    if ep == "company":
        return loaders.load_company_unit(con, client, unit, raw_dir, now)
    if ep == "list":
        return loaders.load_list_window(con, client, unit, raw_dir, now)
    if ep == "fnlttSinglAcntAll":
        return loaders.load_financials_unit(con, client, unit, raw_dir, now)
    if ep in ("majorstock", "elestock"):
        return loaders.load_stock_unit(con, client, unit, raw_dir, ep, now)
    raise ValueError(f"알 수 없는 endpoint: {ep}")


def run_batch(con, client, raw_dir, parquet_dir,
              mode="full", daily_cap=19500, now=None,
              sample_corp_codes=None) -> int:
    """
    큐를 순회하며 각 단위를 적재한다. 반환: exit code(완료/graceful stop = 0).
    sample_corp_codes(집합) 주면 분모를 그 corp_code 로만 한정(1% smoke 용).
    """
    queue = storage.build_queue(con, mode=mode, sample_corp_codes=sample_corp_codes)

    for unit in queue:
        # 매 단위 전 일일 한도 확인 → 도달 시 콜 없이 graceful stop.
        if storage.today_call_count_kst(con, now) >= daily_cap:
            return 0

        try:
            _dispatch(con, client, unit, raw_dir, now)
        except DailyLimitReached:
            # 020: 오늘 한도 소진 → 전체 graceful stop(in_progress 단위 보존).
            return 0
        except Exception:
            # TransientLoadError(비정상 status: _nonjson/_retry_exhausted/빈응답 등) 및
            # 그 외 모든 예외(네트워크·파싱·DB) → 이 단위만 failed 후 다음 단위로.
            # ⚠️ failed 는 큐에 남아 다음 턴 재시도된다(skipped 와 달리 영구 제외 안 됨).
            storage.checkpoint_failed(con, unit)
            continue

    # 큐 소진 → staging 에서 Parquet 재생성 후 종료.
    storage.build_parquet(con, parquet_dir)
    return 0
