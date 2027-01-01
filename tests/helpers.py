"""Helpers that more than one test file uses.

Three of them run pywrkr: :func:`cli` in a process, :func:`spawn_cli` with
:func:`finish_cli` for a process that the test signals, and :func:`run_main` in
this process. All of them fail when the output has a traceback: a crash ends with
exit code 1, which is also the documented code of a failed run, so a test that
checks only the code would pass. A test that causes a crash on purpose says so
with ``allow_traceback=True``.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import io
import json
import shutil
import socket
import subprocess  # nosec B404 - runs pywrkr and the local openssl with fixed arguments
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch

import pytest
from aiohttp import ClientError, WSMsgType, web

from pywrkr.backends import http2_available
from pywrkr.config import BenchmarkConfig, WebSocketConfig, WorkerStats
from pywrkr.distributed import _serialize_stats
from pywrkr.main import _build_parser, _parse_and_validate_args, main
from pywrkr.traffic_profiles import RateLimiter

# --- running pywrkr -----------------------------------------------------------


class MainResult(NamedTuple):
    """What a call of ``main()`` did; the names are those of a ``CompletedProcess``."""

    #: The code given to ``sys.exit``; None when ``main()`` returned without it.
    returncode: int | str | None
    stdout: str
    stderr: str


def _assert_no_traceback(stdout: str, stderr: str) -> None:
    for name, text in (("stdout", stdout), ("stderr", stderr)):
        if "Traceback" in text:
            pytest.fail(f"pywrkr printed a traceback on {name}:\n{text}")


def cli(
    *argv: str, timeout: float = 120, allow_traceback: bool = False, **kwargs
) -> subprocess.CompletedProcess:
    """Run ``python -m pywrkr *argv``; *kwargs* go to ``subprocess.run``."""
    done = subprocess.run(  # nosec B603
        [sys.executable, "-m", "pywrkr", *argv],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        **kwargs,
    )
    if not allow_traceback:
        _assert_no_traceback(done.stdout, done.stderr)
    return done


def spawn_cli(*argv: str) -> subprocess.Popen:
    """Start ``python -m pywrkr *argv`` and return at once; see :func:`finish_cli`."""
    return subprocess.Popen(  # nosec B603
        [sys.executable, "-m", "pywrkr", *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def finish_cli(
    proc: subprocess.Popen, timeout: float = 30, allow_traceback: bool = False
) -> tuple[str, str]:
    """Wait for a :func:`spawn_cli` process; return its (stdout, stderr)."""
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:  # a hang is a failure, not a stuck suite
        proc.kill()
        out, err = proc.communicate()
        pytest.fail(f"pywrkr still ran after {timeout}s\n{out}\n{err}")
    if not allow_traceback:
        _assert_no_traceback(out, err)
    return out, err


def run_main(*argv: str, allow_traceback: bool = False) -> MainResult:
    """Call ``main()`` in this process, so that the test can patch parts of pywrkr.

    An exception other than ``SystemExit`` reaches the test.
    """
    out, err = io.StringIO(), io.StringIO()
    code = None
    with (
        patch.object(sys, "argv", ["pywrkr", *argv]),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        try:
            main()
        except SystemExit as exc:
            code = 0 if exc.code is None else exc.code
    result = MainResult(code, out.getvalue(), err.getvalue())
    if not allow_traceback:
        _assert_no_traceback(result.stdout, result.stderr)
    return result


def check_scenario_args(path, *args):
    """Parse and validate a command line with ``--scenario path``."""
    parser = _build_parser()
    namespace = parser.parse_args(["--scenario", path, *args, "http://127.0.0.1:1"])
    return _parse_and_validate_args(parser, namespace)


def refused(capsys, path, *args):
    """The message for a scenario that :func:`check_scenario_args` must refuse."""
    with pytest.raises(SystemExit) as exc:
        check_scenario_args(path, *args)
    assert exc.value.code == 64, exc.value.code
    return capsys.readouterr().err


# --- ports --------------------------------------------------------------------


_closed_ports: list[socket.socket] = []


def free_port() -> int:
    """A loopback port for a server that the test starts next.

    Nothing reserves it, so another process can take it first. For a port that
    must refuse connections use :func:`closed_port`.
    """
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def closed_port() -> int:
    """A loopback port that refuses connections for the rest of the test process.

    A connected socket holds the port. So the system does not give it to a server of
    another test that runs at the same time. A socket that is only bound would do on
    Linux, but macOS lets a connection to it time out instead of refusing it.
    """
    with socket.create_server(("127.0.0.1", 0)) as server:
        client = socket.socket()
        client.bind(("127.0.0.1", 0))
        client.connect(server.getsockname())
        _closed_ports.extend((client, server.accept()[0]))
    return client.getsockname()[1]


def closed_port_url() -> str:
    return f"http://127.0.0.1:{closed_port()}/"


# --- servers ------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def server():
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/"
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)


HTTP2_READY = http2_available()
requires_http2 = unittest.skipUnless(HTTP2_READY, "requires pywrkr[http2]")

GZIP_BODY = gzip.compress(b"z" * 5000)


class _H2Server:
    """A hypercorn server speaking cleartext HTTP/2 (h2c) on an ephemeral port.

    Cleartext keeps the fixture cert-free: there is no ALPN handshake, so the
    client reaches HTTP/2 by prior knowledge, which is exactly the path
    ``--http2`` takes against an ``http://`` target.
    """

    def __init__(self) -> None:
        self.port = 0
        self._shutdown = asyncio.Event()
        self._task: "asyncio.Task | None" = None
        self.protocols: list[str] = []

    async def _app(self, scope, receive, send):
        if scope["type"] != "http":
            return
        self.protocols.append(scope.get("http_version", "?"))
        # Drain the request body. Leaving it unread makes hypercorn's h2 stream
        # bookkeeping blow up on requests that actually carry one.
        while True:
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        if scope.get("path") == "/trickle":
            await self._trickle(send)
            return
        if scope.get("path") == "/hang":
            # Never answers; ends on shutdown.
            await self._shutdown.wait()
            return
        body = b'{"ok": true}'
        extra: list[tuple[bytes, bytes]] = []
        if scope.get("path") == "/gzip":
            body = GZIP_BODY
            extra = [(b"content-encoding", b"gzip")]
        if scope.get("path") == "/vary":
            # Declared lengths alternate between 100 and 101.
            body = b"v" * (100 + self.protocols.count("2") % 2)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    *extra,
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def _trickle(self, send) -> None:
        """Send 1 byte every 0.3 s for about 30 s, stopping early on shutdown.

        The gaps are far below any per-phase read timeout, so only a cap on the
        whole request can end it.
        """
        count = 100
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-length", str(count).encode())],
            }
        )
        try:
            for i in range(count):
                await send({"type": "http.response.body", "body": b"x", "more_body": i < count - 1})
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._shutdown.wait(), timeout=0.3)
                if self._shutdown.is_set():
                    return
        except Exception:  # client went away mid-body; nothing to clean up
            return

    async def start(self) -> None:
        from hypercorn.asyncio import serve
        from hypercorn.config import Config

        self.port = free_port()

        config = Config()
        config.bind = [f"127.0.0.1:{self.port}"]
        config.accesslog = None
        config.errorlog = None
        self._task = asyncio.create_task(
            serve(self._app, config, shutdown_trigger=self._shutdown.wait)
        )
        await self._wait_ready()

    async def _wait_ready(self) -> None:
        for _ in range(100):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                writer.close()
                await writer.wait_closed()
                return
            except OSError:
                await asyncio.sleep(0.05)
        raise RuntimeError("h2 test server did not come up")

    async def stop(self) -> None:
        self._shutdown.set()
        if self._task is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._task, timeout=5)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    @property
    def gzip_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/gzip"

    @property
    def vary_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/vary"

    @property
    def hang_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hang"

    @property
    def trickle_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/trickle"


class WsTestServer:
    """A real WebSocket server, recording what the client actually did.

    ``closes`` is the point of it: the acceptance criterion is that the server
    sees a close frame for every socket, which only a server can attest to.
    """

    def __init__(self) -> None:
        self.closes: list[int | None] = []
        self.connects: list[float] = []
        self.received: list[str] = []
        self.headers: list[dict] = []
        self.queries: list[str] = []
        self.runner: web.AppRunner | None = None
        self.port = 0

    async def start(self) -> str:
        app = web.Application()
        app.router.add_get("/echo", self._echo)
        app.router.add_get("/push", self._push)
        app.router.add_get("/feed", self._feed)
        app.router.add_get("/deny", self._deny)
        app.router.add_get("/hangup", self._hangup)
        app.router.add_get("/slowclose", self._slowclose)
        app.router.add_get("/laggy", self._laggy)
        app.router.add_post("/login", self._login)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return f"127.0.0.1:{self.port}"

    async def wait_for_closes(self, count: int, timeout: float = 5.0) -> None:
        """Wait until *count* handlers have finished, rather than sleeping.

        A fixed sleep makes this test a coin flip on a loaded runner: the
        handler may simply not have returned yet.
        """
        deadline = time.monotonic() + timeout
        while len(self.closes) < count and time.monotonic() < deadline:
            await asyncio.sleep(0.02)

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    async def _prepare(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connects.append(time.monotonic())
        self.headers.append(dict(request.headers))
        self.queries.append(request.query_string)
        return ws

    async def _echo(self, request: web.Request) -> web.WebSocketResponse:
        ws = await self._prepare(request)
        async for msg in ws:
            if msg.type is WSMsgType.TEXT:
                self.received.append(msg.data)
                await ws.send_str(f"reply:{msg.data}")
        self.closes.append(ws.close_code)
        return ws

    async def _laggy(self, request: web.Request) -> web.WebSocketResponse:
        """Answers the first message very late, then settles into ~100ms.

        This is the shape that desynchronised the RTT timing: one reply misses
        its window, and from then on every reply is in flight when the next
        message goes out.
        """
        ws = await self._prepare(request)
        replies: list[asyncio.Task] = []
        count = 0

        async def _reply(delay: float) -> None:
            await asyncio.sleep(delay)
            with contextlib.suppress(Exception):
                await ws.send_str("pong")

        async for msg in ws:
            if msg.type is not WSMsgType.TEXT:
                break
            self.received.append(msg.data)
            count += 1
            replies.append(asyncio.create_task(_reply(0.6 if count == 1 else 0.1)))
        for task in replies:
            task.cancel()
        self.closes.append(ws.close_code)
        return ws

    async def _push(self, request: web.Request) -> web.WebSocketResponse:
        """Pushes continuously while still reading, so close still works."""
        ws = await self._prepare(request)

        async def pusher():
            # Swallow the reset that racing a close produces. Letting it
            # escape kills the handler before it can answer the close frame,
            # which would make pywrkr look like it leaked the socket.
            with contextlib.suppress(ConnectionResetError, ClientError, RuntimeError):
                while not ws.closed:
                    await ws.send_str("tick")
                    await asyncio.sleep(0.01)

        task = asyncio.create_task(pusher())
        async for _ in ws:
            pass
        task.cancel()
        self.closes.append(ws.close_code)
        return ws

    async def _feed(self, request: web.Request) -> web.WebSocketResponse:
        """Sends a welcome and a heartbeat before the message asked for."""
        ws = await self._prepare(request)
        await ws.send_str(json.dumps({"welcome": True}))
        async for msg in ws:
            if msg.type is WSMsgType.TEXT:
                self.received.append(msg.data)
                payload = json.loads(msg.data)
                await ws.send_str(json.dumps({"heartbeat": 1}))
                await ws.send_str(
                    json.dumps(
                        {
                            "subscribed": payload.get("channel"),
                            "auth": request.query.get("auth"),
                            "sid": "S-42",
                        }
                    )
                )
        self.closes.append(ws.close_code)
        return ws

    async def _slowclose(self, request: web.Request) -> web.WebSocketResponse:
        """Pushes without ever reading, so the close handshake never completes.

        Real services do this. It is the case that separates "the run took N
        seconds" from "the run plus waiting on an unresponsive peer took N".
        """
        ws = await self._prepare(request)
        with contextlib.suppress(ConnectionResetError, ClientError, RuntimeError):
            while not ws.closed:
                await ws.send_str("tick")
                await asyncio.sleep(0.02)
        return ws

    async def _hangup(self, request: web.Request) -> web.WebSocketResponse:
        """Closes the socket from the server side, unprompted."""
        ws = await self._prepare(request)
        await ws.send_str("bye")
        await ws.close(code=1001)
        self.closes.append(ws.close_code)
        return ws

    async def _deny(self, request: web.Request) -> web.Response:
        return web.Response(status=401, text="nope")

    async def _login(self, request: web.Request) -> web.Response:
        return web.json_response({"token": "tok-123"})


class WsServerCase(unittest.IsolatedAsyncioTestCase):
    """Base case that runs a real WebSocket server for each test."""

    async def asyncSetUp(self) -> None:
        self.server = WsTestServer()
        self.netloc = await self.server.start()

    async def asyncTearDown(self) -> None:
        await self.server.stop()

    def ws_url(self, path: str) -> str:
        return f"ws://{self.netloc}{path}"

    def http_url(self, path: str = "/") -> str:
        return f"http://{self.netloc}{path}"

    def config(self, path: str, **kwargs) -> BenchmarkConfig:
        ws_kwargs = {k[3:]: v for k, v in kwargs.items() if k.startswith("ws_")}
        rest = {k: v for k, v in kwargs.items() if not k.startswith("ws_")}
        rest.setdefault("connections", 2)
        rest.setdefault("duration", 1.0)
        return BenchmarkConfig(
            url=self.ws_url(path),
            _quiet=True,
            websocket=WebSocketConfig(**ws_kwargs),
            **rest,
        )


# --- TLS: TEST-ONLY KEY MATERIAL, made in a temporary directory -------------------

OPENSSL = shutil.which("openssl")

_OPENSSL_CONFIG = """\
[req]
distinguished_name = dn
prompt = no
[dn]
CN = pywrkr test only
[v3_ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
[v3_leaf]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""


def _openssl(*args: str, cwd: Path) -> None:
    if OPENSSL is None:
        raise RuntimeError("the openssl command is not available")
    try:
        subprocess.run([OPENSSL, *args], cwd=cwd, check=True, capture_output=True)  # nosec B603
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"openssl {' '.join(args[:2])} failed: {exc.stderr.decode(errors='replace')}"
        ) from exc


