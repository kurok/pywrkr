"""Strict and inclusive gates at decimal boundaries (#597)."""

import math

import pytest

from pywrkr.ci import evaluate_from_results
from pywrkr.compare import compare_results, parse_fail_on
from pywrkr.config import WorkerStats
from pywrkr.reporting import evaluate_thresholds, parse_threshold


@pytest.mark.parametrize(
    ("before", "limit", "expr"),
    [
        (0.30, 0.33, "p95 > +10%"),
        (0.30, 0.27, "p95 < -10%"),
        (0.15, 0.20, "p95 > +50ms"),
        (0.20, 0.15, "p95 < -50ms"),
        (0.1, 0.1041, "p95 > +4.1ms"),
        (0.1041, 0.1, "p95 < -4.1ms"),
        (0.1, 0.1000019, "p95 > +1.9us"),
        (0.1000019, 0.1, "p95 < -1.9us"),
    ],
)
@pytest.mark.parametrize("direction", [-1, 0, 1])
def test_strict_regression_boundary(before: float, limit: float, expr: str, direction: int) -> None:
    after = math.nextafter(limit, direction) if direction else limit
    report = compare_results(
        {"percentiles": {"p95": before}},
        {"percentiles": {"p95": after}},
        [parse_fail_on(expr)],
    )
    breach = direction == (1 if ">" in expr else -1)
    assert report.exit_code == (3 if breach else 0)


@pytest.mark.parametrize(
    ("operator", "allowed"),
    [("<", {-1}), ("<=", {-1, 0}), ("==", {0}), (">=", {0, 1}), (">", {1})],
)
@pytest.mark.parametrize("direction", [-1, 0, 1])
def test_error_rate_boundary_live_and_summary(
    operator: str, allowed: set[int], direction: int
) -> None:
    # The neighboring rates differ by 1e-10 percentage points.
    total, errors = (10**12, 7 * 10**10 + direction) if direction else (100, 7)
    gate = parse_threshold(f"error_rate {operator} 7%")
    stats = WorkerStats(total_requests=total, errors=errors)
    _, actual, passed = evaluate_thresholds([gate], stats, 1)[0]
    saved = evaluate_from_results({"total_requests": total, "total_errors": errors}, [gate])[0]
    assert actual == saved.actual == errors * 100 / total
    assert passed == saved.passed == (direction in allowed)


@pytest.mark.parametrize(("amount", "limit"), [("4.1ms", 0.0041), ("1.9us", 0.0000019)])
@pytest.mark.parametrize("direction", [-1, 0, 1])
def test_fractional_latency_boundary_live_and_summary(
    amount: str, limit: float, direction: int
) -> None:
    sample = math.nextafter(limit, direction) if direction else limit
    gates = [parse_threshold(f"p95 {op} {amount}") for op in ("<=", ">")]
    stats = WorkerStats(total_requests=1, latencies=[sample])
    expected = [direction <= 0, direction > 0]
    assert [passed for _, _, passed in evaluate_thresholds(gates, stats, 1)] == expected
    saved = evaluate_from_results({"percentiles": {"p95": sample}}, gates)
    assert [outcome.passed for outcome in saved] == expected
