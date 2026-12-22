"""A merged report counts the virtual users of every worker that reported (#660)."""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr.config import BenchmarkConfig
from pywrkr.distributed import _recv_msg, run_master, run_worker_node


async def _leave_after_the_config(port: int) -> None:
    """A worker that accepts its configuration and then disappears."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    await _recv_msg(reader)
    writer.close()


def _cluster(output, *, workers: int, lost: int = 0, **options) -> tuple[int, dict]:
    """Run a cluster at two requests per second; return exit code and JSON."""

    async def go():
        async def handle(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handle)
        async with Server(app) as server:
            config = BenchmarkConfig(
                url=str(server.make_url("/")),
                duration=1,
                rate=2,
                json_output=str(output),
                **options,
            )
            ready = asyncio.Event()
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            master = asyncio.create_task(
                run_master(config, "127.0.0.1", port, workers + lost, ready=ready)
            )
            await asyncio.wait_for(ready.wait(), timeout=5)
            nodes = [run_worker_node("127.0.0.1", port) for _ in range(workers)]
            nodes += [_leave_after_the_config(port) for _ in range(lost)]
            result, *_ = await asyncio.wait_for(asyncio.gather(master, *nodes), timeout=20)
            return result[1]

    code = asyncio.run(go())
    return code, json.loads(output.read_text())


def test_users_are_summed_and_the_pool_is_separate(tmp_path, capsys):
    code, report = _cluster(tmp_path / "two.json", workers=2, users=1, connections=3)
    assert code == 0
    assert report["connections"] == 2
    config = report["config"]
    assert (config["users"], config["connections"], config["pool_size"]) == (2, 2, 6)
    out = capsys.readouterr().out
    assert "Virtual Users:     2\n" in out
    assert "2 virtual users, 1" in out
    assert f"Avg Reqs/User:     {report['total_requests'] / 2:,.1f}\n" in out


def test_a_partial_cluster_counts_only_the_workers_that_reported(tmp_path):
    code, report = _cluster(
        tmp_path / "partial.json", workers=2, lost=1, users=2, connections=3, allow_partial=True
    )
    assert code == 0
    assert report["tags"]["workers_reported"] == "2"
    assert report["connections"] == 4
    assert (report["config"]["users"], report["config"]["pool_size"]) == (4, 6)


def test_connection_mode_still_reports_the_sum_of_the_pools(tmp_path):
    _, report = _cluster(tmp_path / "plain.json", workers=2, connections=3)
    assert report["connections"] == report["config"]["connections"] == 6
    assert report["config"]["users"] is None
    assert "pool_size" not in report["config"]


@pytest.mark.parametrize(("users", "code"), [(2, 0), (1, 1)], ids=["same load", "half the users"])
def test_strict_config_sees_the_number_of_users(tmp_path, users, code):
    one, two = tmp_path / "one.json", tmp_path / "two.json"
    _, base = _cluster(one, workers=1, users=users, connections=6)
    _, current = _cluster(two, workers=2, users=1, connections=3)
    # Same target for both files: each server had its own port.
    for path, report in ((one, base), (two, current)):
        report["config"].update(url="http://target/", url_host="target")
        path.write_text(json.dumps(report))
    command = [sys.executable, "-m", "pywrkr", "compare", str(one), str(two)]
    done = subprocess.run(
        [*command, "--strict-config", "--format", "json"], capture_output=True, text=True
    )
    assert done.returncode == code, done.stdout + done.stderr
    warnings = json.loads(done.stdout)["config_warnings"]
    assert any("users" in warning for warning in warnings) is bool(code)
