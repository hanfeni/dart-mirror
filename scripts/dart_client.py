#!/usr/bin/env python3
"""
dart_client.py — 모든 DART API 호출이 통과하는 단일 게이트웨이

설계 의도(전략 4번 항목):
  - 분당/일일 한도를 코드에 하드코딩하지 않고 응답 status 로 방어
  - 분당 셀프 캡(기본 500/분 — 1,000 한도 대비 50% 마진, 경계 변동·차단 위험 0)
  - status 코드 분기: 021(분당초과)=backoff 재시도, 020(일일초과)=예외로 중단
  - 모든 호출 결과를 호출자에게 메타(elapsed_ms, status, byte 수)와 함께 반환

probe·본배치 공용. probe 단계에선 DB 기록 없이 메타만 수집한다.
"""
import time
from collections import deque
from pathlib import Path

import requests

BASE = "https://opendart.fss.or.kr/api"

# DART status 코드 (응답 JSON의 "status" 필드)
STATUS_OK = "000"
STATUS_NO_DATA = "013"        # 조회된 데이터 없음 (정상 — 해당 보고서 미존재)
STATUS_RATE_MINUTE = "021"    # 분당 호출 한도 초과 → backoff 후 재시도
STATUS_RATE_DAILY = "020"     # 일일 호출 한도 초과 → 당일 중단


class DailyLimitReached(Exception):
    """일일 한도(020) 도달 — 호출자는 checkpoint 저장 후 종료해야 함."""


class _RateLimiter:
    """분당 호출 수를 셀프 캡하는 슬라이딩 윈도우."""

    def __init__(self, per_minute: int = 500):
        self.per_minute = per_minute
        self._calls = deque()

    def acquire(self):
        now = time.monotonic()
        while self._calls and now - self._calls[0] >= 60.0:
            self._calls.popleft()
        if len(self._calls) >= self.per_minute:
            sleep_for = 60.0 - (now - self._calls[0]) + 0.1
            time.sleep(max(0.0, sleep_for))
        self._calls.append(time.monotonic())


class DartClient:
    def __init__(self, api_key: str, per_minute: int = 500, max_retries: int = 4):
        self.api_key = api_key
        self.limiter = _RateLimiter(per_minute)
        self.max_retries = max_retries
        self.session = requests.Session()

    def get(self, endpoint: str, **params) -> dict:
        """
        endpoint: 'company', 'list', 'fnlttSinglAcntAll' 등 (.json 자동 부착)
        반환: {
          'endpoint', 'status', 'message', 'json', 'rows', 'fields',
          'bytes', 'elapsed_ms', 'http_status'
        }
        """
        url = f"{BASE}/{endpoint}.json"
        q = {"crtfc_key": self.api_key, **params}

        for attempt in range(self.max_retries):
            self.limiter.acquire()
            t0 = time.monotonic()
            resp = self.session.get(url, params=q, timeout=60)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            body = resp.content
            try:
                data = resp.json()
            except ValueError:
                data = {"status": "_nonjson", "message": body[:200].decode("utf-8", "replace")}

            status = data.get("status", "_unknown")

            if status == STATUS_RATE_MINUTE:
                backoff = 2 ** attempt * 5  # 5,10,20,40s
                time.sleep(backoff)
                continue
            if status == STATUS_RATE_DAILY:
                raise DailyLimitReached(f"{endpoint}: {data.get('message')}")

            # rows / fields 추출
            # DART 응답 형태는 2가지:
            #   (A) list 형: {"status","message","list":[{...},...]}  — 대부분의 엔드포인트
            #   (B) flat 형: {"status","message","corp_name",...}     — company(기업개황) 등
            if "list" in data:
                rows = data.get("list") or []
                if isinstance(rows, dict):
                    rows = [rows]
            else:
                # flat 형: status/message 를 제외한 나머지를 단일 row 로 취급
                payload = {k: v for k, v in data.items()
                           if k not in ("status", "message")}
                rows = [payload] if payload else []
            fields = sorted(rows[0].keys()) if rows else []

            return {
                "endpoint": endpoint,
                "status": status,
                "message": data.get("message", ""),
                "json": data,
                "rows": rows,
                "row_count": len(rows),
                "fields": fields,
                "bytes": len(body),
                "elapsed_ms": elapsed_ms,
                "http_status": resp.status_code,
            }

        # 재시도 소진 (계속 021)
        return {
            "endpoint": endpoint, "status": "_retry_exhausted", "message": "rate retries exhausted",
            "json": {}, "rows": [], "row_count": 0, "fields": [],
            "bytes": 0, "elapsed_ms": 0, "http_status": -1,
        }


def load_api_key(root: Path) -> str:
    for line in (root / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("DART_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"')
    raise RuntimeError("DART_API_KEY not found in .env")
