"""A failed request keeps its latency in the interval snapshots (#664)."""

import asyncio
import statistics
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig
from pywrkr.workers import run_benchmark


class TestTimeoutSamples(unittest.IsolatedAsyncioTestCase):
    async def test_closing_window_matches_lifetime_with_timeouts(self):
        for count in (1, 2):
            with self.subTest(requests=count):
                calls = 0

                async def reply(request):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        await asyncio.sleep(0.15)
                    return web.Response(text="ok")

                app = web.Application()
                app.router.add_get("/", reply)
                snapshots = []
                async with TestServer(app) as server:
                    config = BenchmarkConfig(
                        url=str(server.make_url("/")),
                        connections=1,
                        duration=None,
                        num_requests=count,
                        timeout_sec=0.05,
                        export_interval=2,
                        _quiet=True,
                    )
                    stats, _ = await run_benchmark(
                        config, on_snapshot=snapshots.append, install_signal_handlers=False
                    )
                final = snapshots[-1]
                self.assertTrue(final.final)
                self.assertEqual(final.window_requests, count)
                self.assertEqual(final.window_errors, 1)
                self.assertEqual(stats.error_types["TimeoutError"], 1)
                self.assertEqual(len(stats.latencies), count)
                self.assertCountEqual(final.window_samples, stats.latencies)
                self.assertEqual(final.window_latency["mean"], statistics.mean(stats.latencies))
                self.assertEqual(final.window_percentiles["p95"], max(stats.latencies))
