import asyncio
import time
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep
from pywrkr.workers import _calc_effective_timeout, run_benchmark, run_user_simulation


def test_timed_request_never_exceeds_short_configured_timeout():
    config = BenchmarkConfig(url="http://localhost/", timeout_sec=0.01, duration=10)
    now = time.monotonic()
    assert _calc_effective_timeout(config, now) == 0.01
    assert _calc_effective_timeout(config, now, deadline=now - 2) == 0.01


class TestShortRequestTimeout(unittest.IsolatedAsyncioTestCase):
    async def test_slow_response_times_out_in_all_timed_modes(self):
        async def slow(request):
            await asyncio.sleep(0.06)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", slow)
        async with TestServer(app) as server:
            url = str(server.make_url("/"))
            for mode in ("fixed", "users", "scenario"):
                with self.subTest(mode=mode):
                    config = BenchmarkConfig(
                        url=url, connections=1, timeout_sec=0.01, duration=0.2, rate=2, _quiet=True
                    )
                    run = run_benchmark
                    if mode == "users":
                        config.users = 1
                        run = run_user_simulation
                    elif mode == "scenario":
                        config.scenario = Scenario(steps=[ScenarioStep(path="/")])
                    stats, code = await run(config, install_signal_handlers=False)
                    self.assertEqual(code, 1)
                    self.assertEqual(stats.error_types["TimeoutError"], 1)
