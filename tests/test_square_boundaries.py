import pytest

from pywrkr.traffic_profiles import RateLimiter, SquareProfile


@pytest.mark.parametrize(
    "origin,duration,slot", [(10_000_000.0, 1.0, 23 / 30), (262144.0, 0.1, None)]
)
def test_square_slot_search_crosses_rounded_boundaries(origin, duration, slot, monkeypatch):
    limiter = RateLimiter(2, traffic_profile=SquareProfile(), duration=duration)
    limiter._start_time = origin
    lookup = limiter._next_breakpoint
    calls = 0

    def bounded(t):
        nonlocal calls
        calls += 1
        assert calls <= 40, "square phase did not advance"
        return lookup(t)

    monkeypatch.setattr(limiter, "_next_breakpoint", bounded)
    release = limiter._advance_one_slot(origin, origin + duration)
    if slot is None:
        assert release is None
    else:
        assert release - origin == pytest.approx(slot)
