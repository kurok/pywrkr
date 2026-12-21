"""The guard against load tests that reach a non-public address (#485).

The Jenkins check resolves TARGET_URL once; the Fargate task resolves it again
minutes later, so a changed DNS record could aim the run at an internal host.
With PYWRKR_DENY_PRIVATE_TARGETS set, pywrkr itself refuses to open a target
connection to anything that is not a public address, whatever DNS says.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import pathlib
import re
import socket
import sys
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr import netguard
from pywrkr.backends import BackendUnavailableError, create_backend
from pywrkr.config import BenchmarkConfig, WebSocketConfig
from pywrkr.distributed import _serialize_config, run_worker_node
from pywrkr.main import main
from pywrkr.netguard import (
    DENY_PRIVATE_ENV,
    deny_private_targets,
    is_public_address,
    public_only_socket,
    socket_factory_for_env,
)
from pywrkr.websockets import run_websocket_benchmark
from pywrkr.workers import run_benchmark

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_MODULE_TF = _ROOT / "infra/terraform/modules/ecs-service-pywrkr/main.tf"

_REAL_GETADDRINFO = socket.getaddrinfo


def _rebind(name: str, address: str):
    """Make *name* resolve to *address*, as a changed DNS record would."""

    def fake(host, port=0, *args, **kwargs):
        if host == name:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]
        return _REAL_GETADDRINFO(host, port, *args, **kwargs)

    return patch.object(socket, "getaddrinfo", side_effect=fake)


class _Counting:
    """A loopback HTTP server that counts what reaches it."""

    def __init__(self, redirect_to: str | None = None) -> None:
        self.hits = 0
        self._redirect_to = redirect_to
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        app.router.add_route("*", "/", self._handle)
        self.server = TestServer(app, host="127.0.0.1", port=0)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        self.hits += 1
        if self._redirect_to is not None:
            raise web.HTTPFound(self._redirect_to)
        return web.Response(text="internal")

    async def __aenter__(self) -> _Counting:
        await self.server.start_server()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.server.close()

    @property
    def port(self) -> int:
        return self.server.port


def _run(config: BenchmarkConfig):
    async def go():
        with contextlib.redirect_stdout(io.StringIO()):
            return await run_benchmark(config)

    return go()


def test_is_public_address():
    for ok in ("93.184.216.34", "2606:4700::1111"):
        assert is_public_address(ok), ok
    for bad in (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.0.1",
        "100.64.0.1",
        "169.254.170.2",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1%eth0",
        "fd00::1",
        "::ffff:10.0.0.1",
    ):
        assert not is_public_address(bad), bad


def test_is_public_address_embedded_ipv4_and_special_forms():
    for bad in (
        "64:ff9b::a00:1",  # NAT64 wrapping 10.0.0.1
        "::a00:1",  # IPv4-compatible
        "2002:a00:1::",  # 6to4 wrapping 10.0.0.1
        "ff02::1",
        "::",
        "::ffff:0.0.0.0",
        "64:ff9b:1::a00:1",  # local-use NAT64
        "fec0::1",  # site-local
        "::ffff:0:a00:1",  # IPv4-translated
        "169.254.170.2",
    ):
        assert not is_public_address(bad), bad
    # NAT64 around a public IPv4 address stays allowed.
    assert is_public_address("64:ff9b::5db8:d822")


def test_guard_env_parsing(monkeypatch):
    monkeypatch.delenv(DENY_PRIVATE_ENV, raising=False)
    assert deny_private_targets() is False
    for value, expected in (
        (" TRUE ", True),
        ("1", True),
        ("yes", True),
        ("0", False),
        ("", False),
        ("No", False),
    ):
        monkeypatch.setenv(DENY_PRIVATE_ENV, value)
        assert deny_private_targets() is expected, value
    monkeypatch.setenv(DENY_PRIVATE_ENV, "bogus")
    with pytest.raises(ValueError, match=DENY_PRIVATE_ENV):
        deny_private_targets()


def test_socket_factory_for_env(monkeypatch):
    monkeypatch.delenv(DENY_PRIVATE_ENV, raising=False)
    assert socket_factory_for_env() is None
    monkeypatch.setenv(DENY_PRIVATE_ENV, "1")
    assert socket_factory_for_env() is public_only_socket


def test_guard_leaves_mixed_answers_public_only():
    public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
    private = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))
    sock = public_only_socket(public)
    try:
        assert sock.family == socket.AF_INET
    finally:
        sock.close()
    with pytest.raises(OSError, match="refused non-public address 10.0.0.1"):
        public_only_socket(private)


def test_guard_blocks_a_name_that_resolves_to_loopback(monkeypatch):
    monkeypatch.setenv(DENY_PRIVATE_ENV, "1")

    async def go():
        async with _Counting() as srv:
            config = BenchmarkConfig(
                url=f"http://rebound.test:{srv.port}/", num_requests=3, connections=1
            )
            with _rebind("rebound.test", "127.0.0.1"):
                stats, _ = await _run(config)
            return srv.hits, stats.errors

    hits, errors = asyncio.run(go())
    assert hits == 0
    assert errors == 3


def test_guard_blocks_an_ip_literal(monkeypatch):
    monkeypatch.setenv(DENY_PRIVATE_ENV, "1")

    async def go():
        async with _Counting() as srv:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{srv.port}/", num_requests=3, connections=1
            )
            stats, _ = await _run(config)
            return srv.hits, stats.errors

    hits, errors = asyncio.run(go())
    assert hits == 0
    assert errors == 3


def test_guard_blocks_a_redirect_to_loopback(monkeypatch, caplog):
    monkeypatch.setenv(DENY_PRIVATE_ENV, "1")
    seen: list[str] = []

    def refuse_only_127_0_0_2(address: str) -> bool:
        seen.append(address)
        return address != "127.0.0.2"

    async def go():
        async with _Counting() as srv:
            srv._redirect_to = "http://127.0.0.2:%d/" % srv.port
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{srv.port}/",
                num_requests=3,
                connections=1,
                follow_redirects=True,
            )
            with patch.object(netguard, "is_public_address", refuse_only_127_0_0_2):
                stats, _ = await _run(config)
            return srv.hits, stats.errors, dict(stats.error_types)

    hits, errors, error_types = asyncio.run(go())
    assert errors == 3
    assert hits == 3  # the first hop is allowed, the redirect target is not
    assert error_types == {"ClientConnectorError": 3}
    assert "refused non-public address 127.0.0.2" in caplog.text
    assert "127.0.0.2" in seen


def test_guard_blocks_websocket_targets(monkeypatch):
    monkeypatch.setenv(DENY_PRIVATE_ENV, "1")
    hits = []

    async def ws_handler(request):
        hits.append(1)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        return ws

    async def go():
        app = web.Application()
        app.router.add_get("/ws", ws_handler)
        server = TestServer(app, host="127.0.0.1", port=0)
        await server.start_server()
        try:
            config = BenchmarkConfig(
                url=f"ws://127.0.0.1:{server.port}/ws",
                connections=1,
                duration=0.5,
                _quiet=True,
                websocket=WebSocketConfig(messages=["x"], message_interval=0.05),
            )
            with contextlib.redirect_stdout(io.StringIO()):
                await run_websocket_benchmark(config, install_signal_handlers=False)
        finally:
            await server.close()

    asyncio.run(go())
    assert hits == []


def test_guard_refuses_http2(monkeypatch):
    monkeypatch.setenv(DENY_PRIVATE_ENV, "1")
    config = BenchmarkConfig(url="http://example.com/", http2=True)
    with pytest.raises(BackendUnavailableError, match=DENY_PRIVATE_ENV):
        create_backend(config, 10)


def test_cli_refuses_http2_with_the_guard(monkeypatch, capsys):
    monkeypatch.setenv(DENY_PRIVATE_ENV, "1")
    argv = ["pywrkr", "--http2", "-n", "1", "http://127.0.0.1:9/"]
    with patch.object(sys, "argv", argv):
        with pytest.raises(SystemExit) as exc:
            main()
    assert exc.value.code == 64
    assert f"{DENY_PRIVATE_ENV} does not support --http2" in capsys.readouterr().err


def test_worker_reports_http2_with_the_guard(monkeypatch):
    """A master's http2 config must not crash a guarded worker."""
    monkeypatch.setenv(DENY_PRIVATE_ENV, "1")
    cfg = _serialize_config(BenchmarkConfig(url="http://127.0.0.1:9/", http2=True))

    async def go():
        got: list[dict] = []
        done = asyncio.Event()

        async def master(reader, writer):
            from pywrkr import distributed as d

            try:
                await d._send_msg(writer, {"type": "config", "config": cfg})
                got.append(await d._recv_msg(reader))
            finally:
                writer.close()
                done.set()

        server = await asyncio.start_server(master, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            code = await asyncio.wait_for(run_worker_node("127.0.0.1", port), 15)
            await asyncio.wait_for(done.wait(), 5)
        finally:
            server.close()
            await server.wait_closed()
        return code, got

    code, got = asyncio.run(go())
    assert code == 1
    assert got and got[0]["type"] == "error"
    assert DENY_PRIVATE_ENV in got[0]["error"]


def test_unknown_guard_value_is_an_error(monkeypatch, capsys):
    monkeypatch.setenv(DENY_PRIVATE_ENV, "maybe")
    with pytest.raises(ValueError, match=DENY_PRIVATE_ENV):
        deny_private_targets()
    with patch.object(sys, "argv", ["pywrkr", "-n", "1", "http://127.0.0.1:9/"]):
        with pytest.raises(SystemExit) as exc:
            main()
    assert exc.value.code == 64
    assert DENY_PRIVATE_ENV in capsys.readouterr().err


def test_worker_rejects_bad_guard_value(monkeypatch):
    monkeypatch.setenv(DENY_PRIVATE_ENV, "maybe")
    # The worker must give up before it ever opens the master connection.
    with patch("asyncio.open_connection", side_effect=AssertionError("connected")) as opened:
        assert asyncio.run(run_worker_node("127.0.0.1", 9)) == 1
    opened.assert_not_called()


def test_serialized_config_has_no_guard_field():
    data = _serialize_config(BenchmarkConfig(url="http://example.com/"))
    text = json.dumps(data).lower()
    assert "deny_private" not in text
    assert "private_target" not in text


def test_guard_is_off_by_default(monkeypatch):
    monkeypatch.delenv(DENY_PRIVATE_ENV, raising=False)

    async def go():
        async with _Counting() as srv:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{srv.port}/", num_requests=3, connections=1
            )
            stats, _ = await _run(config)
            return srv.hits, stats.errors

    hits, errors = asyncio.run(go())
    assert hits == 3
    assert errors == 0


