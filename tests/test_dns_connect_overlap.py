"""DNS time is not counted again as connect time (#663)."""

import asyncio
import socket
import unittest
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.backends import finalize_breakdown
from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.workers import run_benchmark


# Connection creation runs from 1 to 5. The lookup is inside it, starts before it,
# or belongs to another hop of a redirect.
@pytest.mark.parametrize("start,end,connect", [(2, 4, 2), (0, 2, 3), (5, 7, 4)])
def test_only_overlapping_dns_time_is_removed(start, end, connect):
    stats = WorkerStats()
    ctx = dict(
        request_start=0, conn_start=1, conn_end=5, dns_start=start, dns_end=end, headers_end=8
    )
    finalize_breakdown(stats, ctx, read_body=False)
    assert stats.breakdowns[0].dns == 2
    assert stats.breakdowns[0].connect == connect


class TestDnsBreakdown(unittest.IsolatedAsyncioTestCase):
    async def test_new_connection_cache_hit_and_reuse(self):
        async def resolve(resolver, host, port, family):
            await asyncio.sleep(0.08)
            return [
                dict(
                    hostname=host,
                    host="127.0.0.1",
                    port=port,
                    family=socket.AF_INET,
                    proto=socket.IPPROTO_TCP,
                    flags=socket.AI_NUMERICHOST,
                )
            ]

        requests = 0

        async def reply(request):
            nonlocal requests
            requests += 1
            response = web.Response(text="ok")
            if requests == 1:
                response.force_close()
            return response

        app = web.Application()
        app.router.add_get("/", reply)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://localhost:{server.port}/",
                connections=1,
                num_requests=3,
                duration=None,
                latency_breakdown=True,
                _quiet=True,
            )
            with patch("aiohttp.connector.DefaultResolver.resolve", resolve):
                stats, code = await run_benchmark(config, install_signal_handlers=False)
        self.assertEqual(code, 0)
        first, cached, reused = stats.breakdowns
        self.assertGreater(first.dns, 0.06)
        self.assertLessEqual(
            first.dns + first.connect + first.ttfb + first.transfer, stats.latencies[0]
        )
        self.assertFalse(cached.is_reused)
        self.assertEqual(cached.dns, 0)
        self.assertGreater(cached.connect, 0)
        self.assertTrue(reused.is_reused)
        self.assertEqual(reused.dns, 0)
        self.assertEqual(reused.connect, 0)
