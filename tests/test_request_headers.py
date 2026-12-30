"""Shared headers sent by HTTP requests and WebSocket handshakes."""

import ast
import asyncio
import inspect
from importlib.util import resolve_name

import pytest
from aiohttp import web

from pywrkr import websockets
from pywrkr.config import BenchmarkConfig, WebSocketConfig
from pywrkr.workers import run_benchmark


def test_websocket_transport_does_not_import_workers():
    """Workers call WebSocket scenario steps, so the transport cannot depend on them."""
    # Walk function bodies too, since a deferred import can still form a cycle.
    for node in ast.walk(ast.parse(inspect.getsource(websockets))):
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), "pywrkr")
            imports = [module, *(f"{module}.{alias.name}" for alias in node.names)]
        else:
            continue
        assert "pywrkr.workers" not in imports, f"Worker import on line {node.lineno}"


@pytest.mark.parametrize("scheme", ["http", "ws"])
def test_benchmark_sends_configured_request_headers(scheme):
    seen = []

    async def handler(request):
        seen.append(
            tuple(request.headers.get(name) for name in ("X-Test", "Authorization", "Cookie"))
        )
        if request.headers.get("Upgrade") == "websocket":
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for _ in ws:
                pass
            return ws
        return web.Response()

    async def run():
        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            config = BenchmarkConfig(
                url=f"{scheme}://127.0.0.1:{runner.addresses[0][1]}/",
                connections=1,
                headers={"X-Test": "configured"},
                basic_auth="user:päss",
                cookies=["theme=blue", "token=a=b"],
                _quiet=True,
            )
            if scheme == "ws":
                config.duration = 0.5
                config.websocket = WebSocketConfig()
                benchmark = websockets.run_websocket_benchmark
            else:
                config.duration = None
                config.num_requests = 1
                benchmark = run_benchmark
            _, exit_code = await benchmark(config, install_signal_handlers=False)
            assert exit_code == 0
            assert config.headers == {"X-Test": "configured"}
        finally:
            await runner.cleanup()

    asyncio.run(run())

    assert seen == [("configured", "Basic dXNlcjpww6Rzcw==", "theme=blue; token=a=b")]
