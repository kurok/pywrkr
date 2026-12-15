"""A threshold on a metric the run never produced must fail (#213).

`_get_metric_value` used to substitute 0.0 for anything it could not find, so
`p95 < 500ms` -- the common shape of a CI gate -- passed on a run that recorded
no latency at all. A gate that is silent and a gate that is satisfied must not
look the same.
"""

from __future__ import annotations

import io
import unittest

from pywrkr.api import build_result
from pywrkr.ci import evaluate_from_results
from pywrkr.config import AutofindConfig, BenchmarkConfig, WorkerStats
from pywrkr.reporting import (
    build_results_dict,
    evaluate_thresholds,
    format_threshold_actual,
    parse_threshold,
    print_threshold_results,
)
from pywrkr.workers import _extract_step_result, _step_passed

#: Every metric --threshold accepts, and whether it survives an empty run.
LATENCY_METRICS = ("p50", "p75", "p90", "p95", "p99", "avg_latency", "max_latency", "min_latency")


def stats_with(latencies=(), errors=0, total=0, **kwargs) -> WorkerStats:
    stats = WorkerStats(total_requests=total, errors=errors, **kwargs)
    for value in latencies:
        stats.latencies.append(value)
    return stats


def verdict(expr: str, stats: WorkerStats, duration: float = 10.0):
    return evaluate_thresholds([parse_threshold(expr)], stats, duration)[0]


class TestUnmeasuredMetricsFail(unittest.TestCase):
    def test_a_latency_threshold_fails_when_nothing_was_measured(self):
        for metric in LATENCY_METRICS:
            with self.subTest(metric=metric):
                _, actual, passed = verdict(f"{metric} < 500ms", stats_with())
                self.assertIsNone(actual)
                self.assertFalse(passed)

    def test_it_fails_even_when_requests_were_attempted(self):
        """Every request can error before a latency lands; p95 still does not exist."""
        stats = stats_with(latencies=[], errors=100, total=100)
        _, actual, passed = verdict("p95 < 500ms", stats)
        self.assertIsNone(actual)
        self.assertFalse(passed)

    def test_error_rate_over_no_requests_is_undefined_not_zero(self):
        _, actual, passed = verdict("error_rate < 1%", stats_with(total=0))
        self.assertIsNone(actual)
        self.assertFalse(passed)

    def test_rps_over_zero_duration_is_undefined(self):
        _, actual, passed = verdict("rps > 10", stats_with(total=100), duration=0.0)
        self.assertIsNone(actual)
        self.assertFalse(passed)

    def test_the_greater_than_direction_also_reports_not_measured(self):
        """It failed before too, but by luck of the operator rather than on purpose."""
        _, actual, passed = verdict("p99 > 1s", stats_with())
        self.assertIsNone(actual)
        self.assertFalse(passed)

    def test_tail_percentiles_need_enough_samples(self):
        for metric, minimum in (("p99.9", 1000), ("p99.99", 10000)):
            with self.subTest(metric=metric):
                _, actual, passed = verdict(f"{metric} < 500ms", stats_with([0.1] * 100))
                self.assertIsNone(actual)
                self.assertFalse(passed)
                _, actual, passed = verdict(f"{metric} < 500ms", stats_with([0.1] * (minimum - 1)))
                self.assertIsNone(actual)
                _, actual, passed = verdict(f"{metric} < 500ms", stats_with([0.1] * minimum))
                self.assertAlmostEqual(actual, 0.1)
                self.assertTrue(passed)

    def test_an_unknown_metric_cannot_pass(self):
        threshold = parse_threshold("p95 < 500ms")
        object.__setattr__(threshold, "metric", "nonexistent") if hasattr(
            threshold, "__setattr__"
        ) else None
        threshold.metric = "nonexistent"
        _, actual, passed = evaluate_thresholds([threshold], stats_with(latencies=[0.1]), 10.0)[0]
        self.assertIsNone(actual)
        self.assertFalse(passed)


