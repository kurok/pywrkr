import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr import Config
from pywrkr import traffic_profiles as tp
from pywrkr.config import WorkerStats, merge_stats
from pywrkr.distributed import (
    _deserialize_config,
    _serialize_config,
    _shard_config_load,
    run_master,
    run_worker_node,
)
from tests.helpers import free_port


class TestClusterSlots(IsolatedAsyncioTestCase):
    async def cluster(self, count, delay=0, **kwargs):
        arrivals = []

        async def handle(request):
            arrivals.append(asyncio.get_running_loop().time())
            if delay:
                await asyncio.sleep(delay)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handle)
        port = free_port()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "cluster.json"
            async with Server(app) as server:
                config = Config(
                    url=str(server.make_url("/")), connections=1, json_output=str(output), **kwargs
                )
                ready = asyncio.Event()
                master = asyncio.create_task(
                    run_master(config, "127.0.0.1", port, count, ready=ready)
                )
                await asyncio.wait_for(ready.wait(), timeout=5)
                workers = [run_worker_node("127.0.0.1", port) for _ in range(count)]
                result, *_ = await asyncio.wait_for(asyncio.gather(master, *workers), timeout=10)
            return arrivals, result[1], json.loads(output.read_text())

    async def test_one_slot_for_four_workers(self):
        arrivals, code, _ = await self.cluster(4, duration=1, rate=1)
        self.assertEqual(len(arrivals), 1)
        self.assertEqual(code, 0)

    async def test_one_slow_cluster_slot_can_outlast_the_collection_budget(self):
        arrivals, code, report = await self.cluster(
            2, duration=None, num_requests=1, rate=0.0005, fail_on_rate=95
        )
        self.assertEqual(len(arrivals), 1)
        self.assertEqual(code, 0)
        self.assertEqual(report["rate_verdict"]["window_sec"], 2000.0)

    async def test_uneven_budget_uses_five_cluster_intervals(self):
        arrivals, code, report = await self.cluster(
            2, duration=None, num_requests=5, rate=10, fail_on_rate=95
        )
        self.assertEqual(len(arrivals), 5)
        self.assertEqual(report["rate_verdict"]["window_sec"], 0.5)
        self.assertEqual(report["rate_achieved"], 10)
        self.assertEqual(code, 0)

    async def test_single_request_worker_keeps_the_rate_floor(self):
        # At 10 cluster rps, each worker paces at 0.2s; 0.05s has headroom,
        # while 0.6s must miss the 95% floor.
        for delay, code, passed in ((0.6, 1, False), (0.05, 0, True)):
            with self.subTest(delay=delay):
                arrivals, got, report = await self.cluster(
                    2, delay, duration=None, num_requests=3, rate=10, fail_on_rate=95
                )
                self.assertEqual(len(arrivals), 3)
                self.assertEqual(report["rate_verdict"]["passed"], passed)
                self.assertEqual(report["rate_verdict"]["floor_failed"], not passed)
                self.assertEqual(got, code)

    async def test_worker_without_a_request_keeps_the_rate_floor(self):
        _, code, report = await self.cluster(
            3, 0.2, duration=None, num_requests=2, rate=100, fail_on_rate=95
        )
        self.assertTrue(report["rate_verdict"]["passed"])
        self.assertEqual(code, 0)


def releases(monkeypatch, rate, nodes, index, **options):
    """Release times of one node's limiter on a clock that only its waits move."""
    clock = [0.0]
    monkeypatch.setattr(tp, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    if options.get("end_rate"):
        options["end_rate"] /= nodes
    limiter = tp.RateLimiter(rate / nodes, duration=4.0, shard=(index, nodes), **options)

    async def sleep(delay, stop_event):
        clock[0] += delay
        return True

    limiter._sleep = sleep

    async def run():
        times = []
        while await limiter.acquire(3.95):  # no slot falls exactly on this deadline
            times.append(clock[0])
        return times

    return asyncio.run(run()), limiter.send_span()


@pytest.mark.parametrize("nodes", [2, 3, 7])
@pytest.mark.parametrize(
    "options",
    [
        {},
        {"end_rate": 40.0, "ramp_duration": 4.0},
        {"traffic_profile": tp.parse_traffic_profile("square")},
        {"traffic_profile": tp.parse_traffic_profile("sawtooth")},
        {"traffic_profile": tp.parse_traffic_profile("sine")},
    ],
    ids=["flat", "ramp", "square", "sawtooth", "sine"],
)
def test_nodes_together_release_the_schedule_of_one_run(monkeypatch, nodes, options):
    single, single_span = releases(monkeypatch, 10.0, 1, 0, **options)
    shards = [releases(monkeypatch, 10.0, nodes, i, **options) for i in range(nodes)]
    together = sorted(t for times, _ in shards for t in times)
    assert together == pytest.approx(single, abs=1e-3)
    if options.keys() <= {"end_rate", "ramp_duration"}:  # -n needs a window without -d
        assert max(span for _, span in shards) == pytest.approx(single_span, rel=0.02)


def test_shard_travels_to_the_node_and_defaults_for_an_older_master():
    data = _serialize_config(Config(url="http://127.0.0.1/", rate=4.0))
    assert _deserialize_config(_shard_config_load(data, 2, 4)).rate_shard == (2, 4)
    assert _deserialize_config(_shard_config_load(data, 0, 1)).rate_shard == (0, 1)
    del data["rate_shard"]
    assert _deserialize_config(data).rate_shard == (0, 1)


@pytest.mark.parametrize("shard", [[1, 1], [-1, 2], [0, 0], [0], [True, 2], ["0", 2], 3])
def test_malformed_shard_is_refused(shard):
    data = _serialize_config(Config(url="http://127.0.0.1/", rate=4.0))
    with pytest.raises(ValueError, match="rate_shard"):
        _deserialize_config({**data, "rate_shard": shard})


def test_node_that_reports_no_span_leaves_the_cluster_unknown():
    def node(requests, span):
        return WorkerStats(total_requests=requests, rate_span=span)

    assert merge_stats([node(2, 0.3), node(1, None)]).rate_span is None
    assert merge_stats([node(2, 0.3), node(0, None)]).rate_span == 0.3
