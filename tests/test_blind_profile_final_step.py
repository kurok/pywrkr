"""A profile that names no breakpoints is followed up to the end of the run (#988)."""

from __future__ import annotations

import asyncio
import heapq
import types
from unittest.mock import patch

import pytest

from pywrkr import traffic_profiles
from pywrkr.traffic_profiles import RateLimiter, TrafficProfile


class _SimClock:
    def __init__(self, start: float = 100.0) -> None:
        self.start = start
        self.now = start
        self.heap: list = []
        self.seq = 0
        self.stamps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def module(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(monotonic=self.monotonic)

    async def sleep(self, delay: float, stop_event=None) -> bool:
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self.heap, (self.now + max(delay, 0.0), self.seq, fut))
        self.seq += 1
        await fut
        return True

    async def run(self, task: asyncio.Task) -> None:
        while not task.done():
            for _ in range(4):
                await asyncio.sleep(0)
            if task.done():
                break
            when, _, fut = heapq.heappop(self.heap)
            self.now = max(self.now, when)
            fut.set_result(None)
        task.result()

    def elapsed(self) -> list[float]:
        return [t - self.start for t in self.stamps]


def _run_profile(profile: TrafficProfile, base_rate: float, duration: float) -> list[float]:
    sim = _SimClock()
    with patch.object(traffic_profiles, "time", sim.module()):

        async def _main() -> None:
            limiter = RateLimiter(rate=base_rate, traffic_profile=profile, duration=duration)
            limiter._sleep = sim.sleep  # type: ignore[method-assign]
            deadline = sim.now + duration

            async def _consumer() -> None:
                while await limiter.acquire(deadline):
                    sim.stamps.append(sim.now)

            await sim.run(asyncio.create_task(_consumer()))

        asyncio.run(_main())
    return sim.elapsed()


class _BlindLateRisingProfile(TrafficProfile):
    """Zero on [0, 13.805), full rate on [13.805, 15.0]; no next_breakpoint."""

    piecewise_linear = False

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        return 0.0 if elapsed < 13.805 else base_rate


class _KnownLateRisingProfile(_BlindLateRisingProfile):
    """Control: identical curve with next_breakpoint implemented."""

    def next_breakpoint(self, elapsed: float, duration: float) -> float | None:
        return 13.805 if elapsed < 13.805 else None


class _BlindClampedFallingProfile(TrafficProfile):
    """Active on [0, 0.207), zero on [0.207, 0.212]; no next_breakpoint."""

    piecewise_linear = False

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        return base_rate if elapsed < 0.207 else 0.0


class _KnownClampedFallingProfile(_BlindClampedFallingProfile):
    """Control: identical curve with next_breakpoint implemented."""

    def next_breakpoint(self, elapsed: float, duration: float) -> float | None:
        return 0.207 if elapsed < 0.207 else None


def test_blind_profile_rising_edge_in_clamped_final_step_is_not_dropped() -> None:
    stamps = _run_profile(_BlindLateRisingProfile(), base_rate=50.0, duration=15.0)
    assert len(stamps) >= 50, f"expected ~60 slots in [13.805, 15.0), got {len(stamps)}"
    assert all(t >= 13.805 - 1e-6 for t in stamps)


def test_blind_profile_falling_edge_in_clamped_final_step_emits_nothing_in_zero_tail() -> None:
    stamps = _run_profile(_BlindClampedFallingProfile(), base_rate=100.0, duration=0.212)
    late = [t for t in stamps if t >= 0.207 + 1e-3]
    assert late == [], f"scheduled {len(late)} slot(s) inside trailing zero-rate region: {late}"


def test_control_profiles_with_next_breakpoint_handle_both_edges() -> None:
    rising = _run_profile(_KnownLateRisingProfile(), base_rate=50.0, duration=15.0)
    assert 55 <= len(rising) <= 65
    assert all(t >= 13.805 - 1e-6 for t in rising)

    falling = _run_profile(_KnownClampedFallingProfile(), base_rate=100.0, duration=0.212)
    assert all(t < 0.207 + 1e-6 for t in falling)


class _OnlyDuringTheRunProfile(TrafficProfile):
    """Has no rate at the end of the run itself, as a table of rates per second has not."""

    piecewise_linear = False

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        return [base_rate, base_rate][int(elapsed)]


class _ZeroFromTheEndProfile(TrafficProfile):
    """Full rate up to the end of the run and zero from there."""

    piecewise_linear = False

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        return base_rate if elapsed < duration else 0.0


def test_a_profile_is_not_asked_for_the_end_of_the_run() -> None:
    assert 98 <= len(_run_profile(_OnlyDuringTheRunProfile(), base_rate=50.0, duration=2.0)) <= 101


def test_a_rate_that_ends_with_the_run_loses_no_slot() -> None:
    steady = _run_profile(_OnlyDuringTheRunProfile(), base_rate=50.0, duration=2.0)
    assert _run_profile(_ZeroFromTheEndProfile(), base_rate=50.0, duration=2.0) == steady


class _ShortGapProfile(TrafficProfile):
    """Full rate except in a gap that is shorter than a step of the search."""

    piecewise_linear = False

    def __init__(self, gap: tuple[float, float]) -> None:
        self.gap = gap

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        return 0.0 if self.gap[0] <= elapsed < self.gap[1] else base_rate


@pytest.mark.parametrize("gap", [(1.991, 1.9999), (1.989, 1.9945), (0.989, 0.9945)])
def test_the_load_before_a_short_gap_is_not_lost(gap: tuple[float, float]) -> None:
    stamps = _run_profile(_ShortGapProfile(gap), base_rate=2000.0, duration=2.0)
    assert abs(len(stamps) - 2000 * (2.0 - gap[1] + gap[0])) <= 3
