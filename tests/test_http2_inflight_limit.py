import asyncio
import unittest

import pywrkr
from pywrkr.backends import create_backend
from tests.test_backends import _H2Server, requires_http2


class CountingServer(_H2Server):
    def __init__(self):
        super().__init__()
        self.active = self.peak = 0
        self.started = asyncio.Event()

    async def _app(self, scope, receive, send):
        if scope["type"] != "http":
            return
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.started.set()
        try:
            await asyncio.sleep(0.075)
            await super()._app(scope, receive, send)
        finally:
            self.active -= 1


@requires_http2
class TestHttp2InflightLimit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = CountingServer()
        await self.server.start()
        self.addAsyncCleanup(self.server.stop)

    async def test_users_share_the_limit_across_streams(self):
        for limit in (1, 2):
            with self.subTest(limit=limit):
                self.server.peak = 0
                config = pywrkr.BenchmarkConfig(
                    url=self.server.url,
                    http2=True,
                    connections=limit,
                    users=4,
                    duration=0.6,
                    think_time=2,
                    think_time_jitter=0,
                    _quiet=True,
                )
                stats, code = await pywrkr.run_user_simulation(
                    config, install_signal_handlers=False
                )
                self.assertEqual(code, 0)
                self.assertEqual(stats.total_requests, 4)
                self.assertEqual(self.server.peak, limit)

    async def test_queue_timeout_does_not_send_and_cancelled_holder_releases_slot(self):
        config = pywrkr.BenchmarkConfig(url=self.server.url, http2=True, connections=1)
        backend = create_backend(config, 1)
        self.addAsyncCleanup(backend.aclose)
        async with backend.create_session(pywrkr.WorkerStats()) as session:
            holder = asyncio.create_task(session.send("GET", self.server.hang_url, {}, None, 5))
            try:
                await asyncio.wait_for(self.server.started.wait(), timeout=2)
                with self.assertRaises(TimeoutError):
                    await session.send("GET", self.server.url, {}, None, 0.03)
                self.assertEqual(self.server.peak, 1)
            finally:
                holder.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await holder
            response = await session.send("GET", self.server.url, {}, None, 1)
            self.assertEqual(response.status, 200)
