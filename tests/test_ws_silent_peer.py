"""Every message sent with --ws-expect-reply ends as one reply or one error."""

import asyncio
import contextlib
import time
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from pywrkr.config import BenchmarkConfig, WebSocketConfig, WorkerStats, WsStats
from pywrkr.reporting import parse_threshold
from pywrkr.websockets import _send_loop, run_websocket_benchmark


class TestSilentPeer(AioHTTPTestCase):
    async def get_application(self):
        self.received = []
        self.closed = asyncio.Event()
        self.stats = WorkerStats()
        self.ws_stats = WsStats()

        async def handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            count = 0
            with contextlib.suppress(ConnectionResetError):
                async for msg in ws:
                    count += 1
                    self.received.append(msg.data)
                    await self.answer(request.match_info["mode"], ws, count)
            self.closed.set()
            return ws

        app = web.Application()
        app.router.add_get("/{mode}", handler)
        return app

    async def answer(self, mode, ws, count):
        if mode == "silent" or (mode == "after5" and count > 5) or (mode == "skip5" and count == 5):
            return
        if mode == "close":
            await ws.close(code=1001)
            return
        if mode == "late" or (mode in ("late1", "drop") and count == 1):
            # Follow the client's own count, not the clock: the reply is late,
            # and always inside the extra wait.
            while self.ws_stats.reply_timeouts < count:
                await asyncio.sleep(0.002)
            if mode == "drop":
                await ws.close(code=1001)
                return
        elif mode == "late1":
            await asyncio.sleep(0.05)
        await ws.send_str("reply")

    def url(self, mode):
        return str(self.server.make_url(f"/{mode}").with_scheme("ws"))

    def options(self, timeout, interval=0.001):
        return WebSocketConfig(
            messages=["data"],
            expect_reply=True,
            reply_timeout=timeout,
            message_interval=interval,
        )

    async def benchmark(self, mode, duration, timeout):
        return await run_websocket_benchmark(
            BenchmarkConfig(
                url=self.url(mode),
                connections=1,
                duration=duration,
                _quiet=True,
                websocket=self.options(timeout, 0.01),
                thresholds=[parse_threshold("error_rate < 20%")],
            )
        )

    @contextlib.asynccontextmanager
    async def sending(self, mode, timeout, interval=0.001):
        """Run the send loop on one socket. Yields (task, stop, socket)."""
        stop = asyncio.Event()
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(self.url(mode)) as ws:
                loop = asyncio.create_task(
                    _send_loop(ws, self.options(timeout, interval), self.stats, self.ws_stats, stop)
                )
                try:
                    async with asyncio.timeout(20):
                        yield loop, stop, ws
                finally:
                    loop.cancel()

    async def until(self, condition):
        while not condition():
            await asyncio.sleep(0.002)

    def assert_every_message_resolved(self, stats, ws_stats):
        self.assertEqual(stats.total_requests, ws_stats.messages_sent)
        self.assertEqual(stats.total_requests, len(ws_stats.rtt_latencies) + stats.errors)

    async def test_silent_peer_fails_the_error_rate_gate(self):
        stats, code = await self.benchmark("silent", 0.5, 0.05)
        self.assertEqual(code, 2)
        self.assertGreater(stats.total_requests, 1)
        self.assertEqual(stats.errors, stats.total_requests)
        self.assertEqual(stats.error_types, {"ws_reply_timeout": stats.errors})
        self.assertEqual(stats.ws.messages_received, 0)
        self.assertEqual(stats.ws.connections_dropped, 0)
        self.assertEqual(stats.ws.close_frames_sent, 1)
        self.assertEqual(sum(stats.rps_per_second), stats.total_requests)
        await asyncio.wait_for(self.closed.wait(), timeout=1)

    async def test_peer_that_goes_silent_fails_the_error_rate_gate(self):
        stats, code = await self.benchmark("after5", 1.5, 0.1)
        self.assertEqual(code, 2)
        self.assertEqual(stats.ws.messages_received, 5)
        self.assertGreater(stats.errors, 1)
        self.assert_every_message_resolved(stats, stats.ws)

    async def test_one_skipped_reply_is_one_error_and_load_continues(self):
        async with self.sending("skip5", 0.3) as (loop, stop, _):
            await self.until(lambda: len(self.received) >= 30)
            stop.set()
            await loop
        self.assertEqual(self.stats.error_types, {"ws_reply_timeout": 1})
        self.assertEqual(self.ws_stats.unexpected_replies, 0)
        self.assert_every_message_resolved(self.stats, self.ws_stats)

    async def test_peer_that_is_always_late_gives_one_error_per_message(self):
        async with self.sending("late", 0.1) as (loop, stop, _):
            await self.until(lambda: self.ws_stats.unexpected_replies >= 5)
            stop.set()
            await loop
        self.assertEqual(self.stats.errors, self.stats.total_requests)
        self.assertEqual(self.stats.error_types, {"ws_reply_timeout": self.stats.errors})
        self.assertEqual(self.ws_stats.rtt_latencies, [])

    async def test_late_reply_is_not_timed_against_the_next_message(self):
        async with self.sending("late1", 0.5) as (loop, stop, _):
            await self.until(lambda: len(self.ws_stats.rtt_latencies) >= 5)
            stop.set()
            await loop
        self.assertEqual(self.stats.errors, 1)
        self.assertEqual(self.ws_stats.unexpected_replies, 1)
        # Every later reply takes 50ms on the server.
        self.assertGreater(min(self.ws_stats.rtt_latencies), 0.04)

    async def test_reply_after_both_waits_but_before_the_next_send_is_dropped(self):
        async with self.sending("silent", 0.02, interval=0.4) as (loop, stop, _):
            await self.until(lambda: self.ws_stats.reply_timeouts == 1)
            await asyncio.sleep(0.1)
            await self.reply_from_server()
            await self.until(lambda: len(self.received) == 2)
            stop.set()
            await loop
        self.assertEqual(self.ws_stats.unexpected_replies, 1)
        self.assertEqual(self.ws_stats.rtt_latencies, [])
        self.assertEqual(self.stats.errors, 2)

    async def reply_from_server(self):
        await self.sockets[0].send_str("overdue")

    async def asyncSetUp(self):
        self.sockets = []
        prepare = web.WebSocketResponse.prepare

        async def remember(ws, request):
            self.sockets.append(ws)
            return await prepare(ws, request)

        patch = mock.patch.object(web.WebSocketResponse, "prepare", remember)
        patch.start()
        self.addCleanup(patch.stop)
        await super().asyncSetUp()

    async def test_peer_close_during_the_extra_wait_is_one_drop_and_one_error(self):
        started = time.monotonic()
        async with self.sending("drop", 1.0) as (loop, _, _ws):
            self.assertIsNone(await loop)
        self.assertLess(time.monotonic() - started, 1.8)
        self.assertEqual(self.received, ["data"])
        self.assertEqual(self.stats.error_types, {"ws_reply_timeout": 1})
        self.assertEqual(self.stats.errors, 1)
        self.assertEqual(self.ws_stats.connections_dropped, 1)
        self.assertEqual(self.ws_stats.close_codes, {"1001": 1})
        self.assertEqual(self.ws_stats.unexpected_replies, 0)

    async def test_peer_close_during_the_first_wait_is_one_drop_and_one_error(self):
        async with self.sending("close", 10) as (loop, _, _ws):
            self.assertIsNone(await loop)
        self.assertEqual(self.stats.error_types, {"ws_closed_by_peer": 1})
        self.assertEqual(self.stats.errors, 1)
        self.assertEqual(self.ws_stats.connections_dropped, 1)

    async def test_peer_close_after_the_reply_was_given_up_is_one_drop(self):
        async with self.sending("silent", 0.02, interval=0.3) as (loop, _, _ws):
            await self.until(lambda: self.ws_stats.reply_timeouts == 1)
            await asyncio.sleep(0.1)
            await self.sockets[0].close(code=1001)
            self.assertIsNone(await loop)
        self.assertEqual(self.received, ["data"])
        self.assertEqual(self.stats.error_types, {"ws_reply_timeout": 1, "ws_closed_by_peer": 1})
        self.assertEqual(self.ws_stats.connections_dropped, 1)

    async def test_stop_during_the_extra_wait_ends_at_once(self):
        async with self.sending("silent", 1.0) as (loop, stop, _):
            await self.until(lambda: self.ws_stats.reply_timeouts == 1)
            started = time.monotonic()
            stop.set()
            await loop
            self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(self.stats.total_requests, 1)
        self.assertEqual(self.stats.errors, 1)

    async def test_run_shorter_than_the_reply_timeout_still_reports_the_silence(self):
        started = time.monotonic()
        stats, code = await self.benchmark("silent", 0.2, 30)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(code, 2)
        self.assertEqual(stats.total_requests, 1)
        self.assertEqual(stats.error_types, {"ws_reply_timeout": 1})

    async def test_cancel_while_waiting_releases_the_socket(self):
        async with self.sending("silent", 0.3) as (loop, _, _ws):
            await self.until(lambda: self.ws_stats.reply_timeouts == 1)
            loop.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await loop
        await asyncio.wait_for(self.closed.wait(), timeout=1)
        self.assertEqual(self.received, ["data"])
