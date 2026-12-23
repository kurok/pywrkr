"""A redirect from http to https gets the TLS settings of a direct https target (#848)."""

from __future__ import annotations

import asyncio
import contextlib
import ssl

import pytest
from aiohttp import web

import pywrkr
from pywrkr.config import WebSocketConfig
from pywrkr.websockets import run_websocket_benchmark
from tests.helpers import OPENSSL, free_port, make_test_pki

pytestmark = pytest.mark.skipif(OPENSSL is None, reason="needs the openssl command")

BACKENDS = pytest.mark.parametrize("http2", [False, True], ids=["http1", "http2"])


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    return make_test_pki(tmp_path_factory.mktemp("pki"))


@contextlib.asynccontextmanager
async def _servers(pki):
    """The http URL of a server that redirects to an https one."""
    from hypercorn.asyncio import serve
    from hypercorn.config import Config

    http, https = free_port(), free_port()

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        plain = scope["scheme"] == "http"
        headers = [(b"content-length", b"0")]
        if plain:
            headers.append((b"location", f"https://127.0.0.1:{https}/".encode()))
        await send(
            {"type": "http.response.start", "status": 302 if plain else 200, "headers": headers}
        )
        await send({"type": "http.response.body", "body": b""})

    stop = asyncio.Event()
    tasks = []
    for port in (http, https):
        config = Config()
        config.bind = [f"127.0.0.1:{port}"]
        config.errorlog = None
        if port == https:
            config.certfile, config.keyfile = str(pki[1]), str(pki[2])
        tasks.append(asyncio.create_task(serve(app, config, shutdown_trigger=stop.wait)))
    try:
        for port in (http, https):
            for _ in range(200):
                with contextlib.suppress(OSError):
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.close()
                    break
                await asyncio.sleep(0.02)
        yield f"http://127.0.0.1:{http}/"
    finally:
        stop.set()
        await asyncio.gather(*tasks)


async def _run(pki, http2: bool, ssl_config) -> pywrkr.WorkerStats:
    async with _servers(pki) as url:
        stats, _ = await pywrkr.run_benchmark(
            pywrkr.BenchmarkConfig(
                url=url,
                connections=1,
                num_requests=2,
                duration=None,
                http2=http2,
                follow_redirects=True,
                ssl_config=ssl_config,
                _quiet=True,
            )
        )
    return stats


@BACKENDS
@pytest.mark.parametrize("trusted", [False, True], ids=["default", "ca-bundle"])
def test_the_redirect_target_is_reached(pki, http2, trusted):
    settings = (
        pywrkr.SSLConfig(verify=True, ca_bundle=str(pki[0])) if trusted else pywrkr.SSLConfig()
    )
    stats = asyncio.run(_run(pki, http2, settings))
    assert dict(stats.error_types) == {}
    assert dict(stats.status_codes) == {200: 2}


@BACKENDS
def test_verification_still_refuses_an_unknown_ca(pki, http2):
    stats = asyncio.run(_run(pki, http2, pywrkr.SSLConfig(verify=True)))
    assert stats.errors == 2
    assert not stats.status_codes


@pytest.mark.parametrize("verify, opened", [(False, 1), (True, 0)])
def test_a_redirected_websocket_handshake(pki, verify, opened):
    async def run():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pki[1], pki[2])

        async def socket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for _ in ws:
                pass
            return ws

        async def redirect(request):
            raise web.HTTPFound(target)

        runners = []
        ports = []
        for handler, tls in ((socket, context), (redirect, None)):
            app = web.Application()
            app.router.add_get("/", handler)
            runner = web.AppRunner(app)
            await runner.setup()
            runners.append(runner)
            site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls)
            await site.start()
            ports.append(runner.addresses[0][1])
        target = f"https://127.0.0.1:{ports[0]}/"
        try:
            stats, _ = await run_websocket_benchmark(
                pywrkr.BenchmarkConfig(
                    url=f"ws://127.0.0.1:{ports[1]}/",
                    connections=1,
                    duration=1.0,
                    follow_redirects=True,
                    websocket=WebSocketConfig(),
                    ssl_config=pywrkr.SSLConfig(verify=verify),
                    _quiet=True,
                )
            )
        finally:
            for runner in runners:
                await runner.cleanup()
        return stats

    assert asyncio.run(run()).ws.connections_opened == opened
