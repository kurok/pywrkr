"""Live step thresholds, a results file and ``compare --fail-on`` must agree (#410, #411).

A ``step:`` threshold used to be computed twice: ``_get_step_metric_value`` read
the live samples and ``compare.step_metric_value`` read the written
``step_stats`` block. They differed on p75/p90 (never written to the file, #410)
and on rps and error_rate (a failed HTTP request was counted once as a sample
and again as an error, #411). No formula over samples and errors is right,
because a WebSocket failure, a header-injection error and a template error have
an error and no sample, so each step now counts its attempts. The block is built
in one place (``step_block``) and the live path reads that block.
"""

from __future__ import annotations

import copy
import io
import json
import math
import os
import tempfile
import unittest
from unittest.mock import patch

import pytest

from pywrkr import distributed
from pywrkr.ci import evaluate_from_results
from pywrkr.compare import (
    compare_results,
    metric_value,
    parse_fail_on,
    step_metric_value,
)
from pywrkr.config import _MAX_STEP_NAMES, BenchmarkConfig, WorkerStats, merge_stats
from pywrkr.main import _build_summary_parser, _run_summary
from pywrkr.reporting import (
    _STEP_THRESHOLD_NAMES,
    build_results_dict,
    build_step_stats,
    evaluate_thresholds,
    parse_threshold,
    print_step_table,
    step_block,
)
from pywrkr.workers import _record_step_error, _record_step_request

DURATION = 10.0

#: Threshold metric -> the step_stats field --fail-on addresses it by.
FAIL_ON_FIELD = {
    "avg_latency": "mean",
    "max_latency": "max",
    "min_latency": "min",
    "rps": "requests_per_sec",
}

#: One boundary value per metric, so each is checked with `<` and `<=`.
BOUNDARY = {
    "rps": "2",
    "error_rate": "50%",
}


def add_step(stats: WorkerStats, name: str, samples, errors: int, attempts: int) -> None:
    stats.step_latencies[name].extend(samples)
    stats.step_errors[name] += errors
    stats.step_requests[name] += attempts


def make_stats() -> WorkerStats:
    stats = WorkerStats()
    # clean: 10 attempts, none failed.
    add_step(stats, "clean", [0.01 * i for i in range(1, 11)], 0, 10)
    # http_errors: 12 attempts, 3 answered with an error. Each has a sample.
    add_step(stats, "http_errors", [0.02 * i for i in range(1, 13)], 3, 12)
    # ws_failed: 4 handshakes failed, so there is no sample at all.
    add_step(stats, "ws_failed", [], 4, 4)
    # header_injection: 5 attempts rejected before any request left.
    add_step(stats, "header_injection", [], 5, 5)
    # template_error: 2 attempts that never rendered.
    add_step(stats, "template_error", [], 2, 2)
    # boundary: exactly 250ms, 2 req/s and 50% errors.
    add_step(stats, "boundary", [0.25] * 20, 10, 20)
    # inf: one non-finite sample among finite ones.
    add_step(stats, "inf", [0.1, 0.2, float("inf"), 0.3], 0, 4)
    # tail: enough samples for p99.9.
    add_step(stats, "tail", [0.001 * (i % 50 + 1) for i in range(1000)], 0, 1000)
    return stats


STEPS = ("clean", "http_errors", "ws_failed", "header_injection", "template_error",
         "boundary", "inf", "tail", "absent")  # fmt: skip


def expressions(step: str, metric: str) -> list[str]:
    if metric == "error_rate":
        values = ["50%"]
    elif metric == "rps":
        values = [BOUNDARY["rps"]]
    else:
        values = ["250ms"]
    return [f"step:{step} {metric} {op} {value}" for value in values for op in ("<", "<=")]


def run_summary(results: dict, *argv: str) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "r.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(results, handle)
        args = _build_summary_parser().parse_args([path, *argv])
        with patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", io.StringIO()):
            try:
                _run_summary(args)
            except SystemExit as exc:
                return int(exc.code or 0)
    return 0


@pytest.mark.parametrize("metric", _STEP_THRESHOLD_NAMES)
@pytest.mark.parametrize("step", STEPS)
def test_live_file_and_compare_agree(step: str, metric: str) -> None:
    stats = make_stats()
    config = BenchmarkConfig(url="http://x/")
    results = json.loads(json.dumps(build_results_dict(stats, DURATION, 1, config)))
    field = FAIL_ON_FIELD.get(metric, metric)

    for expr in expressions(step, metric):
        th = parse_threshold(expr)
        _, live_actual, live_passed = evaluate_thresholds([th], stats, DURATION)[0]
        outcome = evaluate_from_results(results, [th])[0]
        assert outcome.actual == live_actual, expr
        assert outcome.passed == live_passed, expr
        # The `pywrkr summary` exit code: 0 passes, 2 is a breached threshold.
        assert run_summary(results, "--threshold", expr) == (0 if live_passed else 2), expr

    # compare reads the same number. The baseline is the same file with that field
    # halved, so a measured non-zero value regresses and an unmeasured one is
    # "not evaluated".
    baseline = copy.deepcopy(results)
    block = (baseline.get("step_stats") or {}).get(step)
    if block and isinstance(block.get(field), (int, float)):
        block[field] = block[field] / 2
    rule = parse_fail_on(f"step:{step}.{field} > +1%")
    report = compare_results(baseline, results, [rule])
    live_value = evaluate_thresholds([parse_threshold(expressions(step, metric)[0])], stats,
                                     DURATION)[0][1]  # fmt: skip
    verdict = report.verdicts[0]
    assert verdict.delta.current == live_value
    assert verdict.evaluated == (live_value is not None)
    if live_value:
        assert verdict.regressed