class TestGenuineZerosStillPass(unittest.TestCase):
    """The fix must not turn every zero into a failure."""

    def test_a_clean_run_still_passes_an_error_rate_gate(self):
        _, actual, passed = verdict("error_rate < 1%", stats_with(latencies=[0.1], total=100))
        self.assertEqual(actual, 0.0)
        self.assertTrue(passed)

    def test_a_measured_latency_still_passes(self):
        _, actual, passed = verdict("p95 < 500ms", stats_with(latencies=[0.1] * 10, total=10))
        self.assertAlmostEqual(actual, 0.1)
        self.assertTrue(passed)

    def test_a_real_breach_still_fails(self):
        _, actual, passed = verdict("p95 < 50ms", stats_with(latencies=[0.4] * 10, total=10))
        self.assertAlmostEqual(actual, 0.4)
        self.assertFalse(passed)

    def test_a_latency_of_exactly_zero_is_a_measurement(self):
        """0.0 from a real sample is data; 0.0 from nothing is not."""
        _, actual, passed = verdict("p95 < 1ms", stats_with(latencies=[0.0], total=1))
        self.assertEqual(actual, 0.0)
        self.assertTrue(passed)


class TestOutput(unittest.TestCase):
    def test_the_table_says_not_measured_rather_than_a_number(self):
        results = evaluate_thresholds([parse_threshold("p95 < 500ms")], stats_with(), 10.0)
        buf = io.StringIO()
        print_threshold_results(results, file=buf)
        text = buf.getvalue()
        self.assertIn("not measured", text)
        self.assertIn("FAIL", text)
        self.assertNotIn("0.00ms", text)
        self.assertIn("SOME FAILED", text)

    def test_measured_values_still_render_in_their_own_units(self):
        self.assertEqual(format_threshold_actual("p95", 0.1234), "123.40ms")
        self.assertEqual(format_threshold_actual("error_rate", 1.5), "1.50%")
        self.assertEqual(format_threshold_actual("rps", 1234.5), "1234.50")

    def test_none_renders_as_not_measured_for_every_metric_kind(self):
        for metric in ("p95", "error_rate", "rps", "avg_latency"):
            with self.subTest(metric=metric):
                self.assertEqual(format_threshold_actual(metric, None), "not measured")


class TestExitCodeContract(unittest.TestCase):
    def test_the_result_reports_the_breach_and_the_exit_code(self):
        config = BenchmarkConfig(url="http://x/", thresholds=[parse_threshold("p95 < 500ms")])
        result = build_result(stats_with(), config, duration=10.0, connections=1)
        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, 2)
        self.assertIsNone(result.thresholds[0].actual)
        self.assertFalse(result.thresholds[0].measured)

    def test_a_measured_pass_is_unchanged(self):
        config = BenchmarkConfig(url="http://x/", thresholds=[parse_threshold("p95 < 500ms")])
        result = build_result(
            stats_with(latencies=[0.05] * 10, total=10), config, duration=10.0, connections=1
        )
        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.thresholds[0].measured)


