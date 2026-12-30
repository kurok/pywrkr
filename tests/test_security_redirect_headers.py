"""--follow-redirects keeps custom headers off another origin (#536).

Loopback servers on ephemeral ports only. Server A is the target of the run,
server B (another port, so another origin) stands for the host A sends the load
generator to.
"""

from __future__ import annotations

import asyncio
import base64
import json

import aiohttp
import pytest
from aiohttp import web

from pywrkr.backends import AiohttpBackend, HttpxBackend
from pywrkr.config import (
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    WebSocketConfig,
    WorkerStats,
    merge_stats,
)
from pywrkr.distributed import _deserialize_stats, _serialize_stats
from pywrkr.websockets import WsStats, execute_ws_step, run_websocket_benchmark
from pywrkr.workers import run_benchmark

CUSTOM = {
    "X-Api-Key": "test-key",
    "Authorization": "Bearer test-token",
    "Proxy-Authorization": "Basic dGVzdDp0ZXN0",
    "User-Agent": "test-agent/1",
    "Accept": "application/x-test",
    "Host": "vhost.test",
}
SECRET = ("X-Api-Key", "Authorization", "Proxy-Authorization")
SERVER_NAME = web.AppKey("name", str)


class _Servers:
    """A redirects, B records; ``/loc?to=`` picks the Location on either."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, dict[str, str]]] = []
        self.ports: dict[str, int] = {}
        self._runners: list[web.AppRunner] = []

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        name = request.app[SERVER_NAME]
        headers = request.headers.copy()
        self.seen.append((name, request.path, headers))
        target = request.query.get("to")
        if target:
            # "A"/"B" in a Location stands for that server's address.
            for other, port in self.ports.items():
                target = target.replace(f"//{other}/", f"//127.0.0.1:{port}/")
            status = int(request.query.get("status", "302"))
            return web.Response(status=status, headers={"Location": target})
        if headers.get("Upgrade", "").lower() == "websocket":
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type is aiohttp.WSMsgType.TEXT:
                    await ws.send_str("echo " + msg.data)
            return ws
        return web.Response(text="ok")

    async def __aenter__(self) -> "_Servers":
        for name in ("A", "B"):
            app = web.Application()
            app[SERVER_NAME] = name
            app.router.add_route("*", "/{tail:.*}", self._handle)
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            self._runners.append(runner)
            self.ports[name] = runner.addresses[0][1]
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        for runner in self._runners:
            await runner.cleanup()

    def url(self, server: str, path: str = "/end", scheme: str = "http") -> str:
        return f"{scheme}://127.0.0.1:{self.ports[server]}{path}"

    def to(self, location: str, scheme: str = "http", status: int = 302) -> str:
        """A URL on A that redirects to *location*."""
        return self.url("A", f"/go?status={status}&to={location}", scheme)

    def headers_at(self, server: str, path: str = "/end") -> dict[str, str]:
        (found,) = [h for n, p, h in self.seen if n == server and p == path]
        return found


def _run(body):
    async def main() -> None:
        async with _Servers() as servers:
            await body(servers)

    asyncio.run(main())


def _assert_stripped(headers, *, port: int) -> None:
    for name in SECRET:
        assert name not in headers, name
    assert headers.get("User-Agent") != CUSTOM["User-Agent"]
    assert headers.get("Accept") != CUSTOM["Accept"]
    assert headers["Host"] == f"127.0.0.1:{port}"


def _assert_kept(headers) -> None:
    for name, value in CUSTOM.items():
        assert headers.get(name) == value, name


async def _send(backend_name: str, url: str, headers: dict[str, str], **kwargs):
    """One request through a backend with --follow-redirects."""
    if backend_name == "httpx":
        pytest.importorskip("httpx")
        pytest.importorskip("h2")
        # An https base URL leaves HTTP/1.1 enabled, which the test servers speak.
        config = BenchmarkConfig(url="https://127.0.0.1/", follow_redirects=True, http2=True)
        backend = HttpxBackend(config, 4)
    else:
        config = BenchmarkConfig(url=url, follow_redirects=True, **kwargs)
        backend = AiohttpBackend(config, 4)
    stats = WorkerStats()
    try:
        async with backend.create_session(stats) as session:
            return await session.send("GET", url, dict(headers), None, 5)
    finally:
        await backend.aclose()


BACKENDS = ("aiohttp", "httpx")


@pytest.mark.parametrize("backend", BACKENDS)
def test_cross_origin_redirect_drops_custom_headers(backend):
    async def body(s: _Servers) -> None:
        resp = await _send(backend, s.to("http://B/end"), CUSTOM)
        assert resp.status == 200
        _assert_stripped(s.headers_at("B"), port=s.ports["B"])
        # The first hop, to the target itself, carries everything.
        _assert_kept(s.headers_at("A", "/go"))

    _run(body)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("location", ["/end", "http://A/end"])
def test_same_origin_redirect_keeps_headers(backend, location):
    async def body(s: _Servers) -> None:
        resp = await _send(backend, s.to(location), CUSTOM)
        assert resp.status == 200
        _assert_kept(s.headers_at("A"))

    _run(body)


def test_httpx_does_not_restart_auth_from_a_redirect_location():
    async def body(s: _Servers) -> None:
        location = f"http://test:unused@127.0.0.1:{s.ports['B']}/end"
        await _send("httpx", s.to(location), {})
        assert "Authorization" not in s.headers_at("B")

    _run(body)


@pytest.mark.parametrize("backend", BACKENDS)
def test_another_host_name_is_another_origin(backend):
    async def body(s: _Servers) -> None:
        location = f"http://localhost:{s.ports['A']}/end"
        await _send(backend, s.to(location), {"X-Api-Key": "test-key"})
        assert "X-Api-Key" not in s.headers_at("A")

    _run(body)


@pytest.mark.parametrize("backend", BACKENDS)
def test_host_name_case_is_the_same_origin(backend):
    async def body(s: _Servers) -> None:
        port = s.ports["A"]
        start = f"http://localhost:{port}/go?to=http://LOCALHOST:{port}/end"
        await _send(backend, start, {"X-Api-Key": "test-key"})
        assert s.headers_at("A")["X-Api-Key"] == "test-key"

    _run(body)


@pytest.mark.parametrize("backend", BACKENDS)
def test_headers_stay_off_after_returning_to_the_first_origin(backend):
    async def body(s: _Servers) -> None:
        back = f"http://127.0.0.1:{s.ports['A']}/end"
        start = s.to(f"http://127.0.0.1:{s.ports['B']}/go%3Fto={back}")
        await _send(backend, start, {"X-Api-Key": "test-key"})
        assert "X-Api-Key" not in s.headers_at("B", "/go")
        assert "X-Api-Key" not in s.headers_at("A")

    _run(body)


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_redirect_on_the_same_origin_keeps_the_cookie(backend):
    """`-C` cookies are sent in every request to the target (#666)."""

    async def body(s: _Servers) -> None:
        await _send(backend, s.to("/end"), {"Cookie": "a=1", "X-Api-Key": "test-key"})
        assert s.headers_at("A").get("Cookie") == "a=1"

    _run(body)


def test_latency_breakdown_covers_the_followed_request():
    async def body(s: _Servers) -> None:
        config = BenchmarkConfig(
            url=s.to("http://B/end"),
            headers={"X-Api-Key": "test-key"},
            follow_redirects=True,
            latency_breakdown=True,
            num_requests=1,
            connections=1,
            _quiet=True,
        )
        stats, _ = await run_benchmark(config, install_signal_handlers=False)
        assert stats.total_requests == 1
        assert stats.status_codes == {200: 1}
        assert len(stats.breakdowns) == 1
        assert "X-Api-Key" not in s.headers_at("B")

    _run(body)


def test_run_with_basic_auth_and_cookie():
    async def body(s: _Servers) -> None:
        config = BenchmarkConfig(
            url=s.to("http://B/end", status=307),
            method="POST",
            body=b"{}",
            headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
            basic_auth="user:test",
            cookies=["sid=test"],
            follow_redirects=True,
            num_requests=1,
            connections=1,
            _quiet=True,
        )
        await run_benchmark(config, install_signal_handlers=False)
        first = s.headers_at("A", "/go")
        assert first["Authorization"] == "Basic " + base64.b64encode(b"user:test").decode()
        final = s.headers_at("B")
        for name in ("Authorization", "Cookie", "X-Api-Key"):
            assert name not in final, name
        # It describes the body a 307 sends again.
        assert final["Content-Type"] == "application/json"

    _run(body)


def test_scenario_step_headers():
    async def body(s: _Servers) -> None:
        step = ScenarioStep(path="/go?to=http://B/end", headers={"X-Step-Key": "test-step"})
        same = ScenarioStep(path="/go?to=/same", headers={"X-Step-Key": "test-step"})
        config = BenchmarkConfig(
            url=s.url("A"),
            scenario=Scenario(name="s", steps=[step, same]),
            headers={"X-Api-Key": "test-key"},
            follow_redirects=True,
            num_requests=2,
            connections=1,
            _quiet=True,
        )
        await run_benchmark(config, install_signal_handlers=False)
        kept = s.headers_at("A", "/same")
        assert (kept["X-Step-Key"], kept["X-Api-Key"]) == ("test-step", "test-key")
        final = s.headers_at("B")
        assert "X-Step-Key" not in final
        assert "X-Api-Key" not in final

    _run(body)


WS_HEADERS = {"X-Api-Key": "test-key", "Authorization": "Bearer test-token"}


@pytest.mark.parametrize("cross", [True, False])
def test_ws_run(cross):
    async def body(s: _Servers) -> None:
        config = BenchmarkConfig(
            url=s.to("http://B/end" if cross else "/end", scheme="ws"),
            headers=dict(WS_HEADERS),
            follow_redirects=True,
            connections=1,
            duration=0.3,
            websocket=WebSocketConfig(messages=["hi"], expect_reply=True, message_interval=0.05),
            _quiet=True,
        )
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        assert stats.status_codes[101] >= 1, stats.error_types
        server = "B" if cross else "A"
        final = next(h for n, p, h in s.seen if n == server and p == "/end")
        for name, value in WS_HEADERS.items():
            assert final.get(name) == (None if cross else value), name

    _run(body)


@pytest.mark.parametrize("cross", [True, False])
def test_ws_scenario_step(cross):
    async def body(s: _Servers) -> None:
        url = s.to("http://B/end" if cross else "/end", scheme="ws")
        backend = AiohttpBackend(BenchmarkConfig(url=url, follow_redirects=True), 4)
        stats = WorkerStats()
        try:
            async with backend.create_session(stats) as session:
                outcome = await execute_ws_step(
                    session.raw_websocket_session(),
                    url,
                    dict(WS_HEADERS),
                    send="hi",
                    expect_contains="echo",
                    hold=0,
                    timeout=5,
                    stats=stats,
                    ws_stats=WsStats(),
                )
        finally:
            await backend.aclose()
        assert outcome.ok, outcome.error
        final = s.headers_at("B" if cross else "A")
        for name, value in WS_HEADERS.items():
            assert final.get(name) == (None if cross else value), name

    _run(body)


# -- the withheld headers are visible in the results --------------------------

NOTICE = "left the origin; custom headers were not sent there"
VALUES = {
    "X-Api-Key": "value-apikey-3f9a",
    "Authorization": "Bearer value-token-81c2",
    "User-Agent": "value-agent-55d0",
}
COOKIE = "sid=value-cookie-e47b"


def _http1_httpx(monkeypatch) -> None:
    """Let a whole --http2 run talk to the cleartext HTTP/1.1 test servers."""
    httpx = pytest.importorskip("httpx")
    pytest.importorskip("h2")
    real = httpx.AsyncHTTPTransport
    monkeypatch.setattr(
        httpx,
        "AsyncHTTPTransport",
        lambda **kwargs: real(**{**kwargs, "http1": True, "http2": False}),
    )


async def _report(kind: str, s: _Servers, location: str, tmp_path, headers) -> "BenchmarkConfig":
    """Run three requests (or sockets) through a redirect with text and JSON output."""
    ws = kind == "ws"
    config = BenchmarkConfig(
        url=s.to(location, scheme="ws" if ws else "http"),
        headers=dict(headers),
        cookies=[COOKIE] if headers else [],
        follow_redirects=True,
        http2=kind == "httpx",
        num_requests=None if ws else 3,
        duration=0.3 if ws else None,
        connections=3 if ws else 1,
        websocket=WebSocketConfig(messages=["hi"], expect_reply=True, message_interval=0.05)
        if ws
        else None,
        json_output=str(tmp_path / "out.json"),
    )
    run = run_websocket_benchmark if ws else run_benchmark
    await run(config, install_signal_handlers=False)
    return config


KINDS = ("aiohttp", "httpx", "ws")


@pytest.mark.parametrize("kind", KINDS)
def test_withheld_headers_are_reported_once(kind, tmp_path, monkeypatch, capsys, caplog):
    if kind == "httpx":
        _http1_httpx(monkeypatch)

    async def body(s: _Servers) -> None:
        await _report(kind, s, "http://B/end", tmp_path, VALUES)

    _run(body)
    out, err = capsys.readouterr()
    (line,) = [line for line in out.splitlines() if NOTICE in line]
    assert line.strip() == f"NOTE: 3 redirects {NOTICE}"
    text = (tmp_path / "out.json").read_text()
    assert json.loads(text)["redirect_headers_withheld"] == 3
    for value in [*VALUES.values(), COOKIE]:
        for output in (out, err, caplog.text, text):
            assert value not in output


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "location,headers",
    [("/end", VALUES), ("http://B/end", {})],
    ids=["same-origin", "no-custom-headers"],
)
def test_no_notice_when_nothing_is_withheld(kind, location, headers, tmp_path, monkeypatch, capsys):
    if kind == "httpx":
        _http1_httpx(monkeypatch)

    async def body(s: _Servers) -> None:
        await _report(kind, s, location, tmp_path, headers)

    _run(body)
    out, _ = capsys.readouterr()
    assert NOTICE not in out
    assert json.loads((tmp_path / "out.json").read_text())["redirect_headers_withheld"] == 0


