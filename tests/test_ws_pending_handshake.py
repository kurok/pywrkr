"""A WebSocket handshake that is pending when the run ends is abandoned (#667)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer as Server

from pywrkr.config import BenchmarkConfig, Interrupt, WebSocketConfig, WorkerStats, WsStats
from pywrkr.exit_codes import EXIT_FAILED, EXIT_INTERRUPTED
from pywrkr.websockets import (
    _connect_until_stopped,
    _Fleet,
    _run_one_connection,
    run_websocket_benchmark,
)

SLOW = 3.0  # the server's delay: far longer than any run here may take
PROMPT = 1.5


class _Socket:
    def __init__(self):
        self.closes = 0

    async def close(self):
        self.closes += 1


async def _connect(ws, started, on_cancel):
    started.set()
    if on_cancel:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass  # the handshake succeeded just as it was abandoned
    return ws


@pytest.mark.parametrize("on_cancel", [False, True], ids=["completed", "returns-on-cancel"])
def test_connect_until_stopped_closes_socket_completed_during_cancel(on_cancel):
    async def go():
        ws, stop = _Socket(), asyncio.Event()
        connect = _connect(ws, stop, on_cancel)
        assert await _connect_until_stopped(connect, timeout=5, stop=stop) is None
        assert ws.closes == 1

    asyncio.run(go())


@pytest.mark.parametrize("on_cancel", [False, True], ids=["completed", "returns-on-cancel"])
def test_connect_until_stopped_closes_socket_on_external_cancellation(on_cancel):
    async def go():
        ws, started = _Socket(), asyncio.Event()
        connect = _connect(ws, started, on_cancel)
        worker = asyncio.create_task(_connect_until_stopped(connect, 5, asyncio.Event()))
        await started.wait()
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert ws.closes == 1

    asyncio.run(go())


def test_abandoned_socket_has_one_close_deadline_even_if_data_keeps_arriving():
    class StreamingPeer(_Socket):
        async def close(self):
            await super().close()
            while True:
                # aiohttp starts a fresh timeout for each non-CLOSE frame.
                async with asyncio.timeout(0.05):
                    await asyncio.sleep(0.005)

    async def go():
        ws, stop = StreamingPeer(), asyncio.Event()

        class Session:
            async def ws_connect(self, url, **kwargs):
                stop.set()
                return ws

        config = BenchmarkConfig(url="ws://localhost/")
        options = WebSocketConfig(close_timeout=0.05)
        stats = WsStats()
        async with asyncio.timeout(PROMPT):
            opened = await _run_one_connection(
                Session(), config.url, config, options, WorkerStats(), stats, _Fleet(), stop, None
            )
        assert not opened
        assert (stats.connections_unfinished, stats.connections_failed) == (1, 0)
        assert ws.closes == 1

    asyncio.run(go())


def test_connect_until_stopped_propagates_a_rejection_that_coincides_with_stop():
    async def go():
        stop = asyncio.Event()
        rejection = OSError("upgrade refused")

        async def connect():
            stop.set()
            raise rejection

        with pytest.raises(OSError) as caught:
            await _connect_until_stopped(connect(), timeout=5, stop=stop)
        assert caught.value is rejection

    asyncio.run(go())


def test_connect_until_stopped_does_not_wait_for_a_close_reply_on_forced_shutdown():
    class SilentPeer(_Socket):
        async def close(self):
            await super().close()
            await asyncio.Event().wait()

    async def go():
        ws, started = SilentPeer(), asyncio.Event()
        connect = _connect(ws, started, on_cancel=True)
        worker = asyncio.create_task(_connect_until_stopped(connect, 5, asyncio.Event()))
        await started.wait()
        worker.cancel()
        done, _ = await asyncio.wait({worker}, timeout=PROMPT)
        assert worker in done and worker.cancelled()
        assert ws.closes == 1

    asyncio.run(go())


def test_connect_until_stopped_closes_socket_if_cancelled_while_draining():
    async def go():
        ws, stop = _Socket(), asyncio.Event()

        async def connect():
            stop.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                worker.cancel()  # a second interrupt arrives during shutdown
            return ws

        worker = asyncio.create_task(_connect_until_stopped(connect(), 5, stop))
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert ws.closes == 1

    asyncio.run(go())


def test_connect_until_stopped_preserves_cancellation_during_stop_waiter_cleanup():
    async def go():
        ws = _Socket()

        class Stop(asyncio.Event):
            async def wait(self):
                try:
                    return await super().wait()
                finally:
                    worker.cancel()

        async def connect():
            return ws

        worker = asyncio.create_task(_connect_until_stopped(connect(), 5, Stop()))
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert ws.closes == 1

    asyncio.run(go())


def test_connect_until_stopped_closes_socket_completed_during_timeout():
    async def go():
        ws = _Socket()

        async def connect():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
            return ws

        with pytest.raises(TimeoutError):
            await _connect_until_stopped(connect(), timeout=0.01, stop=asyncio.Event())
        assert ws.closes == 1

    asyncio.run(go())


def test_connect_until_stopped_hands_off_the_open_socket():
    async def go():
        ws = _Socket()

        async def connect():
            return ws

        assert await _connect_until_stopped(connect(), 5, asyncio.Event()) is ws
        assert ws.closes == 0

    asyncio.run(go())


def _run(*, slow_after=0, silent_close=False, signals=(), ws=None, **options):
    """Run against a server that answers the first *slow_after* upgrades at once.

    *signals* are the times of the signals. Returns stats, exit code and seconds.
    """

    async def go():
        upgrades = 0
        ended = asyncio.Event()

        async def handle(request):
            nonlocal upgrades
            upgrades += 1
            if upgrades > slow_after:
                await _wait(ended, SLOW)
            socket = web.WebSocketResponse(autoclose=not silent_close)
            await socket.prepare(request)
            if silent_close:
                await _wait(ended, SLOW)  # reads nothing, so it never answers a close
                return socket
            async for message in socket:
                if message.type is WSMsgType.TEXT:
                    await socket.send_str(message.data)
            return socket

        app = web.Application()
        app.router.add_get("/", handle)
        async with Server(app) as server:
            config = BenchmarkConfig(
                url=str(server.make_url("/")).replace("http", "ws", 1),
                websocket=WebSocketConfig(**(ws or {})),
                timeout_sec=10,
                _quiet=True,
                **{"connections": 1, "duration": 0.2, **options},
            )
            interrupt = Interrupt()
            loop = asyncio.get_running_loop()
            for delay in signals:
                loop.call_later(delay, interrupt.handle_signal)
            started = time.monotonic()
            stats, code = await run_websocket_benchmark(config, interrupt=interrupt, quiet=False)
            elapsed = time.monotonic() - started
            ended.set()
            return stats, code, elapsed

    return asyncio.run(go())


async def _wait(event: asyncio.Event, timeout: float) -> None:
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except asyncio.TimeoutError:
        pass  # the server's delay is over


@pytest.mark.parametrize("messages", [["ping"], []], ids=["messages", "handshakes"])
def test_the_deadline_abandons_a_pending_handshake(tmp_path, messages, caplog, capsys):
    output = tmp_path / "result.json"
    stats, code, elapsed = _run(ws={"messages": messages}, json_output=str(output))
    assert elapsed < PROMPT
    assert (stats.ws.connections_opened, stats.ws.peak_concurrent) == (0, 0)
    assert (stats.ws.connections_unfinished, stats.ws.connections_failed) == (1, 0)
    assert (stats.total_requests, stats.errors, len(stats.latencies)) == (0, 0, 0)
    assert not stats.status_codes
    # Nothing was measured, so the run must not pass.
    assert code == EXIT_FAILED
    assert "No WebSocket opened: 1 handshake(s) had no answer" in caplog.text
    assert "Not Answered At End: 1" in capsys.readouterr().out
    connections = json.loads(output.read_text())["websocket"]["connections"]
    assert (connections["opened"], connections["unfinished"]) == (0, 1)


def test_sockets_that_opened_in_time_still_count():
    stats, code, elapsed = _run(slow_after=2, connections=5, ws={"messages": ["ping"]})
    assert elapsed < PROMPT
    assert (stats.ws.connections_opened, stats.ws.peak_concurrent) == (2, 2)
    assert stats.ws.connections_unfinished == 3
    assert stats.errors == 0
    assert code == 0


@pytest.mark.parametrize("signals", [(0.1,), (0.1, 0.1)], ids=["one", "two"])
def test_a_signal_abandons_a_pending_handshake(signals):
    stats, code, elapsed = _run(duration=60, signals=signals)
    assert elapsed < PROMPT
    assert (stats.ws.connections_opened, stats.ws.connections_unfinished) == (0, 1)
    assert code == EXIT_INTERRUPTED


@pytest.mark.parametrize("ws", [{"messages": ["ping"]}, {}], ids=["messages", "handshakes"])
def test_a_second_signal_does_not_wait_for_the_close_frame(ws):
    options = {"slow_after": 1, "silent_close": True, "duration": 60}
    stats, code, elapsed = _run(ws={**ws, "close_timeout": 10.0}, signals=(0.2, 0.4), **options)
    assert elapsed < PROMPT
    assert (stats.ws.connections_opened, stats.ws.peak_concurrent) == (1, 1)
    assert (stats.ws.close_frames_sent, stats.ws.close_unacked) == (1, 1)
    assert stats.crashed_workers == 0
    assert code == EXIT_INTERRUPTED
