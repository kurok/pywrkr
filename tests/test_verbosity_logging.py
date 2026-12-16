"""`-v 3` / `-v 4` must reach stderr (#452).

Both levels label the per-request detail, but the worker loop emitted it at DEBUG
while ``main()`` pins the root logger at WARNING, so the two documented levels
printed nothing at all. The lines now go to the dedicated ``pywrkr.requests``
logger, and only that logger is raised, so other pywrkr INFO/DEBUG lines and
third-party debug logs stay silent.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import socket
import sys
import threading
import unittest

import pytest
from aiohttp import web

from pywrkr.config import BenchmarkConfig
from pywrkr.distributed import run_master, run_worker_node
from pywrkr.main import main
from pywrkr.workers import (
    REQUESTS_LOGGER_NAME,
    _CurrentStderrHandler,
    apply_verbosity_logging,
    request_logger,
)

# Each xdist worker scans its own range, so parallel workers do not collide.
_worker_number = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0")[2:] or 0)
_next_port = [18200 + 300 * _worker_number]


def _free_port() -> int:
    """A free port above 18000; each call hands out a new one."""
    for _ in range(250):
        port = _next_port[0]
        _next_port[0] += 1
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port")


@pytest.fixture(autouse=True)
def _reset_request_logger():
    yield
    apply_verbosity_logging(0)


@pytest.fixture
def server():
    """An aiohttp server on a free port above 18000, in its own thread."""
    port = _free_port()
    ready = threading.Event()
    stop: dict = {}

    def run() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def handler(request):
            return web.Response(text="ok")

        async def start() -> web.AppRunner:
            app = web.Application()
            app.router.add_get("/", handler)
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", port).start()
            return runner

        runner = loop.run_until_complete(start())
        stop["loop"] = loop
        stop["event"] = asyncio.Event()
        ready.set()
        loop.run_until_complete(stop["event"].wait())
        loop.run_until_complete(runner.cleanup())
        loop.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(10)
    yield f"http://127.0.0.1:{port}/"
    stop["loop"].call_soon_threadsafe(stop["event"].set)
    thread.join(10)


def _run_main(monkeypatch, url: str, *flags: str) -> None:
    monkeypatch.setattr(sys, "argv", ["pywrkr", "-n", "3", "-c", "1", *flags, url])
    with contextlib.suppress(SystemExit):
        main()


def test_main_v3_prints_one_status_line_per_request(monkeypatch, capsys, server):
    _run_main(monkeypatch, server, "-v", "3")
    err = capsys.readouterr().err
    assert err.count("[v3]") == 3
    assert "[v4]" not in err
    # Only the per-request lines: no banner, worker or merge lines from pywrkr.
    assert [ln for ln in err.splitlines() if ln.strip() and "[v3]" not in ln] == []


def test_main_v0_prints_no_request_lines(monkeypatch, capsys, server):
    _run_main(monkeypatch, server, "-v", "0")
    err = capsys.readouterr().err
    assert "[v3]" not in err and "[v4]" not in err


def test_main_v4_prints_method_url_status_size_latency(monkeypatch, capsys, server):
    _run_main(monkeypatch, server, "-v", "4")
    lines = [ln for ln in capsys.readouterr().err.splitlines() if "[v4]" in ln]
    assert len(lines) == 3
    assert f"GET {server} -> 200 (2B," in lines[0]
    assert lines[0].startswith("DEBUG [pywrkr.requests] [v4]")


def test_second_main_call_resets_the_level(monkeypatch, capsys, server):
    _run_main(monkeypatch, server, "-v", "4")
    assert request_logger.level == logging.DEBUG
    capsys.readouterr()
    _run_main(monkeypatch, server, "-v", "0")
    assert request_logger.level == logging.NOTSET
    err = capsys.readouterr().err
    assert "[v3]" not in err and "[v4]" not in err


def test_other_pywrkr_and_third_party_loggers_stay_quiet():
    apply_verbosity_logging(4)
    assert logging.getLogger("pywrkr").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("pywrkr.workers").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("aiohttp").getEffectiveLevel() == logging.WARNING
    assert request_logger.name == REQUESTS_LOGGER_NAME
    assert request_logger.level == logging.DEBUG


def test_levels_below_three_do_not_raise_the_logger():
    for level in (0, 1, 2):
        apply_verbosity_logging(4)
        apply_verbosity_logging(level)
        assert request_logger.level == logging.NOTSET


def test_lower_verbosity_gives_the_records_back_to_the_host():
    """After -v 4, a -v 0 call must leave pywrkr.requests as a library user expects."""
    apply_verbosity_logging(4)
    apply_verbosity_logging(0)
    assert request_logger.propagate is True
    assert request_logger.level == logging.NOTSET
    assert not [h for h in request_logger.handlers if isinstance(h, _CurrentStderrHandler)]


def test_handler_added_once_and_no_duplicate_lines(capsys):
    for _ in range(3):
        apply_verbosity_logging(3)
    handlers = [h for h in request_logger.handlers if isinstance(h, _CurrentStderrHandler)]
    assert len(handlers) == 1
    assert request_logger.propagate is False
    request_logger.debug("%s %s", "[v3]", 200)
    assert capsys.readouterr().err.count("[v3] 200") == 1


def test_handler_writes_to_the_stderr_of_the_moment(monkeypatch, capsys):
    apply_verbosity_logging(3)
    swapped = io.StringIO()
    monkeypatch.setattr(sys, "stderr", swapped)
    request_logger.debug("%s %s", "[v3]", 201)
    assert swapped.getvalue() == "DEBUG [pywrkr.requests] [v3] 201\n"


def test_urls_in_v4_lines_are_redacted(capsys):
    apply_verbosity_logging(4)
    request_logger.debug("%s GET %s", "[v4]", "http://example.test/p?token=hunter2&a=b")
    err = capsys.readouterr().err
    assert "hunter2" not in err
    assert "[v4] GET http://example.test/p" in err


class TestWorkerNodeAppliesMasterVerbosity(unittest.IsolatedAsyncioTestCase):
    async def test_worker_node_logs_request_lines_at_v3(self):
        async def handler(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        target = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"
        port = _free_port()
        config = BenchmarkConfig(
            url=target, num_requests=4, connections=1, duration=None, verbosity=3, _quiet=True
        )
        ready = asyncio.Event()
        buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(buf):
                master = asyncio.create_task(
                    run_master(config, "127.0.0.1", port, expect_workers=1, ready=ready)
                )
                await ready.wait()
                code = await run_worker_node("127.0.0.1", port)
                await asyncio.wait_for(master, 30)
        finally:
            await runner.cleanup()
        self.assertEqual(code, 0)
        self.assertEqual(buf.getvalue().count("[v3]"), 4)
        self.assertEqual(request_logger.level, logging.DEBUG)
