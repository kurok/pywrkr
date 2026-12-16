"""--duration is a hard budget in rate and traffic-profile mode (#356).

Workers used to check the deadline only before ``RateLimiter.acquire()``, and
``acquire()`` slept with no deadline, so a run overshot the budget by up to a
full rate interval (or the whole profile cycle) and sent extra requests.

Timing assertions are on total elapsed time with CI-friendly margins.
"""

from __future__ import annotations

import asyncio
import time
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep
from pywrkr.traffic_profiles import RateLimiter, StepProfile, parse_traffic_profile
from pywrkr.workers import _calc_effective_timeout, run_benchmark, run_user_simulation
from tests.test_rate_curve import guard


class TestAcquireDeadline(unittest.IsolatedAsyncioTestCase):
    async def test_returns_true_when_slot_is_inside_deadline(self):
        rl = RateLimiter(rate=100)
        self.assertIs(await rl.acquire(time.monotonic() + 5), True)
        self.assertIs(await rl.acquire(time.monotonic() + 5), True)

    async def test_refuses_without_reserving_when_slot_is_past_deadline(self):
        rl = RateLimiter(rate=1)  # one request per second
        self.assertIs(await rl.acquire(), True)  # seeds the clock
        last = rl._last_time
        # The next slot is ~1s out; the deadline is 0.3s out.
        self.assertIs(await rl.acquire(time.monotonic() + 0.3), False)
        self.assertEqual(rl._last_time, last)

    async def test_refuses_when_deadline_already_passed(self):
        rl = RateLimiter(rate=100)
        self.assertIs(await rl.acquire(time.monotonic() - 1), False)

    async def test_stop_event_ends_the_wait_early(self):
        rl = RateLimiter(rate=0.1)  # 10s interval
        self.assertIs(await rl.acquire(), True)
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.1, stop.set)
        t0 = time.monotonic()
        self.assertIs(await rl.acquire(stop_event=stop), False)
        self.assertLess(time.monotonic() - t0, 1.0)

    async def test_zero_rate_phase_returns_false_after_deadline(self):
        profile = StepProfile(levels=[0.0, 0.0])
        rl = RateLimiter(rate=10, traffic_profile=profile, duration=60)
        guard(rl, 1_000)  # a runaway search raises: nothing can interrupt it
        # Not even the first request goes out while the curve is at 0 (#475).
        t0 = time.monotonic()
        self.assertIs(await rl.acquire(time.monotonic() + 0.05), False)
        self.assertIs(await rl.acquire(time.monotonic() + 0.05), False)
        self.assertLess(time.monotonic() - t0, 1.0)

    async def test_callers_ignoring_the_result_still_work(self):
        rl = RateLimiter(rate=1000)
        await rl.acquire()
        await rl.acquire()


class TestEffectiveTimeoutUsesSharedDeadline(unittest.TestCase):
    def test_deadline_overrides_config_duration(self):
        config = BenchmarkConfig(url="http://x/", duration=100, timeout_sec=30)
        now = time.monotonic()
        # Own start_time says 100s remain, the shared deadline caps it near 2s.
        self.assertLess(_calc_effective_timeout(config, now, now + 1.0), 2.5)

    def test_no_deadline_no_duration_is_plain_timeout(self):
        config = BenchmarkConfig(url="http://x/", timeout_sec=7)
        self.assertEqual(_calc_effective_timeout(config, time.monotonic()), 7)