class TestBothPathsAgree(unittest.TestCase):
    """The live gate and the results-file gate must not diverge again.

    `pywrkr.ci.evaluate_from_results` already refused to pass an unmeasured
    metric; `reporting.evaluate_thresholds` did not. That divergence is the bug.
    """

    def check(self, expr: str, stats: WorkerStats, duration: float):
        config = BenchmarkConfig(url="http://x/")
        live = evaluate_thresholds([parse_threshold(expr)], stats, duration)[0]
        from_file = evaluate_from_results(
            build_results_dict(stats, duration, 1, config), [parse_threshold(expr)]
        )[0]
        return live, from_file

    def test_they_agree_on_an_empty_run(self):
        for expr in ("p95 < 500ms", "error_rate < 1%", "avg_latency < 1s", "max_latency < 1s"):
            with self.subTest(expr=expr):
                live, from_file = self.check(expr, stats_with(), 10.0)
                self.assertEqual(live[2], from_file.passed, expr)
                self.assertFalse(live[2], expr)

    def test_they_agree_on_a_measured_run(self):
        stats = stats_with(latencies=[0.05] * 20, errors=1, total=20)
        for expr in ("p95 < 500ms", "error_rate < 10%", "rps > 1"):
            with self.subTest(expr=expr):
                live, from_file = self.check(expr, stats, 10.0)
                self.assertEqual(live[2], from_file.passed, expr)
                self.assertTrue(live[2], expr)

    def test_they_agree_on_the_shared_vocabulary_on_an_empty_run(self):
        for expr in (
            "median_latency < 1s",
            "stdev_latency < 1s",
            "total_requests < 5",
            "total_errors < 5",
            "total_errors == 0",
            "total_bytes < 5",
            "transfer_rate > 1",
            "duration < 100s",
            "duration > 1s",
        ):
            with self.subTest(expr=expr):
                live, from_file = self.check(expr, stats_with(), 10.0)
                self.assertEqual(live[1], from_file.actual, expr)
                self.assertEqual(live[2], from_file.passed, expr)

    def test_they_agree_on_the_shared_vocabulary_on_a_measured_run(self):
        stats = stats_with(
            latencies=[0.05, 0.1, 0.15, 0.2, 0.25] * 4, errors=2, total=20, total_bytes=51200
        )
        for expr in (
            "median_latency < 1s",
            "median_latency > 1s",
            "stdev_latency < 1s",
            "stdev_latency > 1s",
            "total_requests == 20",
            "total_requests > 20",
            "total_errors == 2",
            "total_errors < 2",
            "total_bytes == 51200",
            "total_bytes < 100",
            "transfer_rate > 1000",
            "transfer_rate < 1000",
            "duration < 100s",
            "duration > 100s",
            "mean_latency < 1s",
            "p50_latency < 1s",
            "requests_per_sec > 1",
        ):
            with self.subTest(expr=expr):
                live, from_file = self.check(expr, stats, 10.0)
                self.assertIsNotNone(live[1], expr)
                self.assertAlmostEqual(live[1], from_file.actual, places=4, msg=expr)
                self.assertEqual(live[2], from_file.passed, expr)

    def test_new_metrics_agree_where_rounding_matters(self):
        stats = stats_with(
            latencies=[0.0123457, 0.0345679, 0.0567891], errors=7, total=25, total_bytes=1000
        )
        duration = 2.0004
        for metric in (
            "median_latency",
            "stdev_latency",
            "total_requests",
            "total_errors",
            "total_bytes",
            "transfer_rate",
            "duration",
        ):
            live, from_file = self.check(f"{metric} >= 0", stats, duration)
            self.assertEqual(live[1], from_file.actual, metric)
        for expr in ("duration <= 2s", "duration >= 2s", "transfer_rate >= 499.9"):
            with self.subTest(expr=expr):
                live, from_file = self.check(expr, stats, duration)
                self.assertEqual(live[2], from_file.passed, expr)

    def test_error_rate_equality_tolerates_float_ratios(self):
        for errors, total, expr in ((7, 25, "error_rate == 28%"), (11, 20, "error_rate == 55%")):
            with self.subTest(expr=expr):
                live, from_file = self.check(
                    expr, stats_with([0.1], errors=errors, total=total), 10
                )
                self.assertTrue(live[2])
                self.assertTrue(from_file.passed)
        live, _ = self.check("error_rate == 29%", stats_with([0.1], errors=7, total=25), 10)
        self.assertFalse(live[2])

    def test_a_single_sample_has_zero_stdev_on_both_paths(self):
        live, from_file = self.check("stdev_latency <= 0s", stats_with([0.1], total=1), 10.0)
        self.assertEqual(live[1], 0.0)
        self.assertEqual(from_file.actual, 0)
        self.assertTrue(live[2] and from_file.passed)

    def test_they_agree_on_tail_percentiles(self):
        for n, measured in ((100, False), (1000, True), (10000, True)):
            for expr in ("p99.9 < 500ms", "p99.99 < 500ms"):
                with self.subTest(expr=expr, n=n):
                    live, from_file = self.check(expr, stats_with([0.05] * n, total=n), 10.0)
                    self.assertEqual(live[1], from_file.actual, expr)
                    self.assertEqual(live[2], from_file.passed, expr)
                    expected = measured and (expr.startswith("p99.9 ") or n >= 10000)
                    self.assertEqual(live[2], expected, expr)

    def test_they_agree_on_a_real_breach(self):
        stats = stats_with(latencies=[0.9] * 20, errors=0, total=20)
        live, from_file = self.check("p95 < 50ms", stats, 10.0)
        self.assertEqual(live[2], from_file.passed)
        self.assertFalse(live[2])


