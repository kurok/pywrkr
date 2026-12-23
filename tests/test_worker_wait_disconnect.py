"""A worker that leaves while the master waits gives its place back (#704)."""

import asyncio
import json
import logging
import socket
import struct
from unittest.mock import patch

import pytest

from pywrkr import distributed
from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.distributed import _serialize_stats, run_master
from tests.test_audit_distributed import _frame

LINGER = struct.pack("ii", 1, 0)  # close() then sends a reset


async def _master(expect: int, secret=None, wait=10.0):
    """Start a master; return its task and its port."""
    port = asyncio.get_running_loop().create_future()
    start = asyncio.start_server

    async def on_any_port(handler, host, _port):
        server = await start(handler, host, 0)
        port.set_result(server.sockets[0].getsockname()[1])
        return server

    config = BenchmarkConfig(
        url="http://127.0.0.1:9/", connections=1, num_requests=2, duration=1, _quiet=True
    )
    with patch("pywrkr.distributed.asyncio.start_server", on_any_port):
        task = asyncio.create_task(
            run_master(
                config, "127.0.0.1", 0, expect, worker_secret=secret, worker_wait_timeout=wait
            )
        )
        return task, await asyncio.wait_for(port, 5)


async def _work(port: int, requests: int) -> None:
    """A worker that takes its config and returns *requests* requests."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    size = int.from_bytes(await reader.readexactly(4), "big")
    assert json.loads(await reader.readexactly(size))["type"] == "config"
    stats = WorkerStats()
    stats.total_requests = requests
    writer.write(_frame({"type": "result", "stats": _serialize_stats(stats), "duration": 1.0}))
    await writer.drain()
    writer.close()


async def _until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("how", ["close", "reset"])
def test_a_worker_that_left_is_replaced(how, caplog):
    async def scenario():
        master, port = await _master(expect=2)
        _, gone = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.sleep(0.1)
        if how == "reset":
            sock = gone.get_extra_info("socket")
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER)
        gone.close()
        # The warning comes during the wait, not only when somebody else connects.
        await _until(lambda: "(0/2 connected)" in caplog.text)
        first = asyncio.create_task(_work(port, 3))
        await asyncio.sleep(0.2)
        assert not master.done()
        await _work(port, 4)
        await first
        merged, _ = await asyncio.wait_for(master, 10)
        assert merged.total_requests == 7

    caplog.set_level(logging.WARNING, logger="pywrkr")
    asyncio.run(scenario())
    assert "disconnected before the run started" in caplog.text
    assert "surplus" not in caplog.text


def test_a_replacement_that_connects_at_once_is_admitted(caplog):
    async def scenario():
        master, port = await _master(expect=2)
        _, gone = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.sleep(0.1)
        gone.close()
        await asyncio.gather(_work(port, 3), _work(port, 4))
        merged, _ = await asyncio.wait_for(master, 10)
        assert merged.total_requests == 7

    caplog.set_level(logging.WARNING, logger="pywrkr")
    asyncio.run(scenario())


def test_the_wait_still_ends_at_its_limit(caplog):
    async def scenario():
        master, port = await _master(expect=2, wait=1.2)
        _, gone = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.sleep(0.1)
        gone.close()
        assert await asyncio.wait_for(master, 10) is None

    asyncio.run(scenario())
    assert "timed out after 1.2s waiting for workers (0/2 connected)" in caplog.text


def test_a_worker_that_does_not_close_cannot_hold_the_master_after_the_wait(caplog):
    async def never_closed(self):
        await asyncio.Event().wait()

    async def scenario():
        master, port = await _master(expect=2, wait=0.5)
        _, idle = await asyncio.open_connection("127.0.0.1", port)
        with (
            patch.object(distributed, "_CLOSE_TIMEOUT_SECONDS", 0.1),
            patch.object(asyncio.StreamWriter, "wait_closed", never_closed),
        ):
            assert await asyncio.wait_for(master, 10) is None
        idle.close()

    asyncio.run(scenario())
    assert "waiting for workers (1/2 connected)" in caplog.text


def test_a_surplus_worker_is_rejected_after_the_handshake(caplog):
    """Three workers in the handshake at once; only two places."""

    async def scenario():
        everyone_in = asyncio.Event()
        waiting = 0
        original = distributed._recv_msg

        async def together(reader, *args, **kwargs):
            """Answer no handshake on the master's side before all three are in it."""
            nonlocal waiting
            message = await original(reader, *args, **kwargs)
            if message.get("type") == "auth":
                waiting += 1
                if waiting == 3:
                    everyone_in.set()
                await everyone_in.wait()
            return message

        with patch("pywrkr.distributed._recv_msg", together):
            master, port = await _master(expect=2, secret="s")
            workers = [
                asyncio.create_task(distributed.run_worker_node("127.0.0.1", port, "s"))
                for _ in range(3)
            ]
            done, _ = await asyncio.wait(workers, timeout=20)
            await asyncio.wait_for(master, 20)
            return sorted(w.result() for w in done)

    caplog.set_level(logging.WARNING, logger="pywrkr")
    codes = asyncio.run(scenario())
    assert codes == [0, 0, 1]
    assert caplog.text.count("Rejecting surplus worker connection") == 1
