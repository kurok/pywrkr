import asyncio

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import pywrkr
from pywrkr.config import Interrupt
from pywrkr.workers import run_benchmark


class TestTimedRateWindow(AioHTTPTestCase):
    async def get_application(self):
        self.received = asyncio.Event()

        async def fast(request):
            self.received.set()
            await asyncio.sleep(0.012)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", fast)
        return app

    async def test_throughput_threshold_includes_idle_tail(self):
        result = await pywrkr.arun(
            str(self.server.make_url("/")),
            connections=1,
            duration=1,
            rate=1,
            thresholds=["rps > 10"],
        )
        self.assertEqual(result.total_requests, 1)
        self.assertAlmostEqual(result.requests_per_sec, 1, delta=0.1)
        self.assertEqual(result.exit_code, 2)

    async def test_virtual_user_and_scenario_include_the_idle_tail(self):
        scenario = pywrkr.Scenario(steps=[pywrkr.ScenarioStep(path="/")])
        for extra in ({}, {"scenario": scenario}):
            with self.subTest(**extra):
                result = await pywrkr.arun(
                    str(self.server.make_url("/")),
                    users=1,
                    duration=1,
                    rate=1,
                    think_time=0,
                    **extra,
                )
                self.assertEqual(result.total_requests, 1)
                self.assertAlmostEqual(result.requests_per_sec, 1, delta=0.1)

    async def test_request_cap_ends_the_run_early(self):
        result = await asyncio.wait_for(
            pywrkr.arun(
                str(self.server.make_url("/")),
                connections=1,
                duration=5,
                rate=1,
                num_requests=1,
            ),
            timeout=2,
        )
        self.assertEqual(result.total_requests, 1)
        self.assertLess(result.duration, 2)

    async def test_interrupt_ends_idle_tail(self):
        interrupt = Interrupt()
        config = pywrkr.Config(
            url=str(self.server.make_url("/")), connections=1, duration=5, rate=0.1, _quiet=True
        )
        task = asyncio.create_task(
            run_benchmark(
                config,
                interrupt=interrupt,
                install_signal_handlers=False,
            )
        )
        await asyncio.wait_for(self.received.wait(), timeout=2)
        await asyncio.sleep(0.1)
        interrupt.handle_signal()
        stats, code = await asyncio.wait_for(task, timeout=2)
        self.assertEqual(stats.total_requests, 1)
        self.assertEqual(code, 130)
