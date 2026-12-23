"""A finished run computes each statistic once, for every output (#723)."""

from __future__ import annotations

import asyncio
import math
import random
import statistics
from unittest.mock import patch

import pytest

from pywrkr import reporting
from pywrkr.compare import metric_value
from pywrkr.config import BenchmarkConfig, LatencyBreakdown, WorkerStats
from pywrkr.reporting import LatencySummary, build_results_dict, evaluate_thresholds
from pywrkr.run_lifecycle import finish_run


def _stats() -> WorkerStats:
    stats = WorkerStats(total_requests=200, total_bytes=1000)
    rng = random.Random(7)
    for _ in range(100):
        for step in ("login", "pay"):
            value = rng.uniform(0.001, 0.2)
            stats.latencies.append(value)
            stats.step_latencies.setdefault(step, []).append(value)
            stats.step_requests[step] = stats.step_requests.get(step, 0) + 1
            stats.breakdowns.append(LatencyBreakdown(ttfb=value))
    return stats


def test_every_output_together_computes_each_statistic_once(tmp_path, capsys):
    baseline = tmp_path / "saved.json"
    config = BenchmarkConfig(
        url="http://127.0.0.1:1/",
        thresholds=[
            reporting.parse_threshold(rule)
            for rule in ("p95 < 5s", "rps > 1", "step:pay p95 < 5s", "step:login p99 < 5s")
        ],
        json_output=str(tmp_path / "out.json"),
        csv_output=str(tmp_path / "out.csv"),
        html_report=str(tmp_path / "out.html"),
        html_output=True,
        save_baseline=str(baseline),
        prom_remote_write="http://127.0.0.1:1/",
    )
    with (
        patch.object(reporting, "export_to_prometheus", return_value=True) as export,
        patch.object(reporting, "build_step_stats", wraps=reporting.build_step_stats) as steps,
        patch.object(
            reporting, "aggregate_breakdowns", wraps=reporting.aggregate_breakdowns
        ) as breakdowns,
        patch.object(
            reporting, "compute_percentiles", wraps=reporting.compute_percentiles
        ) as percentiles,
    ):
        code = asyncio.run(
            finish_run(_stats(), 2.0, 4, config, start_time=0.0, started_at=None, interrupted=False)
        )
    assert code == 0
    assert export.call_count == 1
    assert baseline.exists() and (tmp_path / "out.html").exists()
    assert "PER-STEP BREAKDOWN" in capsys.readouterr().out
    assert steps.call_count == 1
    assert breakdowns.call_count == 1
    # Once for the run and once for each step; the terminal's table is the other one.
    assert percentiles.call_count == 4


@pytest.mark.parametrize("size", [1, 2, 3, 1000])
def test_the_fast_statistics_agree_with_the_exact_ones(size):
    rng = random.Random(size)
    values = [rng.expovariate(50) for _ in range(size)]
    summary = LatencySummary(values)
    assert summary.mean == pytest.approx(statistics.mean(values), rel=1e-12)
    assert summary.stdev == pytest.approx(statistics.stdev(values) if size > 1 else 0.0, rel=1e-12)
    assert (summary.min, summary.max) == (min(values), max(values))


def test_equal_latencies_have_no_spread():
    summary = LatencySummary([0.1] * 3)
    assert (summary.mean, summary.stdev) == (0.1, 0.0)


def test_latencies_near_the_float_limit_do_not_overflow():
    summary = LatencySummary([1.7e308, 1.7e308, 1.6e308])
    assert math.isfinite(summary.mean)


@pytest.mark.parametrize("metric", ["rps", "transfer_rate"])
def test_a_rate_over_no_time_is_not_measured_live_or_in_the_file(metric):
    rule = reporting.parse_threshold(f"{metric} < 5")
    [(_, actual, passed)] = evaluate_thresholds([rule], _stats(), 0.0)
    assert (actual, passed) == (None, False)
    assert metric_value(build_results_dict(_stats(), 0.0, 1), metric) is None


def test_a_rate_of_zero_over_some_time_is_zero():
    [(_, actual, passed)] = evaluate_thresholds(
        [reporting.parse_threshold("rps < 5")], WorkerStats(), 1.0
    )
    assert (actual, passed) == (0.0, True)