def test_http_errors_are_not_counted_twice() -> None:
    """3 failed of 3 is 100%, not 50% (#411)."""
    stats = WorkerStats()
    add_step(stats, "read", [0.01, 0.02, 0.03], 3, 3)
    block = build_step_stats(stats, 10.0)["read"]
    assert block["count"] == 3
    assert block["error_rate"] == 100.0
    assert block["requests_per_sec"] == 0.3
    th = parse_threshold("step:read error_rate < 60%")
    assert evaluate_thresholds([th], stats, 10.0)[0][2] is False


def test_rps_with_errors_matches_requests_per_sec() -> None:
    """12 attempts, 2 failed, over 10s is 1.2 req/s on both paths (#411)."""
    stats = WorkerStats()
    add_step(stats, "a", [0.01] * 12, 2, 12)
    th = parse_threshold("step:a rps <= 1")
    results = json.loads(json.dumps(build_results_dict(stats, 10.0, 1, BenchmarkConfig(url="x"))))
    assert evaluate_thresholds([th], stats, 10.0)[0][1] == 1.2
    assert evaluate_from_results(results, [th])[0].actual == 1.2
    assert results["step_stats"]["a"]["requests_per_sec"] == 1.2


def test_p75_and_p90_are_written_and_measured_from_the_file() -> None:
    """#410: they used to be live-only."""
    stats = WorkerStats()
    add_step(stats, "login", [0.01 * i for i in range(1, 101)], 0, 100)
    block = build_step_stats(stats, 10.0)["login"]
    assert block["p75"] == 0.75
    assert block["p90"] == 0.9
    results = {"step_stats": {"login": block}}
    assert step_metric_value(results, "login", "p75") == 0.75
    assert metric_value(results, "step:login.p90") == 0.9


def test_a_step_with_no_samples_has_no_latency_fields() -> None:
    stats = make_stats()
    block = build_step_stats(stats, DURATION)["header_injection"]
    assert block == {
        "count": 5,
        "errors": 5,
        "requests_per_sec": 0.5,
        "error_rate": 100.0,
    }
    for metric in ("p50", "p75", "p99", "avg_latency", "min_latency"):
        th = parse_threshold(f"step:header_injection {metric} < 1s")
        assert evaluate_thresholds([th], stats, DURATION)[0][1:] == (None, False)
    th = parse_threshold("step:header_injection error_rate >= 100%")
    assert evaluate_thresholds([th], stats, DURATION)[0][1:] == (100.0, True)


def test_a_step_with_inf_samples_uses_the_finite_ones_only() -> None:
    block = build_step_stats(make_stats(), DURATION)["inf"]
    assert block["count"] == 4
    assert block["max"] == 0.3
    assert all(math.isfinite(v) for v in block.values())


def test_step_block_boundary_value_passes_le_and_fails_lt() -> None:
    stats = make_stats()
    th_lt = parse_threshold("step:boundary p95 < 250ms")
    th_le = parse_threshold("step:boundary p95 <= 250ms")
    assert evaluate_thresholds([th_lt], stats, DURATION)[0][2] is False
    assert evaluate_thresholds([th_le], stats, DURATION)[0][2] is True


def test_step_block_is_the_only_source_of_the_numbers() -> None:
    stats = make_stats()
    for name, block in build_step_stats(stats, DURATION).items():
        expected = step_block(
            stats.step_latencies[name],
            stats.step_errors[name],
            max(stats.step_requests[name], len(stats.step_latencies[name])),
            DURATION,
        )
        assert block == expected


def test_print_step_table_shows_a_dash_for_a_step_without_latency() -> None:
    out = io.StringIO()
    print_step_table(build_step_stats(make_stats(), DURATION), file=out)
    line = next(ln for ln in out.getvalue().splitlines() if "ws_failed" in ln)
    assert "-" in line.split("ws_failed", 1)[1]


def test_html_report_handles_a_step_without_latency() -> None:
    from pywrkr.reporting import generate_html_report

    html = generate_html_report(make_stats(), DURATION, 1)
    assert "ws_failed" in html


