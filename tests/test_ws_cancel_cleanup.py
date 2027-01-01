"""A cancelled WebSocket run ends its tasks before it closes its sessions (#990)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import aiohttp
import aiohttp.web
import pytest

from pywrkr import websockets
from pywrkr.backends import CABundleError
from pywrkr.config import BenchmarkConfig, SSLConfig, WebSocketConfig


def _own(tasks: "set[asyncio.Task]") -> list[str]:
    """The names of pywrkr's tasks: the test server has tasks in the same loop."""
    source = str(Path(websockets.__file__).parent)
    coros = [task.get_coro() for task in tasks]
    return sorted(c.__qualname__ for c in coros if c.cr_code.co_filename.startswith(source))


async def _start_ws_server(connected: asyncio.Event):
    async def _handler(request: aiohttp.web.Request) -> aiohttp.web.WebSocketResponse:
        ws = aiohttp.web.WebSocketResponse()
        await ws.prepare(request)
        connected.set()
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                await ws.send_str(msg.data)
        return ws

    app = aiohttp.web.Application()
    app.router.add_get("/ws", _handler)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, f"ws://127.0.0.1:{port}/ws"


def test_websocket_benchmark_cancellation_reaps_tasks_before_closing_sessions() -> None:
    async def _run() -> tuple[list[list[str]], list[str]]:
        connected = asyncio.Event()
        runner, url = await _start_ws_server(connected)
        before = asyncio.all_tasks()
        pending_at_close: list[list[str]] = []
        orig_close = aiohttp.ClientSession.close

        async def _spy_close(self: aiohttp.ClientSession) -> None:
            pending = asyncio.all_tasks() - before - {asyncio.current_task()}
            pending_at_close.append(_own(pending))
            await orig_close(self)

        try:
            config = BenchmarkConfig(
                url=url,
                connections=2,
                duration=30.0,
                _quiet=True,
                websocket=WebSocketConfig(messages=["ping"], message_interval=5.0),
            )
            with patch.object(aiohttp.ClientSession, "close", _spy_close):
                task = asyncio.create_task(
                    websockets.run_websocket_benchmark(config, install_signal_handlers=False)
                )
                before.add(task)
                async with asyncio.timeout(5):
                    await connected.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            leaked = asyncio.all_tasks() - before
            leaked_names = _own(leaked)
            for t in leaked:
                t.cancel()
            if leaked:
                await asyncio.wait(leaked, timeout=2.0)
            return pending_at_close, leaked_names
        finally:
            await runner.cleanup()

    pending_at_close, leaked_names = asyncio.run(_run())
    assert pending_at_close and all(p == [] for p in pending_at_close), (
        f"run-owned tasks still running when ClientSession.close() ran: {pending_at_close}"
    )
    assert leaked_names == []


def test_control_websocket_benchmark_normal_completion_reaps_tasks_before_close() -> None:
    async def _run() -> list[list[str]]:
        connected = asyncio.Event()
        runner, url = await _start_ws_server(connected)
        before = asyncio.all_tasks()
        pending_at_close: list[list[str]] = []
        orig_close = aiohttp.ClientSession.close

        async def _spy_close(self: aiohttp.ClientSession) -> None:
            pending = asyncio.all_tasks() - before - {asyncio.current_task()}
            pending_at_close.append(_own(pending))
            await orig_close(self)

        try:
            config = BenchmarkConfig(
                url=url,
                connections=1,
                duration=0.3,
                _quiet=True,
                websocket=WebSocketConfig(messages=["ping"], message_interval=0.1),
            )
            with patch.object(aiohttp.ClientSession, "close", _spy_close):
                stats, code = await websockets.run_websocket_benchmark(
                    config, install_signal_handlers=False
                )
            assert stats.ws is not None and stats.ws.connections_opened >= 1
            assert code == 0
            return pending_at_close
        finally:
            await runner.cleanup()

    pending_at_close = asyncio.run(_run())
    assert pending_at_close and all(p == [] for p in pending_at_close), pending_at_close


def test_a_second_cancellation_does_not_cut_the_cleanup_short() -> None:
    async def _run() -> tuple[int, list[str]]:
        connected = asyncio.Event()
        closing = asyncio.Event()
        closed = 0
        runner, url = await _start_ws_server(connected)
        before = asyncio.all_tasks()
        orig_close = aiohttp.ClientSession.close

        async def _slow_close(self: aiohttp.ClientSession) -> None:
            nonlocal closed
            closing.set()
            await asyncio.sleep(0.05)
            await orig_close(self)
            closed += 1

        try:
            config = BenchmarkConfig(
                url=url,
                connections=2,
                duration=30.0,
                _quiet=True,
                websocket=WebSocketConfig(messages=["ping"], message_interval=5.0),
            )
            with patch.object(aiohttp.ClientSession, "close", _slow_close):
                task = asyncio.create_task(
                    websockets.run_websocket_benchmark(config, install_signal_handlers=False)
                )
                async with asyncio.timeout(5):
                    await connected.wait()
                    task.cancel()
                    await closing.wait()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            left = asyncio.all_tasks() - before - {task}
            return closed, _own(left)
        finally:
            await runner.cleanup()

    closed, left = asyncio.run(_run())
    assert closed == 2
    assert left == []


def test_a_run_that_cannot_start_leaves_no_task() -> None:
    async def _run() -> list[str]:
        config = BenchmarkConfig(
            url="wss://127.0.0.1:9/",
            duration=1.0,
            _quiet=True,
            ssl_config=SSLConfig(verify=True, ca_bundle="/nonexistent/ca.pem"),
            websocket=WebSocketConfig(),
        )
        with pytest.raises(CABundleError):
            await websockets.run_websocket_benchmark(config, install_signal_handlers=False)
        return _own(asyncio.all_tasks())

    assert asyncio.run(_run()) == []