def make_test_ca(directory: Path, name: str = "ca") -> Path:
    """A throwaway self-signed CA certificate (and key) in *directory*."""
    (directory / "openssl.cnf").write_text(_OPENSSL_CONFIG)
    _openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-keyout", f"{name}.key", "-out", f"{name}.pem",
        "-subj", "/CN=pywrkr test CA - test only", "-config", "openssl.cnf",
        "-extensions", "v3_ca",
        cwd=directory,
    )  # fmt: skip
    return directory / f"{name}.pem"


def make_test_pki(directory: Path) -> tuple[Path, Path, Path]:
    """A throwaway CA and a 127.0.0.1 server certificate it signs.

    Returns:
        ``(ca_pem, server_pem, server_key)``.
    """
    make_test_ca(directory)
    cfg = "openssl.cnf"
    _openssl(
        "req", "-new", "-newkey", "rsa:2048", "-nodes",
        "-keyout", "server.key", "-out", "server.csr",
        "-subj", "/CN=127.0.0.1", "-config", cfg,
        cwd=directory,
    )  # fmt: skip
    _openssl(
        "x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
        "-CAcreateserial", "-days", "2", "-out", "server.pem",
        "-extfile", cfg, "-extensions", "v3_leaf",
        cwd=directory,
    )  # fmt: skip
    return directory / "ca.pem", directory / "server.pem", directory / "server.key"


