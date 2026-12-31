"""A frame that arrived before a message was sent cannot be the reply to it."""

import asyncio
import json
import sys
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import WSMsgType, web

from pywrkr.config import BenchmarkConfig, WebSocketConfig, WorkerStats, WsStats
from pywrkr.websockets import _send_loop, run_websocket_benchmark

SERVICE_TIME = 0.1


async def _run(tmp_path, greeting):
    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        if greeting:
            await ws.send_str("welcome")
        async for message in ws:
            if message.type == WSMsgType.TEXT:
                await asyncio.sleep(SERVICE_TIME)
                await ws.send_str(message.data)
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    result = tmp_path / "result.json"
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pywrkr",
            f"ws://127.0.0.1:{port}/",
            "-c",
            "1",
            "-d",
            "2",
            "--ws-message",
            "ping",
            "--ws-expect-reply",
            "--ws-message-interval",
            "0.3",
            "--threshold",
            "p95 < 50ms",
            "--json",
            str(result),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(process.communicate(), 30)
    finally:
        await runner.cleanup()
    return process.returncode, json.loads(result.read_text())["websocket"]


@pytest.mark.parametrize("greeting", [False, True], ids=["control", "greeting"])
def test_round_trip_time_is_the_service_time(tmp_path, greeting):
    code, ws = asyncio.run(_run(tmp_path, greeting))
    # The first reply may be the greeting itself: it can arrive after the first send.
    assert ws["rtt"]["percentiles"]["p50"] >= 0.9 * SERVICE_TIME, ws["rtt"]
    assert code == 2, "the server needs 100 ms, so p95 < 50ms must fail"


async def _send_loop_against(handler, until, interval=0.01):
    """Run the send loop on one socket until *until(ws_stats)*, then stop it."""
    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    stats, ws_stats, stop = WorkerStats(), WsStats(), asyncio.Event()
    options = WebSocketConfig(
        messages=["ping"], expect_reply=True, reply_timeout=5.0, message_interval=interval
    )
    try:
        async with asyncio.timeout(20), aiohttp.ClientSession() as session:
            async with session.ws_connect(f"http://127.0.0.1:{runner.addresses[0][1]}/") as ws:
                loop = asyncio.create_task(_send_loop(ws, options, stats, ws_stats, stop))
                while not until(ws_stats) and not loop.done():
                    await asyncio.sleep(0.002)
                stop.set()
                await loop
    finally:
        await runner.cleanup()
    return stats, ws_stats


def test_push_between_messages_is_counted_and_not_timed():
    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            await asyncio.sleep(0.05)
            await ws.send_str(message.data)
            await ws.send_str("push")
        return ws

    stats, ws_stats = asyncio.run(
        _send_loop_against(handler, lambda s: len(s.rtt_latencies) >= 5, interval=0.05)
    )
    assert min(ws_stats.rtt_latencies) >= 0.045, ws_stats.rtt_latencies
    assert ws_stats.unexpected_replies >= 4
    assert stats.errors == 0
    assert stats.total_requests == ws_stats.messages_sent == len(ws_stats.rtt_latencies)


def test_close_seen_before_a_send_ends_the_socket_without_a_failed_message():
    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.receive()
        await ws.send_str("reply")
        await ws.close()
        return ws

    stats, ws_stats = asyncio.run(_send_loop_against(handler, lambda s: False, interval=0.1))
    assert ws_stats.messages_sent == stats.total_requests == 1
    assert len(ws_stats.rtt_latencies) == 1


def test_stop_ends_the_loop_while_frames_keep_coming():
    """A peer that never pauses must not keep the loop from ending."""

    async def run():
        stats, ws_stats, stop = WorkerStats(), WsStats(), asyncio.Event()

        class Flood:
            closed = False
            reads = 0

            async def receive(self):
                self.reads += 1
                if self.reads == 50:
                    stop.set()
                assert self.reads < 1000, "the loop did not see the stop"
                return aiohttp.WSMessage(WSMsgType.TEXT, "push", None)

            async def send_str(self, payload):
                raise AssertionError("a message was sent after the stop")

        flood = Flood()
        push = aiohttp.WSMessage(WSMsgType.TEXT, "push", None)
        flood._reader = SimpleNamespace(_buffer=[(push, 4)])
        options = WebSocketConfig(messages=["ping"], expect_reply=True)
        assert await _send_loop(flood, options, stats, ws_stats, stop) is None
        return stats, ws_stats

    stats, ws_stats = asyncio.run(asyncio.wait_for(run(), 10))
    assert ws_stats.unexpected_replies == 50
    assert stats.total_requests == 0


@pytest.mark.parametrize("pings", ["client", "server", None])
def test_pings_between_messages_do_not_spoil_the_close(tmp_path, pings):
    """A read that finds only a ping or pong makes aiohttp skip the close handshake."""

    async def handler(request):
        # Not heartbeat=: that drops a client that does not answer within half of it,
        # and pywrkr reads nothing between two messages.
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            await ws.send_str(message.data)
            if pings == "server":
                await asyncio.sleep(0.05)
                await ws.ping()
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        config = BenchmarkConfig(
            url=f"ws://127.0.0.1:{runner.addresses[0][1]}/",
            connections=5,
            duration=1.5,
            _quiet=True,
            websocket=WebSocketConfig(
                messages=["ping"],
                expect_reply=True,
                message_interval=0.4,
                ping_interval=0.1 if pings == "client" else None,
            ),
        )
        try:
            return await run_websocket_benchmark(config, install_signal_handlers=False)
        finally:
            await runner.cleanup()

    stats, code = asyncio.run(asyncio.wait_for(run(), 20))
    assert code == 0
    assert stats.ws.close_unacked == 0
    assert stats.ws.unexpected_replies == 0