class TestAutofindGate(unittest.TestCase):
    """--max-p95 had the same substitution: p95 of 0.0 sailed under any limit."""

    def config(self) -> AutofindConfig:
        return AutofindConfig(url="http://x/", max_p95=0.5, max_error_rate=5.0)

    def test_a_step_that_measured_nothing_is_not_sustainable(self):
        step = _extract_step_result(stats_with(), 10.0, 100, self.config())
        self.assertFalse(step.measured)
        self.assertEqual(step.latency_samples, 0)
        self.assertFalse(step.passed)

    def test_a_step_where_every_request_errored_is_not_sustainable(self):
        stats = stats_with(latencies=[], errors=500, total=500)
        step = _extract_step_result(stats, 10.0, 100, self.config())
        self.assertFalse(step.passed)

    def test_a_healthy_step_still_passes(self):
        stats = stats_with(latencies=[0.05] * 50, errors=0, total=50)
        step = _extract_step_result(stats, 10.0, 100, self.config())
        self.assertTrue(step.measured)
        self.assertEqual(step.latency_samples, 50)
        self.assertTrue(step.passed)

    def test_a_slow_step_still_fails(self):
        stats = stats_with(latencies=[0.9] * 50, errors=0, total=50)
        self.assertFalse(_extract_step_result(stats, 10.0, 100, self.config()).passed)

    def test_zero_requests_fails_even_with_latencies_somehow_present(self):
        """Defence in depth: both conditions gate the step independently."""
        from pywrkr.config import StepResult

        step = StepResult(
            users=1,
            rps=0.0,
            p50=0.01,
            p95=0.01,
            p99=0.01,
            error_rate=0.0,
            total_requests=0,
            total_errors=0,
            passed=True,
            measured=True,
            latency_samples=5,
        )
        self.assertFalse(_step_passed(step, self.config()))


if __name__ == "__main__":
    unittest.main()


class TestBothPathsAgreeOnStepThresholds(unittest.TestCase):
    """`step:<name>` used to fail closed in the results-file gate.

    `evaluate_from_results` ignored `threshold.step` and read the aggregate, so
    every per-step threshold came back actual=None, passed=False -- while the
    same expression evaluated correctly during the run. A gate that disagrees
    with itself depending on which path you reach it by is worse than one that
    is merely wrong.
    """

    def _stats(self) -> WorkerStats:
        stats = WorkerStats(total_requests=30, errors=0)
        for value in [0.05] * 20:
            stats.latencies.append(value)
        stats.step_latencies["checkout"] = [0.5] * 10
        stats.step_latencies["login"] = [0.01] * 10
        stats.step_errors["checkout"] = 0
        return stats

    def check(self, expr: str):
        stats = self._stats()
        duration = 10.0
        config = BenchmarkConfig(url="http://x/")
        live = evaluate_thresholds([parse_threshold(expr)], stats, duration)[0]
        from_file = evaluate_from_results(
            build_results_dict(stats, duration, 1, config), [parse_threshold(expr)]
        )[0]
        return live, from_file

    def test_the_two_paths_agree_on_step_metrics(self):
        for expr in (
            "step:checkout p95 < 100ms",
            "step:checkout p95 < 900ms",
            "step:login p95 < 100ms",
            "step:checkout avg_latency < 900ms",
            "step:checkout max_latency < 900ms",
            "step:checkout min_latency < 900ms",
            "step:checkout error_rate < 1%",
            "step:checkout rps > 0.5",
        ):
            with self.subTest(expr=expr):
                live, from_file = self.check(expr)
                self.assertEqual(live[1], from_file.actual, f"{expr}: actual differs")
                self.assertEqual(live[2], from_file.passed, f"{expr}: verdict differs")

    def test_the_two_paths_agree_on_step_tail_percentiles(self):
        stats = self._stats()
        stats.step_latencies["checkout"] = [0.5] * 1000
        config = BenchmarkConfig(url="http://x/")
        for expr, measured in (
            ("step:checkout p99.9 < 900ms", True),
            ("step:checkout p99.99 < 900ms", False),
            ("step:login p99.9 < 900ms", False),
        ):
            with self.subTest(expr=expr):
                live = evaluate_thresholds([parse_threshold(expr)], stats, 10.0)[0]
                from_file = evaluate_from_results(
                    build_results_dict(stats, 10.0, 1, config), [parse_threshold(expr)]
                )[0]
                self.assertEqual(live[1], from_file.actual)
                self.assertEqual(live[2], from_file.passed)
                self.assertEqual(live[2], measured)

    def test_a_step_that_never_ran_fails_in_both(self):
        live, from_file = self.check("step:nosuch p95 < 100ms")
        self.assertIsNone(live[1])
        self.assertIsNone(from_file.actual)
        self.assertFalse(live[2])
        self.assertFalse(from_file.passed)


