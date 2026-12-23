"""The work of an interval snapshot does not grow with the request rate (#705)."""

import random
import statistics

import pytest

from pywrkr import streaming
from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.streaming import StreamingExporter, _window_latency, window_percentiles

CAPACITY = streaming._WINDOW_SAMPLES


def _exporter(workers: int = 3, **options) -> tuple[StreamingExporter, list[WorkerStats]]:
    all_stats = [WorkerStats() for _ in range(workers)]
    exporter = StreamingExporter(BenchmarkConfig(url="http://h/"), all_stats, 10.0, **options)
    for stats in all_stats:
        exporter.enable_window_capture(stats)
    return exporter, all_stats


def _record(all_stats: list[WorkerStats], latencies: list[float]) -> None:
    for i, latency in enumerate(latencies):
        all_stats[i % len(all_stats)].record_latency(latency)


@pytest.mark.parametrize("count", [1, 100, CAPACITY, CAPACITY * 8])
def test_a_snapshot_never_works_on_more_than_the_limit(count, monkeypatch):
    sizes = []
    for name in ("window_percentiles", "_window_latency"):
        original = getattr(streaming, name)

        def counted(samples, original=original):
            sizes.append(len(samples))
            return original(samples)

        monkeypatch.setattr(streaming, name, counted)
    exporter, all_stats = _exporter()
    _record(all_stats, [0.1] * count)
    exporter._build_snapshot()
    assert sizes == [min(count, CAPACITY)] * 2


def test_the_values_of_a_large_interval():
    rng = random.Random(3)
    latencies = [rng.expovariate(100) for _ in range(CAPACITY * 8)]
    latencies[5], latencies[60_000] = 7.5, 1e-9
    exporter, all_stats = _exporter()
    _record(all_stats, latencies)
    snapshot = exporter._build_snapshot()

    got = snapshot.window_latency
    assert (got["min"], got["max"]) == (1e-9, 7.5)
    assert got["mean"] == pytest.approx(statistics.mean(latencies))
    assert got["stdev"] == pytest.approx(statistics.stdev(latencies))
    for name, exact in window_percentiles(latencies).items():
        assert snapshot.window_percentiles[name] == pytest.approx(exact, rel=0.15), name
    assert got["median"] == pytest.approx(statistics.median(latencies), rel=0.15)


def test_a_small_interval_is_exact():
    latencies = [0.3, 0.1, 0.2, 0.7]
    exporter, all_stats = _exporter()
    _record(all_stats, latencies)
    snapshot = exporter._build_snapshot()
    assert snapshot.window_percentiles == {"p50": 0.2, "p95": 0.7, "p99": 0.7}
    assert snapshot.window_latency == pytest.approx(
        {
            "min": 0.1,
            "max": 0.7,
            "mean": statistics.mean(latencies),
            "median": statistics.median(latencies),
            "stdev": statistics.stdev(latencies),
        }
    )


def test_an_interval_starts_empty():
    exporter, all_stats = _exporter()
    _record(all_stats, [9.0] * (CAPACITY + 50))
    exporter._build_snapshot()
    _record(all_stats, [0.1, 0.2])
    second = exporter._build_snapshot()
    assert second.window_latency["max"] == 0.2
    assert second.window_sample_count == 2
    assert exporter._build_snapshot().window_latency == {}


def test_a_worker_tells_the_master_how_many_latencies_there_were():
    exporter, all_stats = _exporter(keep_samples=True)
    _record(all_stats, [0.1] * (CAPACITY * 2))
    snapshot = exporter._build_snapshot()
    assert len(snapshot.window_samples) == streaming._MAX_WIRE_SAMPLES
    assert snapshot.window_sample_count == CAPACITY * 2


def test_the_statistics_of_extreme_values():
    big = _window_latency([1.7e308, 1.7e308])
    assert big["mean"] == 1.7e308 and big["stdev"] == 0.0
    assert _window_latency([float("inf"), 0.5])["max"] == 0.5
