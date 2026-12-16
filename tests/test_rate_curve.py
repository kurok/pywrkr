"""The rate curve must be followed whatever the connection count (#475).

`RateLimiter.acquire` booked each slot at ``1 / rate(now)`` — the rate at the
moment a caller *asked*, not the one that would hold when its slot fell due — so
N connections reserved the next N seconds at the starting rate and a ramp or a
profile was never followed (`-c 50 --rate 10 --rate-ramp 200` sent 41 of ~420).
A zero-rate phase let every waiting connection through: `step:levels=200,0,200`
sent 908 instead of ~400.

These tests drive the limiter on a fake clock, so the count is deterministic
rather than a wall-clock measurement.
"""

from __future__ import annotations

import asyncio
import types
import unittest
from unittest.mock import patch

from pywrkr import traffic_profiles
from pywrkr.traffic_profiles import RateLimiter, parse_traffic_profile


class FakeClock:
    """A monotonic clock that only moves when the test says so."""

    def __init__(self, start: float = 100.0):
        self.now = start
        self.stamps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def module(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(monotonic=self.monotonic)


async def _book(limiter: RateLimiter, clock: FakeClock, duration: float, cap: int) -> None:
    """Claim slots until the limiter refuses, with the clock held still.

    This is the property the bug was about: how many requests the limiter will
    issue inside the window. Holding the clock still is what exposes it — the
    old code booked each slot at the rate that held when the caller *asked*, so
    N callers at one instant reserved N intervals at the starting rate and the
    ramp was never followed. A driven, advancing clock hides that, because the
    clock follows the schedule it is supposed to be measuring (#475).
    """

    async def no_sleep(delay, stop_event=None):  # noqa: ARG001 - signature match
        await asyncio.sleep(0)
        return True

    limiter._sleep = no_sleep  # type: ignore[method-assign]
    deadline = clock.now + duration
    for _ in range(cap):
        allowed = await limiter.acquire(deadline)
        if not allowed:
            return
        # The reserved slot, which is what "when will this request go out" means
        # with the clock held still.
        clock.stamps.append(getattr(limiter, "_last_time", clock.now))


def _book_all(limiter: RateLimiter, duration: float, *, cap: int = 100_000) -> FakeClock:
    clock = FakeClock()
    with patch.object(traffic_profiles, "time", clock.module()):
        asyncio.run(_book(limiter, clock, duration, cap))
    return clock


async def _drive(limiter: RateLimiter, clock: FakeClock, connections: int, duration: float):
    """Run *connections* consumers on a clock that advances with the schedule."""

    async def fake_sleep(delay, stop_event=None):  # noqa: ARG001 - signature match
        clock.now += max(delay, 0.0)
        await asyncio.sleep(0)
        return True

    limiter._sleep = fake_sleep  # type: ignore[method-assign]
    deadline = clock.now + duration

    async def consumer() -> None:
        while True:
            allowed = await limiter.acquire(deadline)
            if not allowed:
                return
            clock.stamps.append(clock.now)

    await asyncio.gather(*[consumer() for _ in range(connections)])


def _run(limiter: RateLimiter, connections: int, duration: float) -> FakeClock:
    clock = FakeClock()
    with patch.object(traffic_profiles, "time", clock.module()):
        asyncio.run(_drive(limiter, clock, connections, duration))
    return clock


def _integral(profile, base: float, duration: float, steps: int = 2000) -> float:
    """Requests a profile asks for over *duration*, by integration."""
    total = 0.0
    for i in range(steps):
        t = (i + 0.5) * duration / steps
        total += profile.rate_at(t, duration, base) * (duration / steps)
    return total


class TestRamp(unittest.TestCase):
    def test_ramp_up_books_the_integral_at_any_concurrency(self):
        duration, start, end = 4.0, 10.0, 200.0
        expected = (start + end) / 2 * duration  # 420
        limiter = RateLimiter(rate=start, end_rate=end, ramp_duration=duration, duration=duration)
        clock = _book_all(limiter, duration)
        self.assertAlmostEqual(len(clock.stamps), expected, delta=expected * 0.05)

    def test_ramp_up_driven_at_many_connections(self):
        duration, start, end = 4.0, 10.0, 200.0
        expected = (start + end) / 2 * duration
        for connections in (4, 10, 50):
            with self.subTest(connections=connections):
                limiter = RateLimiter(
                    rate=start, end_rate=end, ramp_duration=duration, duration=duration
                )
                clock = _run(limiter, connections, duration)
                self.assertAlmostEqual(len(clock.stamps), expected, delta=expected * 0.05)

    def test_ramp_down_matches_the_integral(self):
        duration, start, end = 4.0, 200.0, 10.0
        expected = (start + end) / 2 * duration
        limiter = RateLimiter(rate=start, end_rate=end, ramp_duration=duration, duration=duration)
        clock = _book_all(limiter, duration)
        self.assertAlmostEqual(len(clock.stamps), expected, delta=expected * 0.05)

    def test_the_booked_schedule_tracks_the_curve(self):
        """The last second must carry far more requests than the first."""
        limiter = RateLimiter(rate=10.0, end_rate=200.0, ramp_duration=4.0, duration=4.0)
        clock = _book_all(limiter, 4.0)
        t0 = min(clock.stamps)
        first = sum(1 for t in clock.stamps if t < t0 + 1.0)
        last = sum(1 for t in clock.stamps if t >= t0 + 3.0)
        self.assertGreater(last, first * 3, (first, last))


class TestProfiles(unittest.TestCase):
    CASES = {
        "sine:cycles=2,min=0.2": 100.0,
        "sawtooth": 100.0,
        "square": 100.0,
        "spike:interval=1,multiplier=3": 100.0,
        "business-hours": 100.0,
        "step:levels=20,50,100": 100.0,
    }

    def test_each_profile_kind_matches_its_integral(self):
        duration = 4.0
        for spec, base in self.CASES.items():
            expected = _integral(parse_traffic_profile(spec), base, duration)
            with self.subTest(spec=spec):
                limiter = RateLimiter(
                    rate=base,
                    traffic_profile=parse_traffic_profile(spec),
                    duration=duration,
                )
                clock = _book_all(limiter, duration)
                # A profile's troughs cost a slot at the boundary, so allow the
                # same 5 % the issue asks for.
                self.assertAlmostEqual(len(clock.stamps), expected, delta=expected * 0.05)

    def test_csv_profile_matches_its_integral(self):
        import pathlib
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "p.csv"
            path.write_text("time_sec,rate\n0,20\n2,80\n4,40\n")
            profile = parse_traffic_profile(f"csv:{path}")
            expected = _integral(profile, 100.0, 4.0)
            limiter = RateLimiter(rate=100.0, traffic_profile=profile, duration=4.0)
            clock = _book_all(limiter, 4.0)
            self.assertAlmostEqual(len(clock.stamps), expected, delta=expected * 0.05)


class TestZeroRatePhase(unittest.TestCase):
    def test_a_zero_phase_sends_nothing(self):
        """`step:levels=200,0,200` must be silent in the middle second."""
        profile = parse_traffic_profile("step:levels=200,0,200")
        limiter = RateLimiter(rate=200.0, traffic_profile=profile, duration=3.0)
        clock = _book_all(limiter, 3.0)
        t0 = min(clock.stamps)
        middle = [t for t in clock.stamps if t0 + 1.0 <= t < t0 + 2.0]
        # Nothing may be issued while the curve asks for 0 rps, beyond the one
        # token that straddled the boundary (it accrued while the rate was still
        # 200 and is emitted at the edge). The old code sent one per connection
        # every 0.1 s here.
        self.assertLessEqual(len(middle), 1, f"sent {len(middle)} in the 0-rps phase")
        self.assertAlmostEqual(len(clock.stamps), 400, delta=400 * 0.05)

    def test_a_sine_trough_is_quiet(self):
        profile = parse_traffic_profile("sine:cycles=1,min=0.0")
        limiter = RateLimiter(rate=100.0, traffic_profile=profile, duration=2.0)
        clock = _run(limiter, 50, 2.0)
        t0 = min(clock.stamps)
        # The trough sits at the end of the first cycle.
        trough = [t for t in clock.stamps if t0 + 1.4 <= t < t0 + 1.6]
        self.assertLessEqual(len(trough), 50, f"sent {len(trough)} in the trough")


class TestFlatRateUnchanged(unittest.TestCase):
    def test_count_and_spacing(self):
        limiter = RateLimiter(rate=100.0, duration=2.0)
        connections = 4
        clock = _run(limiter, connections, 2.0)
        self.assertAlmostEqual(len(clock.stamps), 200, delta=2)
        # Each consumer claims its first slot immediately, so the opening
        # `connections` stamps are issued together; from then on the slots are
        # one interval apart.
        ordered = sorted(clock.stamps)
        gaps = [b - a for a, b in zip(ordered, ordered[1:])][connections:]
        # The median slot is the interval; a few slots at the end are issued
        # together when the schedule has fallen a hair behind the clock, which is
        # the limiter catching up rather than a drift.
        self.assertAlmostEqual(sorted(gaps)[len(gaps) // 2], 0.01, delta=0.002)
        on_interval = sum(1 for g in gaps if abs(g - 0.01) < 0.002)
        self.assertGreaterEqual(on_interval, len(gaps) * 0.95, gaps[:8])

    def test_zero_rate_without_a_profile_is_no_limiting(self):
        """A fixed rate of 0 keeps its historical meaning."""
        limiter = RateLimiter(rate=0, duration=1.0)

        async def run() -> bool:
            return await limiter.acquire(deadline=None)

        with patch.object(traffic_profiles, "time", FakeClock().module()):
            self.assertTrue(asyncio.run(run()))


class TestDeadline(unittest.TestCase):
    def test_no_slot_is_issued_past_the_deadline(self):
        duration = 2.0
        limiter = RateLimiter(rate=50.0, duration=duration)
        clock = _run(limiter, 4, duration)
        t0 = min(clock.stamps)
        self.assertLess(max(clock.stamps), t0 + duration + 0.001)
        self.assertAlmostEqual(len(clock.stamps), 100, delta=3)
