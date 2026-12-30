"""The rate curve must be followed whatever the connection count (#475).

`RateLimiter.acquire` booked each slot at ``1 / rate(now)`` -- the rate at the
moment a caller *asked*, not the one that would hold when its slot fell due -- so
N connections reserved the next N seconds at the starting rate and a ramp or a
profile was never followed (`-c 50 --rate 10 --rate-ramp 200` sent 41 of ~420).
A zero-rate phase let every waiting connection through: `step:levels=200,0,200`
sent 908 instead of ~400.

The tests run the limiter on a fake clock in which sleepers wake in the order of
their wake-up times (a heap), like a real event loop. A clock that simply adds
every sleeper's delay to a shared "now" lets one connection's wait pay for
everybody's and hides the bugs this file is about.
"""

from __future__ import annotations

import asyncio
import heapq
import math
import pathlib
import random
import tempfile
import types
import unittest
from unittest.mock import patch

from pywrkr import traffic_profiles
from pywrkr.traffic_profiles import (
    CsvProfile,
    RateLimiter,
    TrafficProfile,
    parse_traffic_profile,
)
from tests.helpers import guard

CONNECTIONS = (1, 10, 50)


class Sim:
    """A monotonic clock plus an event loop driver; sleepers wake in time order."""

    def __init__(
        self,
        start: float = 100.0,
        stalls: "list[tuple[float, float]] | None" = None,
        jitter: float = 0.0,
    ):
        self.start = start
        # A sleeper wakes up to `jitter` seconds after its time, like a busy loop.
        self.jitter = jitter
        self.rng = random.Random(475)
        self.now = start
        self.heap: list = []
        self.seq = 0
        self.stamps: list[float] = []
        # (elapsed, length): the first wake-up at or after `elapsed` finds the
        # clock `length` seconds later -- a stalled server or a blocked loop.
        self.stalls = sorted(stalls or [])

    def monotonic(self) -> float:
        return self.now

    def module(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(monotonic=self.monotonic)

    async def sleep(self, delay: float, stop_event=None) -> bool:  # noqa: ARG002
        fut = asyncio.get_running_loop().create_future()
        late = self.rng.uniform(0.0, self.jitter) if self.jitter else 0.0
        heapq.heappush(self.heap, (self.now + max(delay, 0.0) + late, self.seq, fut))
        self.seq += 1
        await fut
        return True

    async def run(self, tasks: list) -> None:
        while not all(t.done() for t in tasks):
            for _ in range(4):
                await asyncio.sleep(0)
            if all(t.done() for t in tasks):
                break
            if not self.heap:
                raise AssertionError("every connection is blocked and nothing will wake it")
            when, _, fut = heapq.heappop(self.heap)
            self.now = max(self.now, when)
            if self.stalls and self.now - self.start >= self.stalls[0][0]:
                self.now += self.stalls.pop(0)[1]
            fut.set_result(None)
        for t in tasks:
            t.result()

    def elapsed(self) -> "list[float]":
        return [s - self.start for s in self.stamps]


def run_sim(
    make,
    connections: int,
    duration: float,
    *,
    stalls=None,
    latency: float = 0.0,
    jitter: float = 0.0,
    use_deadline: bool = True,
) -> "tuple[Sim, RateLimiter]":
    sim = Sim(stalls=stalls, jitter=jitter)
    with patch.object(traffic_profiles, "time", sim.module()):

        async def main() -> RateLimiter:
            limiter = make()
            limiter._sleep = sim.sleep  # type: ignore[method-assign]
            guard(limiter)
            deadline = sim.now + duration if use_deadline else None

            async def consumer() -> None:
                while await limiter.acquire(deadline):
                    sim.stamps.append(sim.now)
                    if latency:
                        await sim.sleep(latency)

            tasks = [asyncio.ensure_future(consumer()) for _ in range(connections)]
            await sim.run(tasks)
            return limiter

        limiter = asyncio.run(main())
    return sim, limiter


def expected_count(profile: TrafficProfile, base: float, duration: float) -> float:
    return profile.average_rate(duration, duration, base, steps=200_000) * duration


def count_between(times: "list[float]", lo: float, hi: float) -> int:
    return sum(1 for t in times if lo <= t < hi)


def window_expected(profile, base, duration, lo, hi) -> float:
    a = profile.average_rate(lo, duration, base, 100_000) * lo if lo > 0 else 0.0
    b = profile.average_rate(hi, duration, base, 100_000) * hi
    return b - a


class TestRamp(unittest.TestCase):
    def test_ramp_up_and_down_at_any_concurrency(self):
        duration = 4.0
        for start, end in ((10.0, 200.0), (200.0, 10.0)):
            expected = (start + end) / 2 * duration
            for c in CONNECTIONS:
                with self.subTest(start=start, end=end, connections=c):
                    sim, _ = run_sim(
                        lambda: RateLimiter(
                            rate=start, end_rate=end, ramp_duration=duration, duration=duration
                        ),
                        c,
                        duration,
                    )
                    self.assertAlmostEqual(len(sim.stamps), expected, delta=expected * 0.02)

    def test_a_ramp_follows_the_curve_second_by_second(self):
        sim, _ = run_sim(
            lambda: RateLimiter(rate=10.0, end_rate=200.0, ramp_duration=4.0, duration=4.0),
            50,
            4.0,
        )
        t = sim.elapsed()
        for k in range(4):
            lo, hi = float(k), float(k + 1)
            expected = (10 + 190 * lo / 4 + 10 + 190 * hi / 4) / 2
            self.assertAlmostEqual(count_between(t, lo, hi), expected, delta=expected * 0.04 + 2)


class TestSteepSlopes(unittest.TestCase):
    """A slot placed by the middle of a step shifts the curve: up to 12 % off."""

    def _count(self, make, c, duration):
        return len(run_sim(make, c, duration)[0].stamps)

    def test_steep_ramps(self):
        for start, end, duration in ((1000.0, 1.0, 1.0), (1.0, 1000.0, 1.0), (400.0, 1.0, 0.5)):
            want = (start + end) / 2 * duration
            for c in CONNECTIONS:
                got = self._count(
                    lambda: RateLimiter(
                        start, end_rate=end, ramp_duration=duration, duration=duration
                    ),
                    c,
                    duration,
                )
                with self.subTest(start=start, end=end, connections=c):
                    self.assertAlmostEqual(got, want, delta=want * 0.005 + 1)

    def test_steep_profiles(self):
        csv = CsvProfile.from_points(
            "x", [(0.2 * i, 0 if i % 2 else 120) for i in range(21)], False
        )
        for profile, base in (
            (parse_traffic_profile("sawtooth:cycles=13"), 1000.0),
            (parse_traffic_profile("sine:cycles=13,min=0"), 1000.0),
            (parse_traffic_profile("business-hours"), 1000.0),
            (csv, 100.0),
        ):
            want = expected_count(profile, base, 4.0)
            for c in CONNECTIONS:
                got = self._count(
                    lambda: RateLimiter(base, traffic_profile=profile, duration=4.0), c, 4.0
                )
                with self.subTest(profile=profile.describe(), connections=c):
                    self.assertAlmostEqual(got, want, delta=want * 0.005 + 1)


class TestLateCallers(unittest.TestCase):
    """Callers that wake a little late keep the curve: their unused credit counts."""

    def test_wakeups_up_to_a_few_slots_late_lose_nothing(self):
        duration = 4.0
        # Every wake-up is up to 20 ms late, two slots at the top of the ramp, so
        # a caller often finds its slot already past. One connection (and two)
        # leaves nobody else to cover for it: only the credit does.
        for c in (1, 2):
            sim, _ = run_sim(
                lambda: RateLimiter(20.0, end_rate=100.0, ramp_duration=4.0, duration=4.0),
                c,
                duration,
                jitter=0.02,
            )
            with self.subTest(connections=c):
                self.assertAlmostEqual(len(sim.stamps), 240.0, delta=240 * 0.03)

    def test_a_late_sawtooth_keeps_its_count(self):
        profile = parse_traffic_profile("sawtooth")
        expected = expected_count(profile, 100.0, 4.0)
        sim, _ = run_sim(
            lambda: RateLimiter(100.0, traffic_profile=profile, duration=4.0), 1, 4.0, jitter=0.02
        )
        self.assertAlmostEqual(len(sim.stamps), expected, delta=expected * 0.03)


class TestProfiles(unittest.TestCase):
    CASES = {
        "sine:cycles=2,min=0.2": 100.0,
        "sine:cycles=1,min=0": 100.0,
        "sawtooth": 100.0,
        "square": 100.0,
        "spike:interval=1,multiplier=3": 100.0,
        "business-hours": 100.0,
        "step:levels=20,50,100": 100.0,
        "step:levels=200,0,200": 200.0,
    }

    def test_each_profile_kind_matches_its_integral_at_any_concurrency(self):
        duration = 4.0
        for spec, base in self.CASES.items():
            profile = parse_traffic_profile(spec)
            expected = expected_count(profile, base, duration)
            for c in CONNECTIONS:
                with self.subTest(spec=spec, connections=c):
                    sim, _ = run_sim(
                        lambda: RateLimiter(
                            rate=base,
                            traffic_profile=parse_traffic_profile(spec),
                            duration=duration,
                        ),
                        c,
                        duration,
                    )
                    self.assertAlmostEqual(len(sim.stamps), expected, delta=expected * 0.02 + 1)

    def test_a_sawtooth_follows_the_curve_in_each_half_second(self):
        duration, base = 4.0, 100.0
        profile = parse_traffic_profile("sawtooth")
        for c in CONNECTIONS:
            sim, _ = run_sim(
                lambda: RateLimiter(rate=base, traffic_profile=profile, duration=duration),
                c,
                duration,
            )
            t = sim.elapsed()
            for k in range(8):
                lo, hi = k * 0.5, (k + 1) * 0.5
                want = window_expected(profile, base, duration, lo, hi)
                with self.subTest(connections=c, window=lo):
                    self.assertAlmostEqual(count_between(t, lo, hi), want, delta=want * 0.05 + 2)

    def test_csv_profile_matches_its_integral(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "p.csv"
            path.write_text("time_sec,rate\n0,20\n2,80\n4,40\n")
            profile = parse_traffic_profile(f"csv:{path}")
            expected = expected_count(profile, 100.0, 4.0)
            for c in CONNECTIONS:
                with self.subTest(connections=c):
                    sim, _ = run_sim(
                        lambda: RateLimiter(rate=100.0, traffic_profile=profile, duration=4.0),
                        c,
                        4.0,
                    )
                    self.assertAlmostEqual(len(sim.stamps), expected, delta=expected * 0.02 + 1)

    def test_csv_with_a_short_spike_and_a_zero_phase(self):
        points = [(0, 0), (1, 0), (1, 5000), (1.03, 5000), (1.03, 0), (2, 0), (2, 100)]
        profile = CsvProfile.from_points("x", points, False)
        for c in CONNECTIONS:
            sim, _ = run_sim(
                lambda: RateLimiter(rate=100.0, traffic_profile=profile, duration=3.0), c, 3.0
            )
            t = sim.elapsed()
            with self.subTest(connections=c):
                self.assertAlmostEqual(count_between(t, 0.99, 1.031), 150, delta=2)
                self.assertEqual(count_between(t, 1.031, 2.0), 0)
                self.assertAlmostEqual(count_between(t, 2.0, 3.0), 100, delta=2)


class TestZeroRatePhase(unittest.TestCase):
    def _limiter(self):
        return RateLimiter(
            rate=200.0, traffic_profile=parse_traffic_profile("step:levels=200,0,200"), duration=3.0
        )

    def test_a_zero_phase_sends_nothing_and_ends_on_time(self):
        for c in CONNECTIONS:
            with self.subTest(connections=c):
                sim, _ = run_sim(self._limiter, c, 3.0)
                t = sim.elapsed()
                # Only the token that accrued before 1.0 may leave at the edge.
                self.assertEqual(count_between(t, 1.0005, 2.0), 0)
                after = min(x for x in t if x >= 2.0)
                # Sending resumes within one slot (5 ms) of the end of the phase.
                self.assertLess(after, 2.0 + 0.0051)
                self.assertAlmostEqual(len(t), 400, delta=8)

    def test_a_zero_phase_survives_a_fast_restart_rate(self):
        # 5000 rps: a step of 0.05 s is 250 requests, so a late restart is visible.
        profile = parse_traffic_profile("step:levels=5000,0,5000")
        for c in CONNECTIONS:
            sim, _ = run_sim(
                lambda: RateLimiter(rate=5000.0, traffic_profile=profile, duration=3.0), c, 3.0
            )
            expected = expected_count(profile, 5000.0, 3.0)
            with self.subTest(connections=c):
                self.assertAlmostEqual(len(sim.stamps), expected, delta=expected * 0.01)

    def test_a_sine_trough_is_quiet(self):
        profile = parse_traffic_profile("sine:cycles=1,min=0.0")
        for c in CONNECTIONS:
            sim, _ = run_sim(
                lambda: RateLimiter(rate=100.0, traffic_profile=profile, duration=2.0), c, 2.0
            )
            # The trough is at 1.5 s; within 50 ms of it the rate is under 0.7 rps.
            got = count_between(sim.elapsed(), 1.45, 1.55)
            with self.subTest(connections=c):
                self.assertLessEqual(got, 1)


class TestShortPhases(unittest.TestCase):
    def test_blind_profile_dropping_to_zero_mid_step_recomputes_midpoint_rate(self):
        class DropProfile(TrafficProfile):
            def rate_at(self, elapsed, duration, base_rate):
                return 0.0 if elapsed >= 0.015 else 100.0 * (1.0 - elapsed / 0.015)

        limiter = RateLimiter(rate=100.0, traffic_profile=DropProfile(), duration=1.0)
        limiter._start_time = 0.0

        def analytical_slot_time(need):
            # Integral of 100 * (1 - t / 0.015) from 0 to t.
            return 0.015 * (1.0 - math.sqrt(1.0 - 2.0 * need / (100.0 * 0.015)))

        for need in (0.5, 0.1):
            with self.subTest(need=need):
                self.assertAlmostEqual(
                    limiter._advance_one_slot(0.0, 1.0, need=need),
                    analytical_slot_time(need),
                    places=6,
                )

    def test_a_square_wave_with_a_zero_low_phase(self):
        # 13 cycles in 4 s: each half cycle is 0.154 s, three steps of 0.05 s.
        profile = parse_traffic_profile("square:cycles=13,low=0")
        expected = expected_count(profile, 1000.0, 4.0)
        for c in CONNECTIONS:
            sim, _ = run_sim(
                lambda: RateLimiter(rate=1000.0, traffic_profile=profile, duration=4.0), c, 4.0
            )
            with self.subTest(connections=c):
                self.assertAlmostEqual(len(sim.stamps), expected, delta=expected * 0.01)

    def test_a_spike_shorter_than_the_search_step(self):
        spec = "spike:interval=1,spike_dur=0.03,multiplier=20,baseline=0"
        profile = parse_traffic_profile(spec)
        expected = expected_count(profile, 1000.0, 5.0)  # 5 x 0.03 x 20000
        for c in CONNECTIONS:
            sim, _ = run_sim(
                lambda: RateLimiter(rate=1000.0, traffic_profile=profile, duration=5.0), c, 5.0
            )
            with self.subTest(connections=c):
                self.assertAlmostEqual(len(sim.stamps), expected, delta=expected * 0.02)
                # and nothing leaves between spikes
                outside = [t for t in sim.elapsed() if (t % 1.0) > 0.0305]
                self.assertEqual(len(outside), 0, outside[:5])

    def test_a_custom_profile_that_reports_no_breakpoints_resumes_on_time(self):
        class Gate(TrafficProfile):
            def rate_at(self, elapsed, duration, base_rate):
                return 0.0 if 1.0 <= elapsed < 2.0 else base_rate

        sim, _ = run_sim(
            lambda: RateLimiter(rate=1000.0, traffic_profile=Gate(), duration=3.0), 10, 3.0
        )
        t = sim.elapsed()
        self.assertEqual(count_between(t, 1.001, 2.0), 0)
        self.assertLess(min(x for x in t if x >= 2.0), 2.0 + 0.003)
        self.assertAlmostEqual(len(t), 2000, delta=20)


class TestSlotsFollowTheLastSlot(unittest.TestCase):
    def test_a_slot_comes_from_the_last_slot_not_from_now(self):
        """A caller 40 ms late claims the slot that was due, not one from now."""
        sim = Sim()
        with patch.object(traffic_profiles, "time", sim.module()):

            async def main():
                limiter = RateLimiter(
                    rate=100.0, traffic_profile=parse_traffic_profile("step:100,100"), duration=10
                )
                slept: list[float] = []

                async def note_sleep(delay, stop_event=None):  # noqa: ARG001
                    slept.append(delay)  # a wait here is a failure, not a hang
                    return True

                limiter._sleep = note_sleep  # type: ignore[method-assign]
                await limiter.acquire()
                last = limiter._last_time
                sim.now += 0.04
                await limiter.acquire()  # due at last + 10 ms, already past
                return last, limiter._last_time, slept

            last, after, slept = asyncio.run(main())
        self.assertAlmostEqual(after, last + 0.01, places=9)
        self.assertEqual(slept, [])

    def test_the_slot_search_integrates_from_the_last_slot(self):
        limiter = RateLimiter(
            rate=100.0, traffic_profile=parse_traffic_profile("step:100,100"), duration=10
        )
        limiter._start_time = 100.0
        self.assertAlmostEqual(limiter._advance_one_slot(100.5, None), 100.51, places=9)


class TestBurstAfterAStall(unittest.TestCase):
    """The backlog of a stalled clock is bounded, not sent at once."""

    def _burst(self, make, c, stall_at, length, duration, window=0.001):
        sim, _ = run_sim(make, c, duration, stalls=[(stall_at, length)], latency=0.0)
        t = sim.elapsed()
        # first release after the stall
        resume = min(x for x in t if x >= stall_at + length)
        return sim, resume, count_between(t, resume, resume + window)

    def test_a_flat_rate_does_not_catch_up_a_whole_outage(self):
        for c in CONNECTIONS:
            sim, resume, burst = self._burst(
                lambda: RateLimiter(rate=200.0, duration=6.0), c, 1.0, 2.0, 6.0
            )
            bound = 200.0 * RateLimiter._MAX_CREDIT
            with self.subTest(connections=c):
                # rate x bound, plus the one request per connection in flight
                # and a slot of slack; an unbounded credit sends ~400 here.
                self.assertLessEqual(burst, bound + c + 2, (resume, burst))
                # and the run is short of the outage, as on main
                self.assertLess(len(sim.stamps), 200 * 6 - 200 * 1.5)

    def test_a_shaped_rate_does_not_catch_up_either(self):
        for spec in ("sine:cycles=2,min=0.5", "sawtooth"):
            for c in CONNECTIONS:
                profile = parse_traffic_profile(spec)
                _, _, burst = self._burst(
                    lambda: RateLimiter(rate=200.0, traffic_profile=profile, duration=6.0),
                    c,
                    1.0,
                    2.0,
                    6.0,
                )
                with self.subTest(spec=spec, connections=c):
                    self.assertLessEqual(burst, 200 * RateLimiter._MAX_CREDIT + c + 2)

    def test_a_stall_into_a_zero_phase_sends_nothing_in_it(self):
        profile = parse_traffic_profile("step:levels=200,0,200")
        for c in CONNECTIONS:
            sim, _ = run_sim(
                lambda: RateLimiter(rate=200.0, traffic_profile=profile, duration=6.0),
                c,
                6.0,
                stalls=[(1.0, 1.5)],
            )
            t = sim.elapsed()
            with self.subTest(connections=c):
                # Each connection may still release the one slot it booked
                # before the stall; nothing is booked or released after that.
                self.assertLessEqual(count_between(t, 2.0005, 4.0), c + 1)
                self.assertEqual(count_between(t, 2.6, 4.0), 0)

    def test_the_credit_is_bounded_at_the_limiter_too(self):
        sim = Sim()
        with patch.object(traffic_profiles, "time", sim.module()):

            async def main():
                limiter = RateLimiter(rate=100.0, duration=60)
                await limiter.acquire()
                sim.now += 5.0
                await limiter.acquire()
                return limiter

            limiter = asyncio.run(main())
        self.assertGreaterEqual(limiter._last_time, sim.now - RateLimiter._MAX_CREDIT)


class TestFlatRate(unittest.TestCase):
    def test_count_and_spacing_at_any_concurrency(self):
        for c in CONNECTIONS:
            sim, _ = run_sim(lambda: RateLimiter(rate=100.0, duration=2.0), c, 2.0)
            with self.subTest(connections=c):
                self.assertAlmostEqual(len(sim.stamps), 200, delta=2)
                t = sorted(sim.elapsed())
                gaps = [b - a for a, b in zip(t, t[1:])][c:]
                self.assertAlmostEqual(sorted(gaps)[len(gaps) // 2], 0.01, delta=1e-6)

    def test_slots_are_the_closed_form_bit_for_bit(self):
        for rate in (0.1, 1.0, 3.0, 7.0, 100.0, 12345.6):
            sim = Sim()
            with patch.object(traffic_profiles, "time", sim.module()):

                async def main():
                    limiter = RateLimiter(rate=rate)
                    limiter._sleep = sim.sleep  # type: ignore[method-assign]
                    await limiter.acquire()
                    slots = []
                    for _ in range(50):
                        # the clock never overtakes the schedule: no credit used
                        await limiter.acquire(None)
                        slots.append(limiter._last_time)
                    return slots

                async def driver():
                    task = asyncio.ensure_future(main())
                    await sim.run([task])
                    return task.result()

                slots = asyncio.run(driver())
            want = []
            x = 100.0
            for _ in range(50):
                x = x + 1.0 / rate
                want.append(x)
            self.assertEqual(slots, want, rate)

    def test_the_first_flat_request_is_immediate(self):
        sim = Sim()
        with patch.object(traffic_profiles, "time", sim.module()):
            limiter = RateLimiter(rate=1.0, duration=5)
            self.assertTrue(asyncio.run(limiter.acquire(sim.now + 5)))
        self.assertEqual(sim.now, 100.0)

    def test_zero_rate_without_a_profile_is_no_limiting(self):
        """A fixed rate of 0 keeps its historical meaning: every acquire is allowed."""
        sim = Sim()
        with patch.object(traffic_profiles, "time", sim.module()):
            limiter = RateLimiter(rate=0, duration=1.0)

            async def many():
                return [await limiter.acquire(None) for _ in range(20)]

            self.assertEqual(asyncio.run(many()), [True] * 20)


class TestFirstRequest(unittest.TestCase):
    def test_a_profile_that_starts_at_zero_sends_nothing_at_t0(self):
        profile = parse_traffic_profile("step:levels=0,100")
        for c in CONNECTIONS:
            sim, _ = run_sim(
                lambda: RateLimiter(rate=100.0, traffic_profile=profile, duration=2.0), c, 2.0
            )
            t = sim.elapsed()
            with self.subTest(connections=c):
                self.assertGreaterEqual(min(t), 1.0)
                self.assertAlmostEqual(len(t), 100, delta=3)

    def test_a_profile_that_starts_above_zero_sends_at_once(self):
        profile = parse_traffic_profile("step:levels=100,100")
        sim, _ = run_sim(
            lambda: RateLimiter(rate=100.0, traffic_profile=profile, duration=1.0), 1, 1.0
        )
        self.assertEqual(sim.elapsed()[0], 0.0)


class TestTheSearchStops(unittest.TestCase):
    """The slot search is bounded: it refuses instead of hanging the event loop.

    A broken search is caught by `guard`, which raises after a fixed number of
    rate lookups; without it the test would hang, because nothing can interrupt
    a loop that never awaits.
    """

    def _ending_at_zero(self, **kw):
        # About 2 requests while the rate falls from 100 to 0 in 50 ms, then 0 for ever.
        profile = CsvProfile.from_points("x", [(0, 100), (0.05, 0)], False)
        return RateLimiter(100, traffic_profile=profile, **kw)

    def _check(self, make, *, deadline_in, lookups, c=1):
        sim, limiter = run_sim(make, c, deadline_in or 0, use_deadline=deadline_in is not None)
        self.assertLessEqual(len(sim.stamps), 7)
        self.assertGreaterEqual(len(sim.stamps), 2)
        self.assertLess(limiter._guard_calls[0], lookups)
        return sim, limiter

    def test_a_csv_ending_at_zero_without_a_duration_refuses(self):
        for c in CONNECTIONS:
            self._check(self._ending_at_zero, deadline_in=None, lookups=20_000, c=c)

    def test_a_ramp_to_a_tiny_rate_without_a_duration_refuses(self):
        sim, _ = run_sim(
            lambda: RateLimiter(100.0, end_rate=1e-12, ramp_duration=0.2),
            1,
            0,
            use_deadline=False,
        )
        # the ramp's first 0.2 s carries about 10 requests, then nothing is due
        self.assertLessEqual(len(sim.stamps), 12)

    def test_the_deadline_stops_the_search_in_a_long_zero_tail(self):
        # 8 h in 50 ms steps would be 576 000 lookups.
        self._check(
            lambda: self._ending_at_zero(duration=8 * 3600), deadline_in=60.0, lookups=2_000
        )

    def test_a_tiny_rate_is_not_walked_step_by_step(self):
        # Never quite 0, so nothing is skipped: 288 000 lookups in 50 ms steps.
        profile = parse_traffic_profile("step:levels=100,0.00001")
        limiter = RateLimiter(100.0, traffic_profile=profile, duration=8 * 3600)
        limiter._start_time = 100.0
        guard(limiter, 1_000)
        self.assertIsNone(limiter._advance_one_slot(100.0 + 4 * 3600, None))

    def test_the_search_stops_at_the_deadline_on_a_curve(self):
        # No slot is due before the deadline, so the search may not look past it.
        profile = parse_traffic_profile("sine:cycles=1,min=0.5")
        limiter = RateLimiter(0.00001, traffic_profile=profile, duration=8 * 3600)
        limiter._start_time = 100.0
        guard(limiter, 1_000)
        self.assertIsNone(limiter._advance_one_slot(100.0, 101.0))

    def test_the_end_of_the_run_stops_the_search_without_a_deadline(self):
        self._check(
            lambda: self._ending_at_zero(duration=8 * 3600), deadline_in=None, lookups=2_000
        )

    def test_no_slot_is_booked_past_the_end_of_the_run(self):
        for spec in ("step:levels=100,100", "sine:cycles=1,min=0.5"):
            limiter = RateLimiter(100.0, traffic_profile=parse_traffic_profile(spec), duration=2.0)
            limiter._start_time = 100.0
            with self.subTest(spec=spec):
                self.assertIsNotNone(limiter._advance_one_slot(101.9, None))
                self.assertIsNone(limiter._advance_one_slot(101.999, None))

    def test_a_refused_acquire_reserves_nothing(self):
        sim, limiter = run_sim(lambda: self._ending_at_zero(duration=5), 1, 5)
        last = limiter._last_time
        with patch.object(traffic_profiles, "time", sim.module()):
            self.assertFalse(asyncio.run(limiter.acquire(sim.now + 5)))
        self.assertEqual(limiter._last_time, last)

    def test_a_run_ending_in_a_zero_tail_stops_sending_at_the_tail(self):
        profile = parse_traffic_profile("step:levels=100,0")
        for c in CONNECTIONS:
            sim, _ = run_sim(
                lambda: RateLimiter(rate=100.0, traffic_profile=profile, duration=4.0), c, 4.0
            )
            t = sim.elapsed()
            with self.subTest(connections=c):
                self.assertLess(max(t), 2.0 + 1e-6)
                self.assertAlmostEqual(len(t), 200, delta=3)


class TestDeadline(unittest.TestCase):
    def test_no_slot_is_issued_past_the_deadline(self):
        duration = 2.0
        for c in CONNECTIONS:
            sim, _ = run_sim(lambda: RateLimiter(rate=50.0, duration=duration), c, duration)
            with self.subTest(connections=c):
                self.assertLess(max(sim.elapsed()), duration + 1e-9)
                self.assertAlmostEqual(len(sim.stamps), 100, delta=3)


class TestBreakpoints(unittest.TestCase):
    def test_a_breakpoint_is_always_ahead_of_the_time_asked(self):
        specs = [
            "step:levels=10,0,20",
            "sawtooth:cycles=3",
            "square:cycles=13",
            "spike:interval=1,spike_dur=0.03",
            "business-hours",
        ]
        for spec in specs:
            profile = parse_traffic_profile(spec)
            t, seen = 0.0, 0
            while seen < 100:
                nxt = profile.next_breakpoint(t, 4.0)
                if nxt is None:
                    break
                self.assertGreater(nxt, t, (spec, t))
                t = nxt
                seen += 1
            self.assertTrue(math.isfinite(t))