class TestDurationEnforced(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hits = 0

        async def ok(request):
            self.hits += 1
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", ok)
        self.server = TestServer(app)
        await self.server.start_server()
        self.base = f"http://127.0.0.1:{self.server.port}"

    async def asyncTearDown(self):
        await self.server.close()

    async def test_rate_mode_stops_at_the_deadline(self):
        config = BenchmarkConfig(
            url=self.base + "/", rate=20, duration=1, connections=10, _quiet=True
        )
        t0 = time.monotonic()
        stats, code = await run_benchmark(config, install_signal_handlers=False)
        elapsed = time.monotonic() - t0
        self.assertEqual(code, 0)
        self.assertGreaterEqual(stats.total_requests, 18)
        self.assertLessEqual(stats.total_requests, 21)
        self.assertLess(elapsed, 1.5)

    async def test_user_mode_stops_at_the_deadline(self):
        config = BenchmarkConfig(
            url=self.base + "/",
            rate=20,
            duration=1,
            users=5,
            connections=5,
            think_time=0,
            _quiet=True,
        )
        t0 = time.monotonic()
        stats, _ = await run_user_simulation(config, install_signal_handlers=False)
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(stats.total_requests, 18)
        self.assertLessEqual(stats.total_requests, 21)
        self.assertLess(elapsed, 1.5)

    async def test_scenario_mode_stops_at_the_deadline(self):
        config = BenchmarkConfig(
            url=self.base + "/",
            rate=20,
            duration=1,
            connections=3,
            _quiet=True,
            scenario=Scenario(base_url=self.base, steps=[ScenarioStep(path="/")]),
        )
        t0 = time.monotonic()
        stats, _ = await run_benchmark(config, install_signal_handlers=False)
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(stats.total_requests, 18)
        self.assertLessEqual(stats.total_requests, 21)
        self.assertLess(elapsed, 1.5)

    async def test_business_hours_profile_stops_at_the_deadline(self):
        config = BenchmarkConfig(
            url=self.base + "/",
            rate=2,
            duration=1,
            connections=4,
            traffic_profile=parse_traffic_profile("business-hours"),
            _quiet=True,
        )
        t0 = time.monotonic()
        await run_benchmark(config, install_signal_handlers=False)
        self.assertLess(time.monotonic() - t0, 1.5)


def _hung_app():
    async def hang(request):
        await asyncio.sleep(10)
        return web.Response(text="late")

    app = web.Application()
    app.router.add_get("/", hang)
    return app


class TestDurationWithHungServer(unittest.IsolatedAsyncioTestCase):
    """A hung target must still read as all-failed (#357), not as an empty pass."""

    async def test_rate_mode_counts_timeouts_and_exits_1(self):
        async with TestServer(_hung_app()) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                rate=20,
                duration=1,
                connections=5,
                timeout_sec=30,
                _quiet=True,
            )
            t0 = time.monotonic()
            stats, code = await run_benchmark(config, install_signal_handlers=False)
            elapsed = time.monotonic() - t0
        # deadline (1s) + client timeout past the deadline (1s) + slack for CI jitter
        self.assertLess(elapsed, 3.2)
        self.assertGreater(stats.errors, 0)
        self.assertEqual(stats.errors, stats.total_requests)
        self.assertEqual(code, 1)

    async def test_plain_mode_counts_timeouts_and_exits_1(self):
        async with TestServer(_hung_app()) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                duration=1,
                connections=3,
                timeout_sec=30,
                _quiet=True,
            )
            stats, code = await run_benchmark(config, install_signal_handlers=False)
        self.assertEqual(stats.total_requests, 3)
        self.assertEqual(stats.errors, 3)
        self.assertEqual(code, 1)

    async def test_run_api_reports_all_failed(self):
        import pywrkr

        async with TestServer(_hung_app()) as server:
            url = f"http://127.0.0.1:{server.port}/"
            result = await asyncio.to_thread(
                pywrkr.run, url, connections=3, duration=1, timeout_sec=30
            )
        self.assertTrue(result.all_failed)
        self.assertEqual(result.exit_code, 1)

    async def test_cli_exits_1_against_hung_target(self):
        import sys

        async with TestServer(_hung_app()) as server:
            url = f"http://127.0.0.1:{server.port}/"
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "pywrkr",
                "-c",
                "3",
                "-d",
                "1",
                "--rate",
                "20",
                url,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                code = await asyncio.wait_for(proc.wait(), timeout=20)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
