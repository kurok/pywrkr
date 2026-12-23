"""Past the cap on step names, an attempt still has one name in every step map (#674)."""

from __future__ import annotations

import asyncio
import json

from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr.config import (
    _MAX_STEP_NAMES,
    _OTHER_STEPS,
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    WorkerStats,
    merge_stats,
)
from pywrkr.distributed import _deserialize_stats, _serialize_stats
from pywrkr.reporting import build_step_stats, evaluate_thresholds, parse_threshold
from pywrkr.workers import (
    _record_step_error,
    _record_step_latency,
    _record_step_request,
    run_benchmark,
)


def _attempt(stats: WorkerStats, name: str, failed: bool = False) -> None:
    stats.total_requests += 1
    _record_step_request(stats, name)
    if failed:
        stats.errors += 1
        _record_step_error(stats, name)
    _record_step_latency(stats, name, 0.01)


def _names(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{i}" for i in range(count)]


def _check_totals(stats: WorkerStats) -> dict:
    """The report rows, after checking that they add up to the totals of the run."""
    rows = build_step_stats(stats, 1.0)
    assert sum(row["count"] for row in rows.values()) == stats.total_requests
    assert sum(row["errors"] for row in rows.values()) == stats.errors
    assert len(rows) <= _MAX_STEP_NAMES + 1
    for name in rows:
        assert stats.step_latencies[name].total_seen == stats.step_requests[name]
    return rows


def test_a_run_with_one_step_too_many():
    async def go():
        async def handle(request):
            return web.Response(status=500 if request.path == "/fail" else 200)

        app = web.Application()
        app.router.add_get("/{path:.*}", handle)
        async with Server(app) as server:
            steps = [ScenarioStep(path="/", name=name) for name in _names("ok", _MAX_STEP_NAMES)]
            steps.append(ScenarioStep(path="/fail", name="checkout"))
            config = BenchmarkConfig(
                url=str(server.make_url("/")),
                connections=1,
                duration=None,
                num_requests=len(steps),
                scenario=Scenario(steps=steps, think_time=0),
                _quiet=True,
            )
            stats, _ = await run_benchmark(config, install_signal_handlers=False)
            return stats

    stats = asyncio.run(go())
    assert (stats.total_requests, stats.errors) == (_MAX_STEP_NAMES + 1, 1)
    rows = _check_totals(stats)
    assert "checkout" not in rows
    assert (rows[_OTHER_STEPS]["count"], rows[_OTHER_STEPS]["errors"]) == (1, 1)
    # Nothing was measured under this name, so a rule on it cannot pass.
    ((_, _, passed),) = evaluate_thresholds([parse_threshold("step:checkout rps > 0")], stats, 1.0)
    assert not passed


def test_merging_nodes_keeps_every_attempt_under_one_name():
    first, second = WorkerStats(), WorkerStats()
    for name in _names("a", _MAX_STEP_NAMES - 1):
        _attempt(first, name)
    for name in _names("b", 5):
        _attempt(second, name, failed=name != "b0")
    nodes = [
        _deserialize_stats(json.loads(json.dumps(_serialize_stats(s)))) for s in (first, second)
    ]
    for order in (nodes, nodes[::-1]):
        rows = _check_totals(merge_stats(order))
        assert _OTHER_STEPS in rows
    # With the larger node first there is room for one more name.
    rows = _check_totals(merge_stats(nodes))
    assert "b0" in rows and "b1" not in rows
    assert (rows[_OTHER_STEPS]["count"], rows[_OTHER_STEPS]["errors"]) == (4, 4)


def test_the_overflow_row_of_a_node_takes_no_name():
    """A node over the cap comes first; the other one's names still have their 500 places."""
    over, other = WorkerStats(), WorkerStats()
    for name in _names("a", _MAX_STEP_NAMES + 3):
        _attempt(over, name, failed=True)
    _attempt(other, "a7")
    _attempt(other, "z", failed=True)
    merged = merge_stats([other, over, over])
    rows = _check_totals(merged)
    assert {"a7", "z", _OTHER_STEPS} <= set(rows)
    assert len(rows) == _MAX_STEP_NAMES + 1
