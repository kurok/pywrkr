"""Workers evaluate every assert_* rule of a scenario (#588)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import socket

import pytest
from aiohttp import web

from pywrkr.config import BenchmarkConfig, WorkerStats, load_scenario
from pywrkr.distributed import (
    _deserialize_scenario,
    _recv_msg,
    _send_msg,
    _serialize_scenario,
    _serialize_stats,
    run_master,
    run_worker_node,
)

RULES = {
    "assert_json": {"$.status": "ok"},
    "assert_header": {"X-Env": "prod"},
    "assert_body_regex": "healthy",
    "assert_max_latency": "1us",
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _load(tmp_path, step: dict):
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps({"steps": [{"path": "/", "think_time": 0, **step}]}))
    return load_scenario(str(path))


def _over_the_wire(scenario):
    return _deserialize_scenario(json.loads(json.dumps(_serialize_scenario(scenario))))


def _run(scenario, worker):
    """Run a master with one *worker* against a server that breaks every rule."""

    async def go():
        async def handler(request):
            return web.json_response({"status": "broken"}, headers={"X-Env": "test"})

        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        config = BenchmarkConfig(
            url=url, connections=1, duration=None, num_requests=5, scenario=scenario, think_time=0
        )
        port, ready = _free_port(), asyncio.Event()
        try:
            master = asyncio.create_task(
                run_master(config, "127.0.0.1", port, expect_workers=1, ready=ready)
            )
            await asyncio.wait_for(ready.wait(), 10)
            await asyncio.wait_for(worker(port), 20)
            return await asyncio.wait_for(master, 20)
        finally:
            await runner.cleanup()

    with contextlib.redirect_stdout(io.StringIO()):
        return asyncio.run(go())


def _older_worker(**extra):
    async def worker(port: int) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await _recv_msg(reader)
        stats = _serialize_stats(WorkerStats(total_requests=5))
        await _send_msg(writer, {"type": "result", "stats": stats, "duration": 1.0, **extra})
        await reader.read()
        writer.close()

    return worker


@pytest.mark.parametrize("key", RULES)
def test_worker_evaluates_the_rule(tmp_path, key):
    scenario = _load(tmp_path, {key: RULES[key]})
    merged, _ = _run(scenario, lambda port: run_worker_node("127.0.0.1", port))
    assert merged.total_requests == 5
    assert merged.errors == 5


def test_every_rule_survives_the_wire(tmp_path):
    step = {
        **RULES,
        "assert_status": 200,
        "assert_body_contains": "x",
        "assert_json": {"$.a": 1, "$.b": None, "$.c": True, "$.d": "*", "$.e": 1.5},
        "assert_header": {"X-Env": "prod", "X-Id": {"regex": "^[0-9]+$"}},
    }
    scenario = _load(tmp_path, step)
    assert _over_the_wire(scenario).steps[0].assertions == scenario.steps[0].assertions


def test_unquoted_yaml_date_is_refused(tmp_path):
    pytest.importorskip("yaml")
    path = tmp_path / "scenario.yaml"
    path.write_text("steps:\n  - path: /\n    assert_json: {$.day: 2026-12-22}\n")
    with pytest.raises(ValueError, match="write '2026-12-22' in quotes"):
        load_scenario(str(path))
    path.write_text("steps:\n  - path: /\n    assert_json: {$.day: '2026-12-22'}\n")
    assert load_scenario(str(path)).steps[0].assertions.json_rules[0].expected == "2026-12-22"


@pytest.mark.parametrize("key", RULES)
def test_result_of_an_older_worker_is_discarded(tmp_path, caplog, key):
    assert _run(_load(tmp_path, {key: RULES[key]}), _older_worker()) is None
    assert "did not evaluate the scenario's assertions" in caplog.text


def test_older_worker_is_accepted_without_these_rules(tmp_path):
    merged, _ = _run(_load(tmp_path, {"assert_status": 200}), _older_worker())
    assert merged.total_requests == 5