class TestVerdictsInJson(unittest.TestCase):
    """--json records each verdict, evaluated against the gate's own numbers (#400)."""

    def config(self, *exprs: str) -> BenchmarkConfig:
        return BenchmarkConfig(
            url="http://localhost/", thresholds=[parse_threshold(e) for e in exprs]
        )

    def test_verdicts_match_the_gate_including_unmeasured(self):
        config = self.config("p95 < 500ms", "error_rate < 1%")
        stats = stats_with(latencies=[0.9] * 10, total=10)
        data = build_results_dict(stats, 10.0, 1, config, include_thresholds=True)
        gate = evaluate_thresholds(config.thresholds, stats, 10.0)
        self.assertEqual(
            [(t["expression"], t["actual"], t["passed"]) for t in data["thresholds"]],
            [(th.raw_expr, actual, passed) for th, actual, passed in gate],
        )
        first = data["thresholds"][0]
        self.assertEqual((first["metric"], first["operator"], first["value"]), ("p95", "<", 0.5))
        self.assertNotIn("step", first)
        self.assertFalse(first["passed"])

    def test_unmeasured_metric_is_null_and_failed(self):
        data = build_results_dict(
            stats_with(), 10.0, 1, self.config("p95 < 500ms"), include_thresholds=True
        )
        self.assertIsNone(data["thresholds"][0]["actual"])
        self.assertFalse(data["thresholds"][0]["passed"])

    def test_non_finite_latency_is_unmeasured_not_a_pass(self):
        for bad in (float("nan"), float("-inf")):
            with self.subTest(bad=bad):
                stats = stats_with(latencies=[bad], total=1)
                config = self.config("min_latency < 500ms")
                _, actual, passed = evaluate_thresholds(config.thresholds, stats, 10.0)[0]
                self.assertIsNone(actual)
                self.assertFalse(passed)
                entry = build_results_dict(stats, 10.0, 1, config, include_thresholds=True)[
                    "thresholds"
                ][0]
                self.assertIsNone(entry["actual"])
                self.assertFalse(entry["passed"])

    def test_dict_evaluates_only_when_asked(self):
        config = self.config("p95 < 500ms")
        stats = stats_with(latencies=[0.1] * 5, total=5)
        self.assertNotIn("thresholds", build_results_dict(stats, 10.0, 1, config))
        data = build_results_dict(stats, 10.0, 1, config, include_thresholds=True)
        self.assertTrue(data["thresholds"][0]["passed"])

    def test_json_writer_reuses_the_gates_verdicts(self):
        import json
        import os
        import tempfile
        from unittest import mock

        from pywrkr import reporting

        stats = stats_with(latencies=[0.9] * 10, total=10)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "o.json")
            config = self.config("p95 < 500ms")
            config.json_output = path
            gate = evaluate_thresholds(config.thresholds, stats, 10.0)
            with mock.patch.object(
                reporting, "evaluate_thresholds", side_effect=AssertionError("re-evaluated")
            ):
                reporting.print_results(
                    stats, 10.0, 1, 0.0, config, file=io.StringIO(), threshold_results=gate
                )
            with open(path) as f:
                self.assertFalse(json.load(f)["thresholds"][0]["passed"])

    def test_key_absent_without_thresholds(self):
        data = build_results_dict(stats_with(total=1), 10.0, 1, BenchmarkConfig(url="http://x/"))
        self.assertNotIn("thresholds", data)

    def test_api_result_agrees_with_its_dict(self):
        config = self.config("p95 < 500ms", "rps > 1")
        result = build_result(stats_with(latencies=[0.1] * 50, total=50), config, 10.0)
        recorded = result.to_dict()["thresholds"]
        self.assertEqual(
            [(r["expression"], r["metric"], r["actual"], r["passed"]) for r in recorded],
            [(v.expression, v.metric, v.actual, v.passed) for v in result.thresholds],
        )

    def test_heading_names_the_target(self):
        results = evaluate_thresholds([parse_threshold("p95 < 500ms")], stats_with(), 10.0)
        buf = io.StringIO()
        print_threshold_results(results, file=buf, target="GET http://h/p?k=REDACTED")
        self.assertIn("SLO Threshold Results (GET http://h/p?k=REDACTED):", buf.getvalue())
        buf = io.StringIO()
        print_threshold_results(results, file=buf)
        self.assertIn("  SLO Threshold Results:\n", buf.getvalue())
