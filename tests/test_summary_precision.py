"""Summary thresholds must survive a JSON round trip without rounding (#596)."""

import json

import pytest

from pywrkr.ci import evaluate_from_results
from pywrkr.compare import average_results, compare_results, parse_fail_on, step_metric_value
from pywrkr.config import WorkerStats
from pywrkr.reporting import (
    build_results_dict,
    evaluate_thresholds,
    generate_html_report,
    parse_threshold,
)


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


@pytest.mark.parametrize(
    ("expr", "duration", "expected"),
    [("duration <= 2s", 2.0004, 2.0004), ("transfer_rate <= 0.33", 3.0, 1 / 3)],
    ids=["duration", "transfer-rate"],
)
def test_live_and_saved_thresholds_reject_values_just_over_the_limit(
    expr: str, duration: float, expected: float
) -> None:
    stats = WorkerStats(total_requests=1, total_bytes=1)
    gate = parse_threshold(expr)
    _, actual, passed = evaluate_thresholds([gate], stats, duration)[0]
    results = json.loads(json.dumps(build_results_dict(stats, duration, 1)))
    saved = evaluate_from_results(results, [gate])[0]

    assert (actual, passed) == (expected, False)
    assert (saved.actual, saved.passed) == (expected, False)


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


@pytest.mark.parametrize("runs", [1, 3])
def test_equal_step_error_rate_is_no_regression_against_a_rounded_file(runs: int) -> None:
    def results(rate: float) -> dict:
        return {"step_stats": {"a": {"count": 300, "errors": 100, "error_rate": rate}}}

    rule = parse_fail_on("step:a.error_rate > +0%")
    for stored in (33.33333333, 100 * 100 / 300):  # 6.0.0, and full precision
        baseline = average_results([results(stored)] * runs)
        report = compare_results(baseline, results(100 * 100 / 300), [rule])
        assert not report.regressed
    worse = {"step_stats": {"a": {"count": 300, "errors": 101, "error_rate": 101 * 100 / 300}}}
    assert compare_results(average_results([results(33.33333333)] * runs), worse, [rule]).regressed


def test_step_error_rate_without_counts_is_read_as_stored() -> None:
    assert step_metric_value({"step_stats": {"a": {"error_rate": 5.0}}}, "a", "error_rate") == 5.0


def test_simple_html_table_rounds_for_display() -> None:
    stats = WorkerStats(total_requests=3, latencies=[0.1, 0.2, 0.2])
    assert "<td>0.166667</td>" in generate_html_report(stats, 7.0, 1)
