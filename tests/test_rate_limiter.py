#!/usr/bin/env python3
"""
test_rate_limiter.py — 분당 셀프캡(_RateLimiter) 검증

사용자 요구: 분당 제한을 반드시 지키면서(차단 방지) 하루 한도를 충분히 소진.
분당 캡이 정확히 동작하지 않으면 DART 측 차단(handicap)이 발생하므로 핵심 안전장치다.

시간 의존 컴포넌트라 dart_client.time 을 가상 시계로 목킹해 결정적으로 검증한다:
  - per_minute 까지는 sleep 없이 통과(분당 한도 내).
  - per_minute 초과 시 sleep 발생(분당 초과 차단).
  - 60초 경과 후 윈도우가 비워져 다시 통과(슬라이딩 윈도우).
실제 네트워크/실시간 대기는 없다(가상 시계).
"""
import dart_client


class _FakeClock:
    """time.monotonic/sleep 을 대체하는 가상 시계. sleep 시 시각이 진행된다."""

    def __init__(self):
        self.t = 0.0
        self.sleeps = []  # sleep 호출 인자 기록

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds  # 가상 시간 진행(실제 대기 없음)

    def advance(self, seconds):
        """테스트에서 명시적으로 시간을 흘린다(콜 사이 간격 모사)."""
        self.t += seconds


def _patch_clock(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(dart_client.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(dart_client.time, "sleep", clock.sleep)
    return clock


def test_default_per_minute_is_500():
    """기본 분당 캡은 500(1,000 한도 대비 50% 마진 — 차단 위험 0)."""
    # Arrange & Act
    limiter = dart_client._RateLimiter()
    client = dart_client.DartClient(api_key="dummy")

    # Assert: 안전 마진 500 이 기본값.
    assert limiter.per_minute == 500
    assert client.limiter.per_minute == 500


def test_under_cap_no_sleep(monkeypatch):
    """per_minute 회까지는 sleep 없이 통과한다(분당 한도 내, 즉시 호출)."""
    # Arrange: 가상 시계 + 캡 500.
    clock = _patch_clock(monkeypatch)
    limiter = dart_client._RateLimiter(per_minute=500)

    # Act: 같은 순간에 500회 acquire(시간 진행 없음).
    for _ in range(500):
        limiter.acquire()

    # Assert: 500회까지는 한 번도 sleep 하지 않는다.
    assert clock.sleeps == [], "분당 캡 이내(500회)는 대기 없이 통과해야 한다"


def test_over_cap_triggers_sleep(monkeypatch):
    """501번째 호출은 분당 캡을 넘으므로 sleep 으로 차단된다."""
    # Arrange: 같은 순간에 500회 채운 뒤 1회 더.
    clock = _patch_clock(monkeypatch)
    limiter = dart_client._RateLimiter(per_minute=500)
    for _ in range(500):
        limiter.acquire()
    assert clock.sleeps == []  # 전제: 500까지는 무대기

    # Act: 501번째 호출(분당 초과).
    limiter.acquire()

    # Assert: sleep 이 1회 발생(분당 한도를 넘지 않도록 대기) + ~60초 근처.
    assert len(clock.sleeps) == 1, "501번째 호출은 분당 캡 초과로 sleep 해야 한다"
    assert 59.0 <= clock.sleeps[0] <= 61.0, "윈도우가 비워질 때까지(~60초) 대기"


def test_sliding_window_releases_after_60s(monkeypatch):
    """60초가 지나면 윈도우가 비워져 다시 캡만큼 통과한다(슬라이딩 윈도우)."""
    # Arrange: 500회 채움(t=0).
    clock = _patch_clock(monkeypatch)
    limiter = dart_client._RateLimiter(per_minute=500)
    for _ in range(500):
        limiter.acquire()

    # Act: 61초 경과 후 다시 500회 — 이전 윈도우가 만료됐으므로 무대기여야 한다.
    clock.advance(61.0)
    for _ in range(500):
        limiter.acquire()

    # Assert: 두 번째 배치도 sleep 0(60초 경과로 윈도우 비워짐).
    assert clock.sleeps == [], "60초 경과 후엔 윈도우가 비워져 다시 무대기로 통과해야 한다"


def test_throughput_never_exceeds_cap_per_minute(monkeypatch):
    """임의의 호출 패턴에서도 어떤 60초 윈도우든 per_minute 를 절대 넘지 않는다."""
    # Arrange: 가상 시계 + 캡 500. 콜마다 미세 간격(0.05s)으로 1200회 시도.
    clock = _patch_clock(monkeypatch)
    limiter = dart_client._RateLimiter(per_minute=500)
    timestamps = []

    # Act: 1200회 acquire — 매번 직후 시각을 기록(콜 사이 0.05s 진행).
    for _ in range(1200):
        limiter.acquire()
        timestamps.append(clock.t)
        clock.advance(0.05)

    # Assert: 슬라이딩 60초 윈도우 어디를 잡아도 호출 수 <= 500.
    for i, t in enumerate(timestamps):
        in_window = sum(1 for ts in timestamps if t - 60.0 < ts <= t)
        assert in_window <= 500, (
            f"60초 윈도우 내 호출 수 {in_window} > 500 — 분당 캡 위반(차단 위험)"
        )