def test_rebound_name_reaches_loopback_without_the_guard(monkeypatch):
    """Control for the blocking test: the rebound name does connect when the guard is off."""
    monkeypatch.delenv(DENY_PRIVATE_ENV, raising=False)

    async def go():
        async with _Counting() as srv:
            config = BenchmarkConfig(
                url=f"http://rebound.test:{srv.port}/", num_requests=3, connections=1
            )
            with _rebind("rebound.test", "127.0.0.1"):
                stats, _ = await _run(config)
            return srv.hits, stats.errors

    hits, errors = asyncio.run(go())
    assert hits == 3
    assert errors == 0


def test_single_region_tasks_enable_the_guard():
    text = _MODULE_TF.read_text()
    entries = re.findall(
        r'name\s*=\s*"PYWRKR_DENY_PRIVATE_TARGETS"\s*,\s*value\s*=\s*([^}]+?)\s*\}', text
    )
    assert len(entries) == 2, "master and worker environments must both set the guard"
    for value in entries:
        assert "var.deny_private_targets" in value
    master = text.split('resource "aws_ecs_task_definition" "worker"')[0]
    assert "PYWRKR_DENY_PRIVATE_TARGETS" in master
    assert text.count("PYWRKR_DENY_PRIVATE_TARGETS") == 2
