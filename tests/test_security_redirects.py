"""WebSocket handshakes and metrics pushes do not follow redirects (#494).

Loopback servers only. The "second" server stands for a host the first one
tries to send the load generator to.
"""

from __future__ import annotations

import asyncio
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aiohttp
import pytest
from aiohttp import web

from pywrkr import reporting
from pywrkr.backends import AiohttpBackend
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, WebSocketConfig, WorkerStats
from pywrkr.reporting import export_to_prometheus
from pywrkr.streaming import PushFailureLog, push_results
from pywrkr.websockets import WsStats, execute_ws_step, run_websocket_benchmark
from tests.collector_fixture import CollectorReceiver

# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------


class _Pair:
    """A redirecting server (``/ws``) and a WebSocket echo server (``/internal``)."""

    def __init__(self) -> None:
        self.hits: list[dict[str, str]] = []
        self._runners: list[web.AppRunner] = []
        self.redirect_port = 0
        self.target_port = 0

    async def _site(self, app: web.Application) -> int:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self._runners.append(runner)
        return runner.addresses[0][1]

    async def start(self) -> "_Pair":
        async def internal(request: web.Request) -> web.WebSocketResponse:
            self.hits.append(dict(request.headers))
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type is aiohttp.WSMsgType.TEXT:
                    await ws.send_str("echo " + msg.data)
            return ws

        target = web.Application()
        target.router.add_get("/internal", internal)
        self.target_port = await self._site(target)

        async def redirect(request: web.Request) -> web.Response:
            raise web.HTTPFound(f"http://127.0.0.1:{self.target_port}/internal")

        async def plain(request: web.Request) -> web.Response:
            return web.Response(text="ok")

        front = web.Application()
        front.router.add_get("/ws", redirect)
        front.router.add_get("/", plain)
        self.redirect_port = await self._site(front)
        return self

    async def stop(self) -> None:
        for runner in self._runners:
            await runner.cleanup()

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.redirect_port}/ws"


def _with_pair(test):
    """Run an async test body against a fresh pair of servers (no async plugin needed)."""

    def runner() -> None:
        async def main() -> None:
            p = await _Pair().start()
            try:
                await test(p)
            finally:
                await p.stop()

        asyncio.run(main())

    runner.__name__ = test.__name__
    runner.__doc__ = test.__doc__
    return runner


def _async_test(test):
    def runner() -> None:
        asyncio.run(test())

    runner.__name__ = test.__name__
    return runner


def _scenario(*steps: ScenarioStep) -> Scenario:
    return Scenario(name="s", steps=list(steps))


def _ws_step(url: str) -> ScenarioStep:
    return ScenarioStep(path=url, ws=url, send="hi", expect_message_contains="echo")


async def _run_step(config: BenchmarkConfig, url: str):
    backend = AiohttpBackend(config, 10)
    stats, ws_stats = WorkerStats(), WsStats()
    try:
        async with backend.create_session(stats) as session:
            outcome = await execute_ws_step(
                session.raw_websocket_session(),
                url,
                {"X-Api-Key": "K"},
                send="hi",
                expect_contains="echo",
                hold=0,
                timeout=3,
                stats=stats,
                ws_stats=ws_stats,
            )
    finally:
        await backend.aclose()
    return outcome, stats


@_with_pair
async def test_ws_run_refuses_a_redirect(pair):
    config = BenchmarkConfig(
        url=pair.ws_url,
        connections=1,
        duration=1.0,
        _quiet=True,
        websocket=WebSocketConfig(),
    )
    stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
    assert pair.hits == []
    assert stats.status_codes[302] >= 1
    assert stats.error_types["ws_handshake_302"] >= 1


@_with_pair
async def test_ws_step_refuses_a_redirect(pair):
    config = BenchmarkConfig(url=pair.ws_url, scenario=_scenario(_ws_step(pair.ws_url)))
    outcome, stats = await _run_step(config, pair.ws_url)
    assert outcome.ok is False
    assert outcome.error is not None and "WSHandshake 302" in outcome.error
    assert pair.hits == []
    assert stats.status_codes[302] == 1


@_with_pair
async def test_ws_run_follows_a_redirect_when_asked(pair):
    config = BenchmarkConfig(
        url=pair.ws_url,
        connections=1,
        duration=1.0,
        follow_redirects=True,
        _quiet=True,
        websocket=WebSocketConfig(),
    )
    stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
    assert len(pair.hits) >= 1
    assert stats.status_codes[101] >= 1
    assert stats.status_codes[302] == 0


@_with_pair
async def test_ws_step_follows_a_redirect_when_asked(pair):
    config = BenchmarkConfig(
        url=pair.ws_url,
        follow_redirects=True,
        scenario=_scenario(_ws_step(pair.ws_url)),
    )
    outcome, _ = await _run_step(config, pair.ws_url)
    assert outcome.ok is True
    assert len(pair.hits) == 1
    # Another port is another origin, so the custom header stays behind (#536).
    assert "X-Api-Key" not in pair.hits[0]


@_with_pair
async def test_ws_step_still_connects_without_a_redirect(pair):
    url = f"ws://127.0.0.1:{pair.target_port}/internal"
    config = BenchmarkConfig(url=url, scenario=_scenario(_ws_step(url)))
    outcome, _ = await _run_step(config, url)
    assert outcome.ok is True


