"""Each socket of a ws:// run is a client with its own cookies (#852)."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import web

from pywrkr.config import BenchmarkConfig, WebSocketConfig
from pywrkr.websockets import run_websocket_benchmark

HOSTS = pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])


def _handshake_cookies(host: str, *, hang_up: bool = False, **options) -> list[str]:
    """The Cookie header of each handshake; the server gives each one its own ``sid``."""
    seen: list[str] = []

    async def handler(request):
        seen.append(request.headers.get("Cookie", ""))
        ws = web.WebSocketResponse()
        ws.set_cookie("sid", f"s{len(seen)}")
        await ws.prepare(request)
        if hang_up:
            await ws.close()
        async for _ in ws:
            pass
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        try:
            await run_websocket_benchmark(
                BenchmarkConfig(
                    url=f"ws://{host}:{runner.addresses[0][1]}/", _quiet=True, **options
                )
            )
        finally:
            await runner.cleanup()

    asyncio.run(run())
    return seen


@HOSTS
def test_no_socket_sends_the_cookie_of_another(host):
    # One after another, so that an earlier answer is there before the next handshake.
    seen = _handshake_cookies(
        host, connections=4, duration=1.0, ramp_up=0.5, websocket=WebSocketConfig()
    )
    assert seen == [""] * 4


@HOSTS
@pytest.mark.parametrize("keep", [True, False])
def test_a_reconnect_sends_the_cookie_of_its_socket(host, keep):
    seen = _handshake_cookies(
        host,
        hang_up=True,
        connections=1,
        duration=1.0,
        session_cookies=keep,
        websocket=WebSocketConfig(reconnect=True, reconnect_delay=0.05),
    )
    assert len(seen) >= 3
    expected = [f"sid=s{i}" for i in range(1, len(seen))] if keep else [""] * (len(seen) - 1)
    assert seen == ["", *expected]
