"""Every worker interval must reach one cluster snapshot of --export-interval."""

import asyncio
import re
import time

import pytest
from aiohttp import web

from pywrkr.api import arun
from pywrkr.config import BenchmarkConfig
from pywrkr.distributed import (
    ProgressAggregator,
    WorkerProgress,
    run_master,
    run_worker_node,
)

SPIKE = 0.4  # seconds one request takes inside the spike
DURATION, INTERVAL = 4.8, 2.0


def _report(seq, requests, latency, received_at, total):
    return WorkerProgress(
        seq=seq,
        elapsed=float(seq),
        total_requests=total,
        total_errors=0,
        total_bytes=0,
        window_seconds=1.0,
        window_requests=requests,
        window_errors=0,
        window_samples=[latency] * requests,
        window_sample_count=requests,
        window_min=latency,
        window_max=latency,
        received_at=received_at,
    )


def test_two_reports_between_two_snapshots_both_count():
    aggregator = ProgressAggregator(expect_workers=1, interval=1.0)
    aggregator.record(0, _report(1, 100, 0.5, 1.0, 100))
    aggregator.record(0, _report(2, 100, 0.01, 1.9, 200))
    snapshot = aggregator.build(now=2.0, elapsed=2.0)
    assert snapshot.total_requests == 200
    assert snapshot.window_requests == 200
    assert snapshot.window_latency["max"] == 0.5
    assert snapshot.requests_per_sec == pytest.approx(100.0)


def test_control_one_report_per_snapshot():
    aggregator = ProgressAggregator(expect_workers=1, interval=1.0)
    aggregator.record(0, _report(1, 100, 0.5, 1.0, 100))
    first = aggregator.build(now=1.1, elapsed=1.1)
    aggregator.record(0, _report(2, 100, 0.01, 2.0, 200))
    second = aggregator.build(now=2.1, elapsed=2.1)
    assert [s.window_requests for s in (first, second)] == [100, 100]
    assert first.window_latency["max"] == 0.5


def test_the_rate_is_right_when_one_worker_sent_more_reports():
    aggregator = ProgressAggregator(expect_workers=3, interval=1.0)
    for index in range(3):
        aggregator.record(index, _report(1, 100, 0.01, 1.0, 100))
    aggregator.record(0, _report(2, 100, 0.01, 1.9, 200))
    snapshot = aggregator.build(now=2.0, elapsed=2.0)
    assert snapshot.window_requests == 400
    assert snapshot.requests_per_sec == pytest.approx(300.0)


def test_a_repeated_report_counts_once():
    aggregator = ProgressAggregator(expect_workers=1, interval=1.0)
    report = _report(1, 100, 0.5, 1.0, 100)
    aggregator.record(0, report)
    aggregator.record(0, report)
    assert aggregator.build(now=1.1, elapsed=1.1).window_requests == 100
    aggregator.record(0, report)
    assert aggregator.build(now=2.1, elapsed=2.1).window_requests == 0


def test_a_worker_that_reports_very_often_keeps_exact_counts_and_little_memory():
    aggregator = ProgressAggregator(expect_workers=1, interval=1.0)
    for seq in range(1, 1001):
        aggregator.record(0, _report(seq, 2, 9.0 if seq == 3 else 0.01, 1.0, 2 * seq))
    assert len(aggregator._unused[0]) <= 5
    snapshot = aggregator.build(now=1.1, elapsed=1.1)
    assert (snapshot.window_requests, snapshot.window_seconds) == (2000, pytest.approx(1000.0))
    assert (snapshot.window_latency["min"], snapshot.window_latency["max"]) == (0.01, 9.0)


def test_a_silent_worker_does_not_count_later():
    aggregator = ProgressAggregator(expect_workers=1, interval=1.0)
    aggregator.record(0, _report(1, 100, 0.5, 1.0, 100))
    assert aggregator.build(now=10.0, elapsed=10.0).window_requests == 0
    aggregator.record(0, _report(2, 5, 0.01, 11.0, 105))
    assert aggregator.build(now=11.0, elapsed=11.0).window_requests == 5


async def _start(app):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


async def _streamed_max_ms(workers):
    """Highest pywrkr_latency_max_ms of the streamed snapshots, and the run's own maximum."""
    started = []
    pushes = []

    async def target(_request):
        now = time.monotonic()
        started.append(now)
        in_spike = 2.4 <= now - started[0] < 3.4
        await asyncio.sleep(SPIKE if in_spike else 0.01)
        return web.Response(text="ok")

    async def gateway(request):
        text = await request.text()
        found = re.search(r"^pywrkr_latency_max_ms(\S*) (\S+)$", text, re.M)
        if found:
            pushes.append((found[1], float(found[2])))
        return web.Response()

    app = web.Application()
    app.router.add_get("/", target)
    app.router.add_post("/metrics/job/pywrkr", gateway)
    runner, base = await _start(app)
    try:
        options = dict(
            connections=2,
            duration=DURATION,
            export_interval=INTERVAL,
            prom_remote_write=base,
        )
        if workers == 0:
            await asyncio.wait_for(arun(base + "/", **options), 30)
        else:
            config = BenchmarkConfig(url=base + "/", _quiet=True, **options)
            probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
            port = probe.sockets[0].getsockname()[1]
            probe.close()
            await probe.wait_closed()
            ready = asyncio.Event()
            master = asyncio.create_task(
                run_master(config, "127.0.0.1", port, workers, ready=ready)
            )
            await asyncio.wait_for(ready.wait(), 5)
            nodes = [
                asyncio.create_task(run_worker_node("127.0.0.1", port)) for _ in range(workers)
            ]
            await asyncio.wait_for(master, 30)
            await asyncio.wait_for(asyncio.gather(*nodes), 30)
    finally:
        await runner.cleanup()
    streamed = [value for labels, value in pushes if "export=" in labels]
    whole_run = [value for labels, value in pushes if "export=" not in labels]
    return max(streamed), max(whole_run)


def test_control_single_run_streams_the_spike():
    streamed, whole_run = asyncio.run(_streamed_max_ms(0))
    assert whole_run >= SPIKE * 1000
    assert streamed == pytest.approx(whole_run, rel=1e-6)


def test_distributed_run_streams_the_spike():
    streamed, whole_run = asyncio.run(_streamed_max_ms(2))
    assert whole_run >= SPIKE * 1000
    # docs/observability.md: "The maximum is exact."
    assert streamed == pytest.approx(whole_run, rel=1e-3)
