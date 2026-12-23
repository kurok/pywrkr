"""Live cluster percentiles count each worker by its requests, not its samples (#703)."""

import json
import random

import pytest

from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.distributed import (
    ProgressAggregator,
    WorkerProgress,
    _deserialize_progress,
    _serialize_snapshot,
)
from pywrkr.streaming import (
    StreamingExporter,
    _window_latency,
    pooled_window,
    window_percentiles,
)


def _report(latencies: list[float]) -> WorkerProgress:
    """What the master reads from a worker that measured *latencies* in one interval."""
    stats = WorkerStats()
    exporter = StreamingExporter(
        BenchmarkConfig(url="http://h/"), [stats], interval=1.0, keep_samples=True
    )
    exporter.enable_window_capture(stats)
    stats.window_latencies.extend(latencies)
    stats.total_requests = len(latencies)
    frame = json.dumps(_serialize_snapshot(exporter._build_snapshot(), seq=1))
    return _deserialize_progress(json.loads(frame), received_at=0.0)


def _cluster(*workers: list[float]):
    master = ProgressAggregator(expect_workers=len(workers), interval=1.0)
    for index, latencies in enumerate(workers):
        master.record(index, _report(latencies))
    return master.build(now=0.0, elapsed=1.0)


def test_a_slow_worker_with_little_traffic_does_not_set_the_p95():
    rng = random.Random(1)
    near = [rng.uniform(0.0003, 0.0006) for _ in range(40_000)]
    far = [rng.uniform(0.050, 0.052) for _ in range(300)]
    built = _cluster(near, far)
    exact, latency = window_percentiles(near + far), _window_latency(near + far)
    for name in ("p50", "p95", "p99"):
        assert built.window_percentiles[name] == pytest.approx(exact[name], rel=0.1), name
    for name in ("mean", "median", "stdev"):
        assert built.window_latency[name] == pytest.approx(latency[name], rel=0.1), name


def test_a_slow_worker_with_enough_traffic_still_shows():
    built = _cluster([0.001] * 9_000, [0.05] * 1_000)
    assert built.window_percentiles == {"p50": 0.001, "p95": 0.05, "p99": 0.05}


def test_the_extremes_are_exact_although_the_samples_are_capped():
    latencies = [0.01] * 5_000
    latencies[3], latencies[7] = 9.0, 0.001  # the even stride of 5 skips both
    report = _report(latencies)
    assert 9.0 not in report.window_samples and 0.001 not in report.window_samples
    built = _cluster(latencies, [0.02])
    assert (built.window_latency["min"], built.window_latency["max"]) == (0.001, 9.0)


def test_equal_weights_give_the_plain_values():
    rng = random.Random(2)
    a, b = ([rng.random() for _ in range(n)] for n in (37, 90))
    assert pooled_window([(a, 37), (b, 90)]) == (window_percentiles(a + b), _window_latency(a + b))


def test_a_weight_equals_repeating_the_samples():
    a, b = [0.1, 0.2, 0.3], [1.0, 2.0]
    percentiles, latency = pooled_window([(a, 30), (b, 2)])
    repeated = a * 10 + b
    assert percentiles == window_percentiles(repeated)
    assert latency["mean"] == pytest.approx(_window_latency(repeated)["mean"])


def test_nothing_measured():
    assert pooled_window([]) == pooled_window([([], 5)]) == ({}, {})


def test_a_worker_without_the_new_fields_counts_by_its_requests():
    frame = {"seq": 1, "window_requests": 1_000, "window_samples": [0.001] * 10}
    old = _deserialize_progress(frame, received_at=0.0)
    slow = _deserialize_progress({**frame, "window_requests": 10, "window_samples": [1.0] * 10}, 0)
    master = ProgressAggregator(expect_workers=2, interval=1.0)
    master.record(0, old)
    master.record(1, slow)
    assert master.build(now=0.0, elapsed=1.0).window_percentiles["p95"] == 0.001


@pytest.mark.parametrize("bad", [-1, "x", True, float("nan"), 2**60, None])
def test_bad_values_from_the_wire_are_dropped(bad):
    frame = {"seq": 1, "window_samples": [0.1], "window_sample_count": bad}
    report = _deserialize_progress({**frame, "window_min": bad, "window_max": bad}, 0.0)
    assert report.window_min is None and report.window_max is None
    master = ProgressAggregator(expect_workers=1, interval=1.0)
    master.record(0, report)
    built = master.build(now=0.0, elapsed=1.0)
    assert built.window_percentiles == {"p50": 0.1, "p95": 0.1, "p99": 0.1}
