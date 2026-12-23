"""Snapshots export the active users and the live target rate (#730)."""

from __future__ import annotations

import asyncio
import re
import time
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr import reporting
from pywrkr.config import BenchmarkConfig
from pywrkr.distributed import (
    ProgressAggregator,
    WorkerProgress,
    _deserialize_progress,
    _serialize_snapshot,
    run_master,
    run_worker_node,
)
from pywrkr.reporting import export_to_otel, export_to_prometheus
from pywrkr.streaming import Snapshot, _current_target_rate
from pywrkr.traffic_profiles import RateLimiter, parse_traffic_profile
from pywrkr.workers import run_benchmark, run_user_simulation
from tests.collector_fixture import CollectorReceiver
from tests.test_single_baseline import free_port

_VALUE = re.compile(r"^pywrkr_(\w+?)(?:\{(.*)\})? (\S+)$", re.MULTILINE)


def _snapshot(**values) -> Snapshot:
    return Snapshot(
        elapsed=1.0,
        total_requests=10,
        total_errors=0,
        total_bytes=0,
        window_seconds=1.0,
        window_requests=10,
        window_errors=0,
        **values,
    )


def _pushes(receiver: CollectorReceiver) -> list[tuple[str, dict[str, float]]]:
    """Each push as (its export label, metric name -> value)."""
    found = []
    for request in receiver.received("/metrics/job/pywrkr", status=200):
        rows = _VALUE.findall(request.body.decode())
        label = re.search(r'export="(\w+)"', rows[0][1])
        found.append((label.group(1) if label else "", {n: float(v) for n, _, v in rows}))
    return found


async def _with_target(run):
    async def handler(request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", handler)
    async with Server(app) as server:
        return await run(str(server.make_url("/")))


def _stream(run, **options) -> list[tuple[str, dict[str, float]]]:
    with CollectorReceiver() as receiver:

        async def go(url):
            config = BenchmarkConfig(
                url=url,
                prom_remote_write=receiver.url,
                export_interval=1.0,
                _quiet=True,
                **options,
            )
            await run(config, install_signal_handlers=False)

        asyncio.run(_with_target(go))
        return _pushes(receiver)


def test_a_ramp_exports_the_moving_target():
    pushes = _stream(run_benchmark, connections=4, duration=3.0, rate=50, rate_ramp=200)
    targets = [values["target_rate"] for label, values in pushes if label == "interval"]
    assert len(targets) >= 2
    assert targets == sorted(set(targets)), "the target did not move"
    assert all(50 < target <= 200 for target in targets)
    (closing,) = [values for label, values in pushes if label == "final"]
    assert closing["target_rate"] == pytest.approx(200, abs=1)
    assert all("active_users" not in values for _, values in pushes)
    # The result of the whole run has no "now".
    (whole_run,) = [values for label, values in pushes if label == ""]
    assert "target_rate" not in whole_run


def test_a_user_run_exports_the_active_users():
    pushes = _stream(run_user_simulation, users=3, duration=2.5, think_time=0.05)
    assert [v["active_users"] for label, v in pushes if label == "interval"][0] == 3
    assert [v["active_users"] for label, v in pushes if label == "final"] == [0]
    assert all("target_rate" not in values for _, values in pushes)


def test_a_zero_is_exported_and_a_missing_value_is_not():
    with CollectorReceiver() as receiver:
        for values in ({"active_users": 0, "target_rate": 0.0}, {}):
            results = _snapshot(**values).to_results_dict()
            assert export_to_prometheus(results, receiver.url, {})
        (_, zeros), (_, missing) = _pushes(receiver)
    assert (zeros["active_users"], zeros["target_rate"]) == (0, 0)
    assert not {"active_users", "target_rate"} & missing.keys()


@pytest.mark.skipif(not reporting.OTEL_AVAILABLE, reason="opentelemetry not installed")
def test_otel_gets_both_values():
    with CollectorReceiver() as receiver:
        results = _snapshot(active_users=7, target_rate=120.5).to_results_dict()
        assert export_to_otel(results, receiver.url, {})
        body = receiver.received("/v1/metrics", status=200)[0].body
    assert b"pywrkr.active_users" in body
    assert b"pywrkr.target_rate" in body


@pytest.mark.parametrize("spec", ["sawtooth:cycles=2,min=0.1", "sine:cycles=1,min=0.1"])
def test_the_closing_snapshot_has_the_target_of_the_end_of_the_run(spec):
    limiter = RateLimiter(100, traffic_profile=parse_traffic_profile(spec), duration=10.0)
    limiter._start_time = time.monotonic() - 10.2
    expected = limiter.traffic_profile.rate_at(9.999, 10.0, 100)
    assert _current_target_rate(limiter) == pytest.approx(expected, abs=0.1)


@pytest.mark.parametrize(
    ("reports", "expected"),
    [
        ([{"target_rate": 50.0}, {"target_rate": 50.0}], 100.0),
        ([{"target_rate": 0.0}, {"target_rate": 0.0}], 0.0),
        ([{}, {}], None),
        # An older worker does not send it: a partial sum would look like a lower target.
        ([{"target_rate": 50.0}, {}], None),
        # The first worker went silent, so its share is not part of this window.
        ([{"received_at": -9.0, "target_rate": 50.0}, {"target_rate": 30.0}], 30.0),
        ([{"received_at": -9.0}, {"target_rate": 30.0}], 30.0),
    ],
)
def test_the_master_adds_up_the_shares(reports, expected):
    aggregator = ProgressAggregator(len(reports), 1.0)
    for index, report in enumerate(reports):
        values = {"received_at": 1.0, **report}
        aggregator.record(index, WorkerProgress(1, 1.0, 10, 0, 0, 1.0, 10, 0, **values))
    assert aggregator.build(now=1.0, elapsed=1.0).target_rate == expected


def test_the_target_rate_travels_to_the_master():
    sent = _serialize_snapshot(_snapshot(target_rate=62.5), seq=1)
    assert _deserialize_progress(sent, 0.0).target_rate == 62.5
    for junk in ("50", None, True, -1, float("nan"), float("inf"), 10**400, [1]):
        assert _deserialize_progress({**sent, "target_rate": junk}, 0.0).target_rate is None


def test_a_cluster_exports_the_whole_target():
    exports: list[tuple[str, dict]] = []

    def record(results, endpoint, tags, error_sink=None):
        exports.append((tags.get("export", ""), results))
        return True

    async def go(url):
        config = BenchmarkConfig(
            url=url,
            users=3,
            think_time=0.0,
            ramp_up=0.0,
            duration=3.0,
            rate=80,
            otel_endpoint="http://127.0.0.1:4318",
            export_interval=1.0,
            _quiet=True,
        )
        ready = asyncio.Event()
        port = free_port()
        master = asyncio.create_task(
            run_master(config, "127.0.0.1", port, expect_workers=2, ready=ready)
        )
        await asyncio.wait_for(ready.wait(), timeout=20)
        nodes = [asyncio.create_task(run_worker_node("127.0.0.1", port)) for _ in range(2)]
        try:
            await asyncio.wait_for(master, timeout=60)
        finally:
            for node in nodes:
                node.cancel()
            await asyncio.wait_for(asyncio.gather(*nodes, return_exceptions=True), timeout=20)

    with patch("pywrkr.reporting.export_to_otel", side_effect=record):
        asyncio.run(_with_target(go))
    streamed = [results for label, results in exports if label]
    assert max(r["target_rate"] for r in streamed) == 80
    assert max(r["active_users"] for r in streamed) == 6