@pytest.mark.parametrize("credential", [{"basic_auth": "user:test"}, {"cookies": [COOKIE]}])
def test_a_header_the_library_drops_itself_is_still_counted(credential):
    async def body(s: _Servers) -> None:
        config = BenchmarkConfig(
            url=s.to("http://B/end"),
            follow_redirects=True,
            num_requests=1,
            connections=1,
            _quiet=True,
            **credential,
        )
        stats, _ = await run_benchmark(config, install_signal_handlers=False)
        assert stats.redirect_headers_withheld == 1

    _run(body)


def test_scenario_ws_step_is_counted():
    async def body(s: _Servers) -> None:
        url = s.to("http://B/end", scheme="ws")
        step = ScenarioStep(path=url, ws=url, send="hi", expect_message_contains="echo")
        config = BenchmarkConfig(
            url=s.url("A"),
            scenario=Scenario(name="s", steps=[step]),
            headers={"X-Api-Key": "test-key"},
            follow_redirects=True,
            num_requests=1,
            connections=1,
            _quiet=True,
        )
        stats, _ = await run_benchmark(config, install_signal_handlers=False)
        assert stats.redirect_headers_withheld == 1

    _run(body)


def test_count_survives_merge_and_the_worker_protocol():
    stats = WorkerStats(redirect_headers_withheld=2)
    wire = json.loads(json.dumps(_serialize_stats(stats)))
    assert _deserialize_stats(wire).redirect_headers_withheld == 2
    assert merge_stats([stats, _deserialize_stats(wire)]).redirect_headers_withheld == 4
    # A worker that predates the field.
    del wire["redirect_headers_withheld"]
    assert _deserialize_stats(wire).redirect_headers_withheld == 0
    with pytest.raises(ValueError, match="redirect_headers_withheld"):
        _deserialize_stats({**wire, "redirect_headers_withheld": -1})
