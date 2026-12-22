"""An unanswered send must not be followed by unmeasured sends."""

import asyncio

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
        self.drop = asyncio.Event()

        async def silent(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                self.received.append(msg.data)
            self.closed.set()
            return ws

        async def drop_after_timeout(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            self.received.append(await ws.receive_str())
            await self.drop.wait()
            await ws.close(code=1001)
            return ws

        app = web.Application()
        app.router.add_get("/drop", drop_after_timeout)
        app.router.add_get("/silent", silent)
        return app

    def config(self):
        return BenchmarkConfig(
            url=str(self.server.make_url("/silent").with_scheme("ws")),
            connections=1,
            duration=0.3,
            _quiet=True,
            websocket=WebSocketConfig(
                messages=["data"], expect_reply=True, reply_timeout=0.05, message_interval=0.01
            ),
            thresholds=[parse_threshold("error_rate < 20%")],
        )

    async def test_silent_peer_fails_the_error_rate_gate(self):
        stats, code = await run_websocket_benchmark(self.config())
        self.assertEqual(code, 2)
        self.assertEqual(self.received, ["data"])
        self.assertEqual(stats.total_requests, 1)
        self.assertEqual(stats.errors, 1)
        self.assertEqual(stats.ws.reply_timeouts, 1)
        self.assertEqual(stats.ws.messages_received, 0)
        self.assertFalse(stats.ws.rtt_latencies)
        self.assertEqual(stats.ws.close_unacked, 0)
        await asyncio.wait_for(self.closed.wait(), timeout=1)

    async def test_peer_close_after_timeout_is_one_failed_send(self):
        stats = WorkerStats()
        ws_stats = WsStats()
        url = self.server.make_url("/drop").with_scheme("ws")
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(url) as ws:
                sender = asyncio.create_task(
                    _send_loop(ws, self.config().websocket, stats, ws_stats, asyncio.Event())
                )
                async with asyncio.timeout(2):
                    while not ws_stats.reply_timeouts:
                        await asyncio.sleep(0.005)
                    self.drop.set()
                    await sender
        self.assertEqual(self.received, ["data"])
        self.assertEqual(stats.total_requests, 1)
        self.assertEqual(stats.errors, 1)
        self.assertEqual(stats.error_types, {"ws_reply_timeout": 1})
        self.assertEqual(ws_stats.connections_dropped, 1)
        self.assertEqual(ws_stats.close_codes, {"1001": 1})
        self.assertEqual(ws_stats.unexpected_replies, 0)

    async def test_cancel_while_waiting_for_late_reply_releases_socket(self):
        config = self.config()
        ws_stats = WsStats()
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(config.url) as ws:
                sender = asyncio.create_task(
                    _send_loop(ws, config.websocket, WorkerStats(), ws_stats, asyncio.Event())
                )
                async with asyncio.timeout(2):
                    while not ws_stats.reply_timeouts:
                        await asyncio.sleep(0.005)
                sender.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await sender
        await asyncio.wait_for(self.closed.wait(), timeout=1)
        self.assertEqual(self.received, ["data"])
