"""Exact nearest ranks around decimal percentile boundaries (#595)."""

import pytest

from pywrkr.config import WorkerStats
from pywrkr.reporting import compute_percentiles, evaluate_thresholds, parse_threshold


@pytest.mark.parametrize(
    ("count", "rank"),
    [(1000, 999), (1001, 1000), (1999, 1998), (2000, 1998), (2001, 1999)],
)
def test_p999_nearest_rank(count: int, rank: int) -> None:
    latencies = [float(i) for i in range(1, count + 1)]
    assert dict(compute_percentiles(latencies))[99.9] == rank


def test_p999_gate_excludes_one_slow_request_in_a_thousand() -> None:
    stats = WorkerStats(total_requests=1000)
    stats.latencies.extend([0.001] * 999 + [10.0])
    gate = parse_threshold("p99.9 < 1s")
    assert evaluate_thresholds([gate], stats, 10.0) == [(gate, 0.001, True)]