class TestStepRequestsPlumbing(unittest.TestCase):
    def test_recorded_alongside_errors_and_capped(self):
        stats = WorkerStats()
        _record_step_request(stats, "a")
        _record_step_error(stats, "a")
        self.assertEqual(stats.step_requests["a"], 1)
        for i in range(_MAX_STEP_NAMES + 5):
            _record_step_request(stats, f"s{i}")
        self.assertLessEqual(len(stats.step_requests), _MAX_STEP_NAMES + 1)
        self.assertIn("[other steps]", stats.step_requests)

    def test_merge_adds_attempts_per_step(self):
        a, b = WorkerStats(), WorkerStats()
        add_step(a, "x", [0.1], 0, 1)
        add_step(b, "x", [], 2, 2)
        add_step(b, "y", [0.2], 0, 1)
        merged = merge_stats([a, b])
        self.assertEqual(dict(merged.step_requests), {"x": 3, "y": 1})
        block = build_step_stats(merged, 1.0)["x"]
        self.assertEqual((block["count"], block["errors"]), (3, 2))
        self.assertAlmostEqual(block["error_rate"], 2 / 3 * 100, places=3)

    def test_wire_round_trip(self):
        stats = make_stats()
        back = distributed._deserialize_stats(
            json.loads(json.dumps(distributed._serialize_stats(stats)))
        )
        self.assertEqual(dict(back.step_requests), dict(stats.step_requests))
        self.assertEqual(build_step_stats(back, DURATION), build_step_stats(stats, DURATION))

    def test_an_old_worker_payload_without_step_requests_still_loads(self):
        payload = json.loads(json.dumps(distributed._serialize_stats(make_stats())))
        del payload["step_requests"]
        back = distributed._deserialize_stats(payload)
        # Filled per step from that worker's own samples and errors.
        self.assertEqual(back.step_requests["ws_failed"], 4)
        self.assertEqual(back.step_requests["clean"], 10)
        blocks = build_step_stats(back, DURATION)
        # Falls back to the larger of samples and errors for each step.
        self.assertEqual(blocks["clean"]["count"], 10)
        self.assertEqual(blocks["http_errors"]["count"], 12)
        self.assertEqual(blocks["ws_failed"]["count"], 4)

    def test_a_malformed_step_requests_is_rejected(self):
        payload = json.loads(json.dumps(distributed._serialize_stats(make_stats())))
        payload["step_requests"] = [1]
        with self.assertRaises(ValueError):
            distributed._deserialize_stats(payload)


class TestMixedWorkers(unittest.TestCase):
    def _payload(self, stats):
        return json.loads(json.dumps(distributed._serialize_stats(stats)))

    def _old(self, stats):
        payload = self._payload(stats)
        del payload["step_requests"]
        return distributed._deserialize_stats(payload)

    def test_old_worker_with_samples_plus_new_worker_with_ws_failures(self):
        new = WorkerStats()
        add_step(new, "s", [0.1] * 50, 50, 100)
        old = WorkerStats()
        add_step(old, "s", [0.1] * 100, 0, 0)
        merged = merge_stats([new, self._old(old)])
        self.assertEqual(build_step_stats(merged, 10.0)["s"]["count"], 200)

    def test_old_worker_with_only_errors_plus_new_worker(self):
        new = WorkerStats()
        add_step(new, "s", [0.1] * 100, 0, 100)
        old = WorkerStats()
        add_step(old, "s", [], 30, 0)
        merged = merge_stats([new, self._old(old)])
        self.assertEqual(build_step_stats(merged, 10.0)["s"]["count"], 130)


def test_small_error_rate_is_not_rounded_to_zero() -> None:
    stats = WorkerStats()
    add_step(stats, "big", [0.01], 4, 10_000_000)
    block = build_step_stats(stats, 10.0)["big"]
    assert block["error_rate"] > 0
    th = parse_threshold("step:big error_rate == 0")
    results = {"step_stats": {"big": block}}
    assert evaluate_thresholds([th], stats, 10.0)[0][2] is False
    assert evaluate_from_results(results, [th])[0].passed is False


def test_old_file_error_rate_fallback_is_capped_at_100() -> None:
    # 1 ws success and 3 ws failures in a file without error_rate.
    results = {"step_stats": {"w": {"count": 1, "errors": 3}}}
    assert step_metric_value(results, "w", "error_rate") == 100.0


def test_fail_on_error_rate_uses_the_old_file_fallback() -> None:
    old = {"step_stats": {"s": {"count": 10, "errors": 2}}}
    new = {"step_stats": {"s": {"count": 10, "errors": 4, "error_rate": 40.0}}}
    assert metric_value(old, "step:s.error_rate") == 20.0
    report = compare_results(old, new, [parse_fail_on("step:s.error_rate > +10%")])
    assert report.verdicts[0].evaluated
    assert report.verdicts[0].regressed
