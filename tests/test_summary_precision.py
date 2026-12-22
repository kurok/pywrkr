"""Summary thresholds must survive a JSON round trip without rounding (#596)."""

import json

import pytest

from pywrkr.ci import evaluate_from_results
from pywrkr.config import WorkerStats
from pywrkr.reporting import build_results_dict, evaluate_thresholds, parse_threshold


@pytest.mark.parametrize("prefix", ["", "step:read "])
@pytest.mark.parametrize(
    "expr",
    [
        "rps >= 10",
        "p95 <= 300ms",
        "avg_latency <= 300ms",
        "min_latency <= 300ms",
        "max_latency <= 300ms",
    ],
)
def test_summary_keeps_precision_without_prerecorded_thresholds(prefix: str, expr: str) -> None:
    stats = WorkerStats(total_requests=100, latencies=[0.3000001] * 100)
    stats.step_latencies["read"].extend(stats.latencies)
    results = json.loads(json.dumps(build_results_dict(stats, 10.001, 1)))
    gate = parse_threshold(prefix + expr)
    _, actual, passed = evaluate_thresholds([gate], stats, 10.001)[0]
    saved = evaluate_from_results(results, [gate])[0]
    assert passed is saved.passed is False
    assert saved.actual == actual


@pytest.mark.parametrize("prefix", ["", "step:read "])
def test_summary_preserves_small_nonzero_error_rate(prefix: str) -> None:
    stats = WorkerStats(total_requests=10**11, errors=1)
    stats.step_requests["read"] = stats.total_requests
    stats.step_errors["read"] = 1
    results = json.loads(json.dumps(build_results_dict(stats, 10.001, 1)))
    gate = parse_threshold(prefix + "error_rate <= 0%")
    _, actual, passed = evaluate_thresholds([gate], stats, 10.001)[0]
    saved = evaluate_from_results(results, [gate])[0]
    assert passed is saved.passed is False
    assert saved.actual == actual


def test_summary_accepts_legacy_rounded_fields() -> None:
    results = {
        "requests_per_sec": 10.0,
        "percentiles": {"p95": 0.3},
        "step_stats": {"read": {"count": 100, "errors": 1, "p95": 0.3}},
    }
    gates = ["rps >= 10", "p95 <= 300ms", "step:read p95 <= 300ms", "step:read error_rate <= 1%"]
    assert all(
        result.passed for result in evaluate_from_results(results, map(parse_threshold, gates))
    )
