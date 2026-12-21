"""A rendered scenario ws: step URL stays on the run's target host (#533)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

import pywrkr
import pywrkr.templating as templating
from pywrkr.config import BenchmarkConfig, ScenarioStep, WorkerStats, load_scenario
from pywrkr.workers import _render_step

# Looked up by name so a missing class fails the tests that need it, not the whole file.
StepPathError = getattr(templating, "StepPathError", None) or type("Missing", (BaseException,), {})


class Servers:
    """Server A is the target and hands out a ws URL; server B records handshakes."""

    def __init__(self, next_value: str) -> None:
        self.next_value = next_value
        self.a_sockets: list[str] = []
        self.b_requests: list[dict[str, str]] = []
        self.port_a = 0
        self.port_b = 0

    def fill(self, text: str) -> str:
        return text.replace("{A}", str(self.port_a)).replace("{B}", str(self.port_b))

    async def login(self, request: web.Request) -> web.Response:
        return web.json_response({"next": self.fill(self.next_value), "id": "42"})

    async def socket_a(self, request: web.Request) -> web.WebSocketResponse:
        self.a_sockets.append(request.path_qs)
        return await _echo(request)

    async def socket_b(self, request: web.Request) -> web.WebSocketResponse:
        self.b_requests.append({"path": request.path_qs, **request.headers})
        return await _echo(request)


async def _echo(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    async for message in ws:
        await ws.send_str(message.data)
    return ws


async def _start(routes: dict[str, Any]) -> tuple[web.AppRunner, int]:
    app = web.Application()
    for route, handler in routes.items():
        app.router.add_get(route, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]


async def _run(servers: Servers, ws_url: str, tmp_path: Path) -> WorkerStats:
    runner_b, servers.port_b = await _start({"/{tail:.*}": servers.socket_b})
    runner_a, servers.port_a = await _start(
        {"/login": servers.login, "/{tail:.*}": servers.socket_a}
    )
    try:
        data = {
            "name": "s",
            "steps": [
                {
                    "name": "login",
                    "path": "/login",
                    "extract": {"next": {"json": "next"}, "id": {"json": "id"}},
                },
                {"name": "socket", "ws": servers.fill(ws_url), "send": "hi"},
            ],
        }
        path = tmp_path / "s.json"
        path.write_text(json.dumps(data))
        config = BenchmarkConfig(
            url=f"http://127.0.0.1:{servers.port_a}/",
            connections=1,
            threads=1,
            duration=0.5,
            timeout_sec=5,
            think_time=0.05,
            headers={"Authorization": "Bearer secret-credential"},
            scenario=load_scenario(str(path)),
        )
        with contextlib.redirect_stdout(io.StringIO()):
            stats, _ = await pywrkr.run_benchmark(config)
        return stats
    finally:
        await runner_a.cleanup()
        await runner_b.cleanup()


def _render(ws: str, value: str, target: str | None) -> str:
    step = ScenarioStep(path=ws, ws=ws)
    kwargs: dict[str, Any] = {}
    # The argument does not exist before the fix; leaving it out there lets the
    # "still works" cases pass on both sides.
    if "target_url" in inspect.signature(_render_step).parameters:
        kwargs["target_url"] = target
    path, _headers, _body = _render_step(step, {}, {"v": value}, False, **kwargs)
    return path


def test_extracted_ws_url_cannot_leave_the_target_host(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Both servers listen on 127.0.0.1; "localhost" is a different host name
    # from the target's "127.0.0.1", and would still reach server B.
    servers = Servers("ws://localhost:{B}/extracted-marker")
    with caplog.at_level(logging.DEBUG):
        stats = asyncio.run(_run(servers, "${next}", tmp_path))
    assert servers.b_requests == []
    assert stats.crashed_workers == 0
    # One counted error per iteration, and the user goes on to the next one.
    assert stats.error_types["StepPathError"] >= 2
    assert stats.errors == stats.error_types["StepPathError"]
    assert stats.step_errors["socket"] == stats.errors
    assert "extracted-marker" not in caplog.text
    assert not any("extracted-marker" in key for key in stats.error_types)


@pytest.mark.parametrize(
    "ws_url",
    [
        "ws://127.0.0.1:{A}/feed/${id}",
        "${next}",
    ],
)
def test_templated_ws_url_on_the_target_host_works(ws_url: str, tmp_path: Path) -> None:
    servers = Servers("ws://127.0.0.1:{A}/feed/42")
    stats = asyncio.run(_run(servers, ws_url, tmp_path))
    assert stats.errors == 0
    assert set(servers.a_sockets) == {"/feed/42"}


def test_another_port_on_the_target_host_works(tmp_path: Path) -> None:
    servers = Servers("ws://127.0.0.1:{B}/x")
    stats = asyncio.run(_run(servers, "${next}", tmp_path))
    assert stats.errors == 0
    assert servers.b_requests[0]["path"] == "/x"


@pytest.mark.parametrize("ws_url", ["ws://localhost:{B}/x", "ws://localhost:{B}/x/${id}"])
def test_ws_url_with_a_literal_host_may_name_another_host(ws_url: str, tmp_path: Path) -> None:
    servers = Servers("")
    stats = asyncio.run(_run(servers, ws_url, tmp_path))
    assert stats.errors == 0
    assert servers.b_requests


@pytest.mark.parametrize(
    "value",
    [
        "ws://evil.test/",
        "wss://user:p@target.test/",
        "wss://@target.test/",
        "http://target.test/",
        "https://target.test/",
        "ws://target.test\\@evil.test/",
        "ws://target.test/a b",
        "ws://target.test\t/",
        "ws://target.test\x00/",
        "ws://target.test\u2028/",
        "ws://target.test.evil.test/",
        "ws://target.test..",
        "ws://[target.test]evil.test/",
        "ws://[::1/",
        "ws:///x",
        "//target.test/x",
        "target.test/x",
        "",
    ],
)
def test_rendered_url_is_refused(value: str) -> None:
    with pytest.raises(StepPathError) as excinfo:
        _render("${v}", value, "http://target.test:8000/")
    assert "evil" not in str(excinfo.value)


@pytest.mark.parametrize(
    "template, value",
    [
        # The value completes or replaces the host, so the literal fixes nothing.
        ("ws://target.test${v}", ".evil.test/x"),
        ("ws://target.test${v}", "@evil.test/x"),
        ("ws://${v}/x", "evil.test"),
        ("ws://target.test:${v}/x", "1@evil.test"),
        ("wss://${v}", "evil.test/feed"),
    ],
)
def test_value_in_the_authority_is_refused(template: str, value: str) -> None:
    with pytest.raises(StepPathError):
        _render(template, value, "http://target.test/")


@pytest.mark.parametrize(
    "value, target",
    [
        ("ws://target.test/x", "http://target.test/"),
        ("wss://target.test:9443/x", "http://target.test:8000/"),
        ("WS://TARGET.TEST./x", "http://target.test/"),
        ("ws://target.test/x", "https://Target.Test./"),
        ("ws://[::1]:9/", "http://[::1]:5/"),
        ("ws://[0:0:0:0:0:0:0:1]/", "http://[::1]/"),
        ("ws://bücher.test/", "http://xn--bcher-kva.test/"),
    ],
)
def test_rendered_url_on_the_target_host_is_accepted(value: str, target: str) -> None:
    assert _render("${v}", value, target) == value


@pytest.mark.parametrize("target", [None, "", "://"])
def test_without_a_target_host_a_templated_authority_is_refused(target: str | None) -> None:
    with pytest.raises(StepPathError):
        _render("${v}", "ws://target.test/", target)


@pytest.mark.parametrize(
    "template",
    [
        "ws://other.test/feed?auth=${v}",
        "wss://other.test/${v}",
        "wss://user:p@other.test:9/x/${v}",
        "ws://other.test?q=${v}",
    ],
)
def test_literal_authority_is_not_restricted(template: str) -> None:
    value = "@evil.test"
    assert _render(template, value, "http://target.test/") == template.replace("${v}", value)


def test_literal_ws_url_is_not_restricted() -> None:
    assert _render("ws://other.test/x", "", "http://target.test/") == "ws://other.test/x"
