"""How long a master waits for the results of its workers (#706)."""

import asyncio
import json
import logging
import socket
from unittest.mock import patch

import pytest

from pywrkr import distributed
from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.distributed import _serialize_stats, run_master
from tests.test_audit_distributed import _frame


def _run(options: dict, seconds: float, answers: bool = True):
    """Run a master with one worker that takes *seconds*, on a clock that jumps ahead.

    Returns the master's result and the server side of the worker's connection.
    """

    async def scenario():
        loop = asyncio.get_running_loop()
        real_time, jump = loop.time, 0.0
        loop.time = lambda: real_time() + jump
        port = loop.create_future()
        start = asyncio.start_server
        accepted = []

        async def on_any_port(handler, host, _port):
            async def keep(reader, writer):
                accepted.append(writer.get_extra_info("socket").dup())
                await handler(reader, writer)

            server = await start(keep, host, 0)
            port.set_result(server.sockets[0].getsockname()[1])
            return server

        config = BenchmarkConfig(url="http://127.0.0.1:9/", _quiet=True, **options)
        with patch("pywrkr.distributed.asyncio.start_server", on_any_port):
            master = asyncio.create_task(run_master(config, "127.0.0.1", 0, 1))
            reader, writer = await asyncio.open_connection("127.0.0.1", await port)
        size = int.from_bytes(await reader.readexactly(4), "big")
        assert json.loads(await reader.readexactly(size))["type"] == "config"
        await asyncio.sleep(0.05)  # the master now waits for the result
        jump = seconds
        await asyncio.sleep(0.05)
        if answers and not master.done():
            stats = WorkerStats()
            stats.total_requests = 7
            stats.rps_per_second = [1] * int(seconds)
            result = {"type": "result", "stats": _serialize_stats(stats), "duration": seconds}
            writer.write(_frame(result))
            await writer.drain()
        try:
            async with asyncio.timeout(10):
                return await master, accepted[0]
        finally:
            writer.close()

    return asyncio.run(scenario())


@pytest.mark.parametrize("options", [{"rate": 10.0}, {}], ids=["rate", "no-rate"])
def test_a_long_run_without_a_duration_keeps_its_result(options, caplog):
    result, sock = _run({"duration": None, "num_requests": 7, **options}, seconds=690)
    sock.close()
    assert result is not None, caplog.text
    merged, _ = result
    assert merged.total_requests == 7
    assert len(merged.rps_per_second) == 690
    assert "invalid duration" not in caplog.text


def test_the_message_names_the_limit(caplog):
    caplog.set_level(logging.ERROR, logger="pywrkr")
    result, sock = _run({"duration": 1}, seconds=130, answers=False)
    sock.close()
    assert result is None
    assert "Worker 0: no result within 123s" in caplog.text


def test_a_lost_host_is_noticed_by_the_system():
    _, sock = _run({"duration": None, "num_requests": 7}, seconds=1)
    with sock:
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
        if idle is not None:
            assert sock.getsockopt(socket.IPPROTO_TCP, idle) == distributed._KEEPALIVE[0]