@_with_pair
async def test_latency_breakdown_survives_with_a_ws_step(pair):
    http_step = ScenarioStep(path=f"http://127.0.0.1:{pair.redirect_port}/")
    config = BenchmarkConfig(
        url=f"http://127.0.0.1:{pair.redirect_port}/",
        latency_breakdown=True,
        scenario=_scenario(http_step, _ws_step(pair.ws_url)),
    )
    backend = AiohttpBackend(config, 10)
    stats = WorkerStats()
    try:
        async with backend.create_session(stats) as session:
            resp = await session.send(
                "GET", f"http://127.0.0.1:{pair.redirect_port}/", {}, None, 3, trace_ctx={}
            )
    finally:
        await backend.aclose()
    assert resp.status == 200
    assert len(stats.breakdowns) == 1


@_with_pair
async def test_ws_step_refuses_a_redirect_with_latency_breakdown(pair):
    config = BenchmarkConfig(
        url=pair.ws_url,
        latency_breakdown=True,
        scenario=_scenario(_ws_step(pair.ws_url)),
    )
    backend = AiohttpBackend(config, 10)
    stats = WorkerStats()
    try:
        session = backend.create_session(stats)
        assert len(session.raw_websocket_session().trace_configs) == 2
        await session.__aexit__(None, None, None)
    finally:
        await backend.aclose()
    outcome, _ = await _run_step(config, pair.ws_url)
    assert outcome.ok is False
    assert pair.hits == []


@_with_pair
async def test_ws_step_with_latency_breakdown_succeeds(pair):
    url = f"ws://127.0.0.1:{pair.target_port}/internal"
    config = BenchmarkConfig(url=url, latency_breakdown=True, scenario=_scenario(_ws_step(url)))
    outcome, _ = await _run_step(config, url)
    assert outcome.ok is True


@_async_test
async def test_create_session_adds_no_trace_without_ws_step():
    http_only = BenchmarkConfig(
        url="http://127.0.0.1:1/", scenario=_scenario(ScenarioStep(path="/"))
    )
    plain = BenchmarkConfig(url="http://127.0.0.1:1/")
    for config in (http_only, plain):
        backend = AiohttpBackend(config, 10)
        try:
            session = backend.create_session(WorkerStats())
            assert session.raw_websocket_session().trace_configs == []
            await session.__aexit__(None, None, None)
        finally:
            await backend.aclose()


@_async_test
async def test_create_session_adds_one_trace_for_a_ws_step():
    config = BenchmarkConfig(
        url="http://127.0.0.1:1/", scenario=_scenario(_ws_step("ws://127.0.0.1:1/x"))
    )
    backend = AiohttpBackend(config, 10)
    try:
        session = backend.create_session(WorkerStats())
        assert len(session.raw_websocket_session().trace_configs) == 1
        await session.__aexit__(None, None, None)
    finally:
        await backend.aclose()


def test_each_refusal_trace_is_a_fresh_config():
    from pywrkr.backends import create_redirect_refusal_trace

    assert create_redirect_refusal_trace() is not create_redirect_refusal_trace()


# ---------------------------------------------------------------------------
# Metrics push
# ---------------------------------------------------------------------------


class _Redirecting:
    """Answers every POST with a redirect; records every request it gets."""

    def __init__(self, status: int, location: str = "/admin") -> None:
        self.seen: list[tuple[str, str, dict[str, str]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                outer.seen.append(
                    (self.command, self.path, {k.lower(): v for k, v in self.headers.items()})
                )
                if self.command == "POST":
                    self.send_response(status)
                    self.send_header("Location", location)
                else:
                    self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_POST = _answer  # noqa: N815 - http.server API
            do_GET = _answer  # noqa: N815 - http.server API

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def __enter__(self) -> "_Redirecting":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)

    def methods(self) -> list[str]:
        return [m for m, _, _ in self.seen]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_prometheus_push_refuses_a_redirect(status):
    with _Redirecting(status) as server:
        sink: list[str] = []
        ok = export_to_prometheus({}, f"http://127.0.0.1:{server.port}", {}, sink)
    assert ok is False
    assert str(status) in sink[0]
    assert "GET" not in server.methods()
    assert server.methods() == ["POST"]


def test_prometheus_push_refuses_a_redirect_with_basic_auth():
    with _Redirecting(302) as second:
        with _Redirecting(302, f"http://127.0.0.1:{second.port}/admin") as first:
            sink: list[str] = []
            ok = export_to_prometheus({}, f"http://ci:pw@127.0.0.1:{first.port}", {"a": "b"}, sink)
    assert ok is False
    assert second.seen == []
    assert "pw" not in sink[0]


def test_prometheus_push_still_succeeds():
    with CollectorReceiver() as receiver:
        assert export_to_prometheus({}, receiver.url, {}) is True
        assert len(receiver.received("/metrics/job/pywrkr")) == 1


def test_streaming_push_reports_redirect_as_failure():
    with _Redirecting(302) as server:
        config = BenchmarkConfig(
            url="http://x/", prom_remote_write=f"http://127.0.0.1:{server.port}"
        )
        log = PushFailureLog()
        assert push_results({}, {}, config, log) is False
    assert log.failures == 1
    assert "302" in log.entries()[0]["error"]
    assert server.methods() == ["POST"]


def test_export_errors_list_a_redirected_push():
    with _Redirecting(302) as server:
        config = BenchmarkConfig(
            url="http://x/", prom_remote_write=f"http://127.0.0.1:{server.port}"
        )
        errors = reporting.run_observability_exports(WorkerStats(), 1.0, 1, config)
    assert len(errors) == 1
    assert "302" in str(errors[0])


def test_push_refuses_file_scheme(tmp_path):
    from pywrkr.reporting import _open_push_request

    target = tmp_path / "x"
    target.write_text("data")
    req = urllib.request.Request(target.as_uri(), data=b"x", method="POST")
    with pytest.raises(urllib.request.URLError, match="unknown url type"):
        _open_push_request(req, 2)