# --- distributed mode ---------------------------------------------------------


def _frame(obj: dict) -> bytes:
    payload = json.dumps(obj).encode()
    return len(payload).to_bytes(4, "big") + payload


async def _bound_port(port_holder: list, timeout: float = 10.0) -> int:
    """Wait until the patched ``start_server`` has recorded the master's port.

    A fixed ``sleep(0.1)`` raced the bind. On a loaded runner the master was
    not listening yet, the fake worker connected to port 0, ``run_master``
    then waited for a peer that never arrived, and the test failed twenty
    seconds later as a bare ``asyncio.TimeoutError`` with nothing pointing at
    the cause.
    """
    deadline = time.monotonic() + timeout
    while not port_holder[0]:
        if time.monotonic() > deadline:
            raise AssertionError(f"master did not bind a port within {timeout}s")
        await asyncio.sleep(0.01)
    return port_holder[0]


def _result_msg(requests: int = 5, **extra) -> dict:
    stats = WorkerStats()
    stats.total_requests = requests
    return {"type": "result", "stats": _serialize_stats(stats), "duration": 1.0, **extra}


# --- rate limiter -------------------------------------------------------------


def guard(limiter: RateLimiter, limit: int = 200_000) -> None:
    """Make a runaway slot search raise instead of hanging the test."""
    real = limiter._current_rate
    calls = [0]

    def counted(now: float) -> float:
        calls[0] += 1
        if calls[0] > limit:
            raise RuntimeError(f"the slot search did not stop after {limit} rate lookups")
        return real(now)

    limiter._current_rate = counted  # type: ignore[method-assign]
    limiter._guard_calls = calls  # type: ignore[attr-defined]
