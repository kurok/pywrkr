#!/usr/bin/env python3
"""Tests for baseline comparison and regression detection."""

import copy
import json
import os
import tempfile
import unittest
from io import StringIO
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import pywrkr
from pywrkr.compare import (
    EXIT_REGRESSION,
    EXIT_USAGE,
    SCHEMA_VERSION,
    ResultsError,
    average_results,
    compare_results,
    config_differences,
    config_value,
    format_value,
    load_baseline,
    load_results,
    metric_value,
    parse_fail_on,
    render_report,
)
from pywrkr.exit_codes import EXIT_FAILED
from pywrkr.main import _build_compare_parser, _build_parser, _parse_and_validate_args, _run_compare

# A minimal but complete results doc, shaped exactly like --json output.
BASE = {
    "schema_version": 1,
    "duration_sec": 10.0,
    "connections": 10,
    "total_requests": 10000,
    "total_errors": 10,
    "requests_per_sec": 1000.0,
    "transfer_per_sec_bytes": 51200.0,
    "total_bytes": 512000,
    "config": {
        "mode": "duration",
        "connections": 10,
        "users": None,
        "duration": 10.0,
        "num_requests": None,
        "rate": None,
        "url_host": "api.example.com",
    },
    "latency": {"min": 0.001, "max": 0.5, "mean": 0.02, "median": 0.018, "stdev": 0.01},
    "percentiles": {"p50": 0.018, "p75": 0.025, "p90": 0.04, "p95": 0.05, "p99": 0.12},
    "step_stats": {"checkout": {"count": 100, "mean": 0.03, "median": 0.028}},
}


def variant(**overrides):
    """A deep copy of BASE with dotted-path overrides applied."""
    doc = json.loads(json.dumps(BASE))
    for path, value in overrides.items():
        node = doc
        parts = path.split(".")
        for key in parts[:-1]:
            node = node[key]
        node[parts[-1]] = value
    return doc


def write_json(doc, directory=None):
    handle = tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, dir=directory, encoding="utf-8"
    )
    json.dump(doc, handle)
    handle.close()
    return handle.name


# ---------------------------------------------------------------------------
# Expression parsing
# ---------------------------------------------------------------------------


class TestParseFailOn(unittest.TestCase):
    def test_relative_positive(self):
        rule = parse_fail_on("p95 > +10%")
        self.assertEqual(
            (rule.metric, rule.operator, rule.amount, rule.relative), ("p95", ">", 10.0, True)
        )

    def test_relative_negative(self):
        rule = parse_fail_on("rps < -5%")
        self.assertEqual(
            (rule.metric, rule.operator, rule.amount, rule.relative), ("rps", "<", -5.0, True)
        )

    def test_unsigned_is_positive(self):
        self.assertEqual(parse_fail_on("p95 > 10%").amount, 10.0)

    def test_absolute_milliseconds_become_seconds(self):
        rule = parse_fail_on("p99 > +50ms")
        self.assertFalse(rule.relative)
        self.assertAlmostEqual(rule.amount, 0.05)

    def test_absolute_microseconds(self):
        self.assertAlmostEqual(parse_fail_on("p99 > +500us").amount, 0.0005)

    def test_absolute_seconds(self):
        self.assertAlmostEqual(parse_fail_on("p99 > +1.5s").amount, 1.5)

    def test_error_rate_absolute_is_percentage_points(self):
        rule = parse_fail_on("error_rate > +0.5")
        self.assertFalse(rule.relative)
        self.assertEqual(rule.amount, 0.5)

    def test_step_metric(self):
        rule = parse_fail_on("step:checkout.mean > +20ms")
        self.assertEqual(rule.metric, "step:checkout.mean")
        self.assertAlmostEqual(rule.amount, 0.02)

    def test_step_metrics_accept_aliases_and_dotted_names(self):
        cases = (
            ("step:auth.login.avg_latency > 1ms", "step:auth.login.mean"),
            ("step:GET /a.json rps < -5%", "step:GET /a.json.requests_per_sec"),
            ("step:auth.login.p99.9 > 1ms", "step:auth.login.p99.9"),
        )
        for expr, expected in cases:
            with self.subTest(expr=expr):
                self.assertEqual(parse_fail_on(expr).metric, expected)

    def test_parse_fail_on_rejects_unknown_step_field(self):
        for expr in (
            "step:login.nonexistent > 5",
            "step:auth.login.nonexistent > 5",
            "step:login.p99.999 > 5%",
            "step:login nonexistent > 5",
            "step:login. > 5",
            "step:.p95 > 5ms",
        ):
            with self.subTest(expr=expr), self.assertRaises(ValueError):
                parse_fail_on(expr)

    def test_parse_fail_on_rejects_non_finite_amount(self):
        huge = "9" * 400
        for expr in (
            f"rps > {huge}",
            f"rps < -{huge}%",
            f"p95 > {huge}ms",
            f"step:login.p99.9 > {huge}us",
            "rps > inf",
            "rps > nan",
        ):
            with self.subTest(expr=expr), self.assertRaises(ValueError):
                parse_fail_on(expr)

    def test_alias_is_canonicalised(self):
        self.assertEqual(parse_fail_on("mean_latency > +5%").metric, "avg_latency")

    def test_whitespace_tolerated(self):
        self.assertEqual(parse_fail_on("  p95>+10%  ").metric, "p95")

    def test_describe_round_trips(self):
        self.assertEqual(parse_fail_on("p95 > +10%").describe(), "p95 > +10%")
        self.assertEqual(parse_fail_on("rps < -5%").describe(), "rps < -5%")

    def test_malformed(self):
        for expr in ("p95", "p95 >", "> +10%", "p95 = 10%", "p95 >> 10%", ""):
            with self.assertRaises(ValueError, msg=expr):
                parse_fail_on(expr)

    def test_unknown_metric(self):
        with self.assertRaises(ValueError) as ctx:
            parse_fail_on("cpu_usage > +10%")
        self.assertIn("Unknown metric", str(ctx.exception))
        for alias in ("mean_latency", "p50_latency", "requests_per_sec"):
            self.assertIn(alias, str(ctx.exception))

    def test_time_unit_on_a_non_latency_metric(self):
        with self.assertRaises(ValueError) as ctx:
            parse_fail_on("rps > +10ms")
        self.assertIn("Invalid unit", str(ctx.exception))

    def test_bare_latency_number_warns(self):
        with self.assertLogs("pywrkr.compare", level="WARNING") as logs:
            rule = parse_fail_on("p95 > +1")
        self.assertAlmostEqual(rule.amount, 1.0)
        self.assertIn("no unit", logs.output[0])


# ---------------------------------------------------------------------------
# Metric access
# ---------------------------------------------------------------------------


class TestMetricValue(unittest.TestCase):
    def test_top_level(self):
        self.assertEqual(metric_value(BASE, "rps"), 1000.0)
        self.assertEqual(metric_value(BASE, "total_requests"), 10000)

    def test_nested(self):
        self.assertEqual(metric_value(BASE, "p95"), 0.05)
        self.assertEqual(metric_value(BASE, "avg_latency"), 0.02)

    def test_derived_error_rate(self):
        self.assertAlmostEqual(metric_value(BASE, "error_rate"), 0.1)

    def test_error_rate_with_no_requests_is_undefined_not_zero(self):
        """A rate over nothing has no value. Returning 0.0 made
        `error_rate < 1%` pass on a run that never completed a request (#213).
        """
        self.assertIsNone(metric_value(variant(total_requests=0), "error_rate"))

    def test_error_rate_with_requests_and_no_errors_is_a_real_zero(self):
        self.assertEqual(
            metric_value(variant(total_requests=100, total_errors=0), "error_rate"), 0.0
        )

    def test_step_metric(self):
        self.assertEqual(metric_value(BASE, "step:checkout.mean"), 0.03)

    def test_absent_is_none_not_zero(self):
        # Treating a missing p99.9 as 0 would report a spectacular improvement.
        self.assertIsNone(metric_value(BASE, "p99.9"))
        self.assertIsNone(metric_value(BASE, "step:nope.mean"))
        self.assertIsNone(metric_value({}, "rps"))

    def test_unknown_metric_is_none(self):
        self.assertIsNone(metric_value(BASE, "not_a_metric"))


# ---------------------------------------------------------------------------
# Delta math
# ---------------------------------------------------------------------------


class TestCompareMath(unittest.TestCase):
    def _delta(self, report, metric):
        return next(d for d in report.metrics if d.metric == metric)

    def test_relative_regression_fires(self):
        report = compare_results(
            BASE, variant(**{"percentiles.p95": 0.06}), [parse_fail_on("p95 > +10%")]
        )
        delta = self._delta(report, "p95")
        self.assertAlmostEqual(delta.delta, 0.01)
        self.assertAlmostEqual(delta.delta_pct, 20.0)
        self.assertTrue(report.regressed)
        self.assertEqual(report.exit_code, EXIT_REGRESSION)

    def test_relative_improvement_does_not_fire(self):
        report = compare_results(
            BASE, variant(**{"percentiles.p95": 0.04}), [parse_fail_on("p95 > +10%")]
        )
        self.assertAlmostEqual(self._delta(report, "p95").delta_pct, -20.0)
        self.assertFalse(report.regressed)
        self.assertEqual(report.exit_code, 0)

    def test_throughput_drop_fires_on_less_than(self):
        report = compare_results(
            BASE, variant(requests_per_sec=900.0), [parse_fail_on("rps < -5%")]
        )
        self.assertAlmostEqual(self._delta(report, "rps").delta_pct, -10.0)
        self.assertTrue(report.regressed)

    def test_throughput_gain_does_not_fire(self):
        report = compare_results(
            BASE, variant(requests_per_sec=1100.0), [parse_fail_on("rps < -5%")]
        )
        self.assertFalse(report.regressed)

    def test_absolute_delta_fires(self):
        report = compare_results(
            BASE, variant(**{"percentiles.p99": 0.2}), [parse_fail_on("p99 > +50ms")]
        )
        self.assertTrue(report.regressed)

    def test_absolute_delta_within_budget(self):
        report = compare_results(
            BASE, variant(**{"percentiles.p99": 0.14}), [parse_fail_on("p99 > +50ms")]
        )
        self.assertFalse(report.regressed)

    def test_error_rate_absolute_points(self):
        # 10 -> 100 errors on 10000 requests is 0.1% -> 1.0%, a +0.9pt move.
        report = compare_results(
            BASE, variant(total_errors=100), [parse_fail_on("error_rate > +0.5")]
        )
        self.assertTrue(report.regressed)
        self.assertAlmostEqual(self._delta(report, "error_rate").delta, 0.9)

    def test_step_metric_rule(self):
        report = compare_results(
            BASE,
            variant(**{"step_stats.checkout.mean": 0.06}),
            [parse_fail_on("step:checkout.mean > +20ms")],
        )
        self.assertTrue(report.regressed)

    def test_zero_to_nonzero_fires_a_relative_rule_in_its_direction(self):
        base = variant(total_errors=0)
        report = compare_results(
            base, variant(total_errors=5), [parse_fail_on("error_rate > +10%")]
        )
        verdict = report.verdicts[0]
        self.assertTrue(verdict.evaluated)
        self.assertTrue(verdict.regressed)
        self.assertEqual(verdict.status, "fail")
        self.assertIn("+inf%", verdict.reason)

    def test_zero_to_nonzero_in_the_other_direction_passes(self):
        base = variant(total_errors=0)
        report = compare_results(
            base, variant(total_errors=5), [parse_fail_on("error_rate < -10%")]
        )
        self.assertTrue(report.verdicts[0].evaluated)
        self.assertFalse(report.regressed)

    def test_zero_to_zero_is_no_change(self):
        base = variant(total_errors=0)
        report = compare_results(base, base, [parse_fail_on("error_rate > +10%")])
        verdict = report.verdicts[0]
        self.assertTrue(verdict.evaluated)
        self.assertFalse(verdict.regressed)
        self.assertIn("+0.00%", verdict.reason)

    def test_missing_metric_fails_the_rule(self):
        report = compare_results(BASE, BASE, [parse_fail_on("p99.9 > +10%")])
        verdict = report.verdicts[0]
        self.assertTrue(report.regressed)
        self.assertEqual(report.exit_code, EXIT_REGRESSION)
        self.assertFalse(verdict.evaluated)
        self.assertEqual(verdict.status, "unknown")
        self.assertIn("not evaluated", verdict.reason)
        self.assertIn("missing from the baseline run", verdict.reason)

    def test_missing_tail_percentile_says_why(self):
        report = compare_results(BASE, BASE, [parse_fail_on("p99.99 > +10%")])
        reason = report.verdicts[0].reason
        self.assertIn("p99.99 missing from the baseline run", reason)
        self.assertIn("at least 10,000 latency samples", reason)

    def test_step_tail_percentile_is_read_and_evaluated(self):
        def doc(p999):
            d = variant()
            d["step_stats"] = {"x": {"count": 5, "mean": 0.01, "p99": 0.02, "p99.9": p999}}
            return d

        self.assertEqual(metric_value(doc(0.05), "step:x.p99.9"), 0.05)
        report = compare_results(doc(0.05), doc(0.06), [parse_fail_on("step:x.p99.9 > +10%")])
        verdict = report.verdicts[0]
        self.assertTrue(verdict.evaluated)
        self.assertTrue(verdict.regressed)

    def test_step_names_with_dots_still_split(self):
        d = variant()
        d["step_stats"] = {"GET /a.json": {"count": 5, "p95": 0.3, "p99.9": 0.4}}
        self.assertEqual(metric_value(d, "step:GET /a.json.p95"), 0.3)
        self.assertEqual(metric_value(d, "step:GET /a.json.p99.9"), 0.4)

    def test_known_steps_list_never_invents_a_step(self):
        d = variant()
        d["step_stats"] = {"x": {"count": 5, "p99": 0.02, "p99.9": 0.03}}
        report = compare_results(d, d, [parse_fail_on("step:nosuch.p95 > +10%")])
        reason = report.verdicts[0].reason
        self.assertIn("steps in that run: x)", reason)
        self.assertNotIn("x.p99", reason)

    def test_metric_missing_from_the_current_run(self):
        current = json.loads(json.dumps(BASE))
        del current["percentiles"]["p95"]
        report = compare_results(BASE, current, [parse_fail_on("p95 > +10%")])
        self.assertTrue(report.regressed)
        self.assertIn("missing from the current run", report.verdicts[0].reason)

    def test_missing_step_names_the_steps_the_run_has(self):
        current = variant()
        current["step_stats"] = {"login": {"count": 5, "mean": 0.01}}
        report = compare_results(BASE, current, [parse_fail_on("step:checkout.mean > +20ms")])
        verdict = report.verdicts[0]
        self.assertFalse(verdict.evaluated)
        self.assertIn("missing from the current run", verdict.reason)
        self.assertIn("login", verdict.reason)

    def test_existing_step_without_the_field_lists_its_fields(self):
        report = compare_results(BASE, BASE, [parse_fail_on("step:checkout.p95 > +10%")])
        reason = report.verdicts[0].reason
        self.assertFalse(report.verdicts[0].evaluated)
        self.assertIn("step checkout has no p95 field", reason)
        self.assertIn("fields: count", reason)
        self.assertNotIn("steps in that run", reason)

    def test_run_without_steps_says_none(self):
        current = variant()
        del current["step_stats"]
        report = compare_results(BASE, current, [parse_fail_on("step:checkout.mean > +20ms")])
        self.assertIn("steps in that run: none", report.verdicts[0].reason)

    def test_identical_runs_produce_zero_deltas(self):
        report = compare_results(BASE, json.loads(json.dumps(BASE)), [parse_fail_on("p95 > +0.1%")])
        self.assertFalse(report.regressed)
        for delta in report.metrics:
            if delta.delta is not None:
                self.assertEqual(delta.delta, 0)

    def test_every_metric_appears_in_the_table(self):
        report = compare_results(BASE, BASE)
        names = {d.metric for d in report.metrics}
        for expected in ("rps", "error_rate", "p50", "p95", "avg_latency", "step:checkout.mean"):
            self.assertIn(expected, names)

    def test_no_rules_never_regresses(self):
        report = compare_results(BASE, variant(**{"percentiles.p95": 10.0}))
        self.assertFalse(report.regressed)
        self.assertEqual(report.exit_code, 0)


# ---------------------------------------------------------------------------
# Loading, averaging, config comparability
# ---------------------------------------------------------------------------


class TestLoading(unittest.TestCase):
    def test_load_results(self):
        path = write_json(BASE)
        self.addCleanup(os.unlink, path)
        self.assertEqual(load_results(path)["total_requests"], 10000)

    def test_missing_file(self):
        with self.assertRaises(ResultsError) as ctx:
            load_results("/nonexistent/results.json")
        self.assertIn("not found", str(ctx.exception))

    def test_invalid_json(self):
        path = write_json(BASE)
        self.addCleanup(os.unlink, path)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{oops")
        with self.assertRaises(ResultsError) as ctx:
            load_results(path)
        self.assertIn("not valid JSON", str(ctx.exception))

    def test_not_an_object(self):
        path = write_json([1, 2, 3])
        self.addCleanup(os.unlink, path)
        with self.assertRaises(ResultsError) as ctx:
            load_results(path)
        self.assertIn("expected a JSON object", str(ctx.exception))

    def test_not_pywrkr_output(self):
        path = write_json({"hello": "world"})
        self.addCleanup(os.unlink, path)
        with self.assertRaises(ResultsError) as ctx:
            load_results(path)
        self.assertIn("does not look like pywrkr", str(ctx.exception))

    def test_newer_schema_is_refused(self):
        path = write_json(variant(schema_version=SCHEMA_VERSION + 1))
        self.addCleanup(os.unlink, path)
        with self.assertRaises(ResultsError) as ctx:
            load_results(path)
        self.assertIn("newer than this pywrkr", str(ctx.exception))

    def test_file_without_schema_version_is_read_as_current(self):
        # Backward compatibility: results written before the key existed have
        # today's shape.
        legacy = json.loads(json.dumps(BASE))
        del legacy["schema_version"]
        path = write_json(legacy)
        self.addCleanup(os.unlink, path)
        self.assertEqual(load_results(path)["total_requests"], 10000)

    def test_glob_averages_three_runs(self):
        directory = tempfile.mkdtemp()
        for rps, p95 in ((900.0, 0.04), (1000.0, 0.05), (1100.0, 0.06)):
            write_json(variant(requests_per_sec=rps, **{"percentiles.p95": p95}), directory)
        baseline, sources = load_baseline(os.path.join(directory, "*.json"))
        self.assertEqual(len(sources), 3)
        self.assertEqual(baseline["baseline_runs"], 3)
        self.assertAlmostEqual(baseline["requests_per_sec"], 1000.0)
        self.assertAlmostEqual(baseline["percentiles"]["p95"], 0.05)
        # Nested step stats are averaged too.
        self.assertAlmostEqual(baseline["step_stats"]["checkout"]["mean"], 0.03)

    def test_glob_matching_nothing(self):
        with self.assertRaises(ResultsError) as ctx:
            load_baseline(os.path.join(tempfile.mkdtemp(), "*.json"))
        self.assertIn("matched no files", str(ctx.exception))

    def test_single_file_is_not_averaged(self):
        path = write_json(BASE)
        self.addCleanup(os.unlink, path)
        baseline, sources = load_baseline(path)
        self.assertEqual(sources, [path])
        self.assertNotIn("baseline_runs", baseline)

    def test_average_of_one(self):
        self.assertEqual(average_results([BASE])["baseline_runs"], 1)

    def test_average_of_none(self):
        with self.assertRaises(ResultsError):
            average_results([])

    def test_average_keeps_non_numeric_fields(self):
        merged = average_results([BASE, variant(requests_per_sec=2000.0)])
        self.assertEqual(merged["config"]["url_host"], "api.example.com")
        self.assertAlmostEqual(merged["requests_per_sec"], 1500.0)

    def test_average_node_order_independent_with_none(self):
        runs = [{"percentiles": {"p95": p95, "p99": None}} for p95 in (None, 0, 10)]
        for ordered in (runs, runs[::-1]):
            with self.subTest(first=ordered[0]):
                merged = average_results(ordered)
                self.assertEqual(merged["percentiles"], {"p95": 5.0, "p99": None})


MULTI_URL = {
    "mode": "multi_url",
    "interrupted": False,
    "endpoint_count": 2,
    "total_requests": 20,
    "total_errors": 0,
    "export_errors": [],
    "endpoints": [dict(BASE, index=1), dict(BASE, index=2)],
}


class TestMultiUrlRefused(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.multi = write_json(MULTI_URL, self.tmp.name)
        self.single = write_json(BASE, self.tmp.name)

    def _run(self, argv):
        args = _build_compare_parser().parse_args(argv)
        err = StringIO()
        with (
            self.assertRaises(SystemExit) as ctx,
            patch("sys.stdout", StringIO()),
            patch("sys.stderr", err),
        ):
            _run_compare(args)
        return ctx.exception.code, err.getvalue()

    def test_load_results_names_the_file_and_the_workaround(self):
        with self.assertRaises(ResultsError) as ctx:
            load_results(self.multi)
        message = str(ctx.exception)
        self.assertIn(self.multi, message)
        self.assertIn("2 endpoints", message)
        self.assertIn("jq '.endpoints[0]'", message)

    def test_multi_url_as_baseline_exits_64(self):
        code, err = self._run([self.multi, self.single])
        self.assertEqual(code, 64)
        self.assertIn("--url-file result", err)

    def test_multi_url_as_current_exits_64(self):
        code, err = self._run([self.single, self.multi])
        self.assertEqual(code, 64)
        self.assertIn("--url-file result", err)

    def test_baseline_glob_including_one_is_rejected(self):
        with self.assertRaises(ResultsError) as ctx:
            load_baseline(os.path.join(self.tmp.name, "*.json"))
        self.assertIn("--url-file result", str(ctx.exception))


class TestConfigDifferences(unittest.TestCase):
    def test_identical_configs(self):
        self.assertEqual(config_differences(BASE, BASE), [])

    def test_user_count_difference_is_reported(self):
        diffs = config_differences(BASE, variant(**{"config.users": 100}))
        self.assertEqual(len(diffs), 1)
        self.assertIn("users", diffs[0])

    def test_host_difference(self):
        diffs = config_differences(BASE, variant(**{"config.url_host": "other.example.com"}))
        self.assertIn("url_host", diffs[0])

    def test_missing_snapshot_is_not_a_difference(self):
        legacy = json.loads(json.dumps(BASE))
        del legacy["config"]
        self.assertEqual(config_differences(legacy, BASE), [])

    def test_warnings_surface_in_the_report(self):
        report = compare_results(BASE, variant(**{"config.connections": 50}))
        self.assertEqual(len(report.config_warnings), 1)
        self.assertIn("connections", report.config_warnings[0])


# ---------------------------------------------------------------------------
# Rendering (golden output)
# ---------------------------------------------------------------------------


class TestRendering(unittest.TestCase):
    def _render(self, fmt, current=None, rules=("p95 > +10%",)):
        report = compare_results(
            BASE,
            current if current is not None else variant(**{"percentiles.p95": 0.06}),
            [parse_fail_on(r) for r in rules],
            ["baseline.json"],
        )
        out = StringIO()
        render_report(report, fmt, file=out)
        return out.getvalue()

    def test_table_shape(self):
        text = self._render("table")
        self.assertIn("BASELINE COMPARISON", text)
        self.assertIn("Metric", text)
        self.assertIn("Baseline: baseline.json", text)
        self.assertIn("p95", text)
        self.assertIn("50.00ms", text)
        self.assertIn("60.00ms", text)
        self.assertIn("+10.00ms", text)
        self.assertIn("+20.00%", text)
        self.assertIn("[FAIL] p95 > +10%", text)
        self.assertIn("REGRESSION: 1 of 1 rule(s) fired", text)

    def test_table_passing_run(self):
        text = self._render("table", current=json.loads(json.dumps(BASE)))
        self.assertIn("[PASS]", text)
        self.assertIn("OK: all 1 rule(s) passed", text)
        self.assertNotIn("REGRESSION", text)

    def test_table_shows_config_warning(self):
        text = self._render("table", current=variant(**{"config.users": 5}))
        self.assertIn("WARNING: config differs", text)

    def test_markdown_shape(self):
        text = self._render("markdown")
        self.assertIn("### pywrkr baseline comparison", text)
        self.assertIn("| Metric | Baseline | Current | Delta | Change |", text)
        self.assertIn("| --- | ---: | ---: | ---: | ---: |", text)
        self.assertIn("| p95 | 50.00ms | 60.00ms | +10.00ms | +20.00% |", text)
        self.assertIn("❌ `p95 > +10%`", text)
        self.assertIn("**Regression detected.**", text)

    def test_markdown_passing_run(self):
        text = self._render("markdown", current=json.loads(json.dumps(BASE)))
        self.assertIn("✅", text)
        self.assertIn("**No regression detected.**", text)

    def test_json_shape(self):
        payload = json.loads(self._render("json"))
        self.assertEqual(payload["schema_version"], SCHEMA_VERSION)
        self.assertTrue(payload["regressed"])
        self.assertEqual(payload["exit_code"], EXIT_REGRESSION)
        self.assertEqual(payload["baseline_sources"], ["baseline.json"])
        self.assertEqual(payload["baseline_runs"], 1)
        rule = payload["rules"][0]
        self.assertEqual(rule["expression"], "p95 > +10%")
        self.assertTrue(rule["regressed"])
        p95 = next(m for m in payload["metrics"] if m["metric"] == "p95")
        self.assertEqual(p95["unit"], "seconds")
        self.assertEqual(p95["baseline"], 0.05)
        self.assertEqual(p95["current"], 0.06)
        self.assertEqual(p95["delta"], 0.01)
        self.assertEqual(p95["delta_pct"], 20.0)

    def test_json_rounds_away_subtraction_noise(self):
        # 0.3 - 0.1 is 0.19999999999999998 in binary floating point.
        payload = json.loads(self._render("json", current=variant(total_errors=30)))
        error_rate = next(m for m in payload["metrics"] if m["metric"] == "error_rate")
        self.assertEqual(error_rate["delta"], 0.2)

    def test_json_is_valid_with_missing_metrics(self):
        payload = json.loads(self._render("json", rules=("p99.9 > +10%",)))
        self.assertTrue(payload["regressed"])
        self.assertEqual(payload["exit_code"], EXIT_REGRESSION)
        self.assertEqual(payload["rules"][0]["status"], "unknown")
        self.assertIn("missing", payload["rules"][0]["reason"])
        self.assertEqual(payload["schema_version"], SCHEMA_VERSION)

    def test_json_status_for_pass_and_fail(self):
        failed = json.loads(self._render("json"))
        self.assertEqual(failed["rules"][0]["status"], "fail")
        passed = json.loads(self._render("json", current=json.loads(json.dumps(BASE))))
        self.assertEqual(passed["rules"][0]["status"], "pass")

    def test_json_zero_baseline_stays_valid(self):
        report = compare_results(
            variant(total_errors=0), variant(total_errors=5), [parse_fail_on("error_rate > +10%")]
        )
        out = StringIO()
        render_report(report, "json", file=out)
        self.assertEqual(json.loads(out.getvalue())["rules"][0]["status"], "fail")

    def test_table_marks_an_unevaluated_rule(self):
        text = self._render("table", rules=("p99.9 > +10%",))
        self.assertIn("[UNKNOWN] p99.9 > +10%", text)
        self.assertIn("REGRESSION: 1 of 1 rule(s) could not be evaluated", text)
        self.assertNotIn("OK:", text)

    def test_table_counts_fired_and_unevaluated_rules(self):
        text = self._render("table", rules=("p95 > +10%", "p99.9 > +10%"))
        self.assertIn("REGRESSION: 1 of 2 rule(s) fired, 1 could not be evaluated", text)

    def test_markdown_marks_an_unevaluated_rule(self):
        text = self._render("markdown", rules=("p99.9 > +10%",))
        self.assertIn("⚠️ `p99.9 > +10%`", text)
        self.assertIn("1 rule(s) could not be evaluated", text)
        self.assertNotIn("No regression", text)


class TestFormatValue(unittest.TestCase):
    def test_seconds_scale(self):
        self.assertEqual(format_value(0.0000005, "seconds"), "0.50us")
        self.assertEqual(format_value(0.05, "seconds"), "50.00ms")
        self.assertEqual(format_value(1.5, "seconds"), "1.500s")

    def test_signed(self):
        self.assertEqual(format_value(0.01, "seconds", signed=True), "+10.00ms")
        self.assertEqual(format_value(-0.01, "seconds", signed=True), "-10.00ms")

    def test_other_units(self):
        self.assertEqual(format_value(1.5, "percent"), "1.50%")
        self.assertEqual(format_value(2048, "bytes"), "2.00KB")
        self.assertEqual(format_value(1000.0, "rate"), "1,000.00")
        self.assertEqual(format_value(7, "count"), "7")
        self.assertEqual(format_value(7.5, "count"), "7.50")

    def test_none(self):
        self.assertEqual(format_value(None, "seconds"), "-")


# ---------------------------------------------------------------------------
# `pywrkr compare` subcommand
# ---------------------------------------------------------------------------


class TestCompareSubcommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base_path = write_json(BASE, self.tmp.name)

    def _run(self, argv):
        args = _build_compare_parser().parse_args(argv)
        out, err = StringIO(), StringIO()
        with (
            self.assertRaises(SystemExit) as ctx,
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            _run_compare(args)
        return ctx.exception.code, out.getvalue(), err.getvalue()

    def test_regression_exits_3(self):
        current = write_json(variant(**{"percentiles.p95": 0.06}), self.tmp.name)
        code, out, _ = self._run([self.base_path, current, "--fail-on", "p95 > +10%"])
        self.assertEqual(code, EXIT_REGRESSION)
        self.assertIn("REGRESSION", out)

    def test_pass_exits_0(self):
        current = write_json(BASE, self.tmp.name)
        code, out, _ = self._run([self.base_path, current, "--fail-on", "p95 > +10%"])
        self.assertEqual(code, 0)
        self.assertIn("OK:", out)

    def test_step_rule_against_runs_without_steps_exits_3(self):
        bare = variant()
        del bare["step_stats"]
        base = write_json(bare, self.tmp.name)
        current = write_json(bare, self.tmp.name)
        code, out, _ = self._run([base, current, "--fail-on", "step:checkout.mean > +20ms"])
        self.assertEqual(code, EXIT_REGRESSION)
        self.assertIn("[UNKNOWN]", out)
        self.assertIn("could not be evaluated", out)
        self.assertNotIn("OK:", out)

    def test_metric_missing_from_current_exits_3(self):
        bare = variant()
        del bare["percentiles"]["p95"]
        current = write_json(bare, self.tmp.name)
        code, out, _ = self._run([self.base_path, current, "--fail-on", "p95 > +10%"])
        self.assertEqual(code, EXIT_REGRESSION)
        self.assertIn("missing from the current run", out)

    def test_a_passing_rule_does_not_hide_an_unevaluated_one(self):
        current = write_json(BASE, self.tmp.name)
        code, out, _ = self._run(
            [self.base_path, current, "--fail-on", "p95 > +10%", "--fail-on", "p99.9 > +10%"]
        )
        self.assertEqual(code, EXIT_REGRESSION)
        self.assertIn("[PASS] p95", out)
        self.assertIn("[UNKNOWN] p99.9", out)

    def test_no_rules_exits_0(self):
        current = write_json(variant(**{"percentiles.p95": 1.0}), self.tmp.name)
        code, _, _ = self._run([self.base_path, current])
        self.assertEqual(code, 0)

    def test_missing_file_exits_64(self):
        code, _, err = self._run([self.base_path, "/nonexistent.json"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("not found", err)

    def test_bad_expression_exits_64(self):
        current = write_json(BASE, self.tmp.name)
        code, _, err = self._run([self.base_path, current, "--fail-on", "nonsense"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("Invalid --fail-on", err)

    def test_config_mismatch_warns_but_passes(self):
        current = write_json(variant(**{"config.users": 100}), self.tmp.name)
        code, out, _ = self._run([self.base_path, current])
        self.assertEqual(code, 0)
        self.assertIn("WARNING: config differs", out)

    def test_strict_config_exits_1(self):
        # A verdict about the data, not a malformed command: 1, as in a live run.
        current = write_json(variant(**{"config.users": 100}), self.tmp.name)
        code, _, err = self._run([self.base_path, current, "--strict-config"])
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("--strict-config", err)

    def test_strict_config_passes_when_configs_match(self):
        current = write_json(BASE, self.tmp.name)
        code, _, _ = self._run([self.base_path, current, "--strict-config"])
        self.assertEqual(code, 0)

    def test_glob_baseline(self):
        directory = tempfile.mkdtemp()
        for rps in (900.0, 1100.0):
            write_json(variant(requests_per_sec=rps), directory)
        current = write_json(variant(requests_per_sec=1000.0), self.tmp.name)
        code, out, _ = self._run(
            [os.path.join(directory, "*.json"), current, "--fail-on", "rps < -5%"]
        )
        self.assertEqual(code, 0)
        self.assertIn("mean of 2 runs", out)

    def test_markdown_format(self):
        current = write_json(variant(**{"percentiles.p95": 0.06}), self.tmp.name)
        code, out, _ = self._run(
            [self.base_path, current, "--fail-on", "p95 > +10%", "--format", "markdown"]
        )
        self.assertEqual(code, EXIT_REGRESSION)
        self.assertIn("### pywrkr baseline comparison", out)

    def test_json_format(self):
        current = write_json(BASE, self.tmp.name)
        code, out, _ = self._run([self.base_path, current, "--format", "json"])
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(out)["regressed"])


# ---------------------------------------------------------------------------
# Main-command flags
# ---------------------------------------------------------------------------


class TestBaselineCliOptions(unittest.TestCase):
    def _parse(self, argv):
        parser = _build_parser()
        # The files these flag tests name do not exist; the up-front existence
        # check has its own tests (test_usage_exit_code.py).
        with patch("pywrkr.main._check_baseline_input"):
            return _parse_and_validate_args(parser, parser.parse_args(argv))

    def _expect_error(self, argv):
        with self.assertRaises(SystemExit), patch("sys.stderr", new_callable=StringIO) as err:
            self._parse(argv)
        return err.getvalue()

    def test_flags_reach_the_config(self):
        config, _ = self._parse(
            [
                "http://example.com",
                "--baseline",
                "base.json",
                "--fail-on",
                "p95 > +10%",
                "--save-baseline",
                "out.json",
                "--strict-config",
                "--compare-format",
                "markdown",
            ]
        )
        self.assertEqual(config.baseline, "base.json")
        self.assertEqual(config.save_baseline, "out.json")
        self.assertEqual(len(config.fail_on), 1)
        self.assertEqual(config.fail_on[0].metric, "p95")
        self.assertTrue(config.strict_config)
        self.assertEqual(config.compare_format, "markdown")

    def test_defaults(self):
        config, _ = self._parse(["http://example.com"])
        self.assertIsNone(config.baseline)
        self.assertIsNone(config.save_baseline)
        self.assertEqual(config.fail_on, [])
        self.assertFalse(config.strict_config)
        self.assertEqual(config.compare_format, "table")

    def test_fail_on_without_baseline(self):
        self.assertIn(
            "requires --baseline",
            self._expect_error(["http://example.com", "--fail-on", "p95 > +10%"]),
        )

    def test_strict_config_without_baseline(self):
        self.assertIn(
            "requires --baseline", self._expect_error(["http://example.com", "--strict-config"])
        )

    def test_bad_expression(self):
        self.assertIn(
            "Invalid --fail-on",
            self._expect_error(["http://example.com", "--baseline", "b.json", "--fail-on", "nope"]),
        )

    def test_baseline_without_rules_warns(self):
        with self.assertLogs("pywrkr.main", level="WARNING") as logs:
            self._parse(["http://example.com", "--baseline", "base.json"])
        self.assertIn("cannot fail the build", logs.output[0])


class TestResultsSchema(unittest.TestCase):
    def _results(self, **config_kwargs):
        stats = pywrkr.WorkerStats()
        stats.total_requests = 10
        stats.latencies.append(0.01)
        config = pywrkr.BenchmarkConfig(url="http://api.example.com:8080/x", **config_kwargs)
        return pywrkr.build_results_dict(stats, 1.0, 4, config)

    def test_schema_version_present(self):
        self.assertEqual(self._results()["schema_version"], SCHEMA_VERSION)

    def test_config_snapshot(self):
        snapshot = self._results(connections=4)["config"]
        self.assertEqual(snapshot["mode"], "duration")
        self.assertEqual(snapshot["connections"], 4)
        self.assertEqual(snapshot["url_host"], "api.example.com:8080")

    def test_mode_reflects_users(self):
        self.assertEqual(self._results(users=10)["config"]["mode"], "users")

    def test_mode_reflects_request_count(self):
        self.assertEqual(self._results(num_requests=100)["config"]["mode"], "requests")

    def test_mode_reflects_scenario(self):
        scenario = pywrkr.Scenario(steps=[pywrkr.ScenarioStep(path="/")])
        self.assertEqual(self._results(scenario=scenario)["config"]["mode"], "scenario:duration")

    def test_no_config_snapshot_without_config(self):
        stats = pywrkr.WorkerStats()
        stats.total_requests = 1
        self.assertNotIn("config", pywrkr.build_results_dict(stats, 1.0, 1))

    def test_results_are_comparable_with_themselves(self):
        results = self._results()
        report = compare_results(results, results, [parse_fail_on("p95 > +10%")])
        self.assertFalse(report.regressed)
        self.assertEqual(report.config_warnings, [])


# ---------------------------------------------------------------------------
# End-to-end gate against a real server
# ---------------------------------------------------------------------------


class TestBaselineGateIntegration(AioHTTPTestCase):
    """A latency shift injected between two runs must trip the gate."""

    async def get_application(self):
        self.delay = 0.0
        app = web.Application()
        app.router.add_get("/", self.handle)
        return app

    async def handle(self, request):
        if self.delay:
            import asyncio

            await asyncio.sleep(self.delay)
        return web.Response(text="ok")

    def _config(self, **kwargs):
        defaults = {"connections": 4, "duration": 1.0, "threads": 1, "timeout_sec": 5}
        return pywrkr.BenchmarkConfig(
            url=f"http://127.0.0.1:{self.server.port}/", **{**defaults, **kwargs}
        )

    def _write_fast_baseline(self, path, p95_seconds=0.001):
        """Write a baseline with a known-fast p95, built the way a real run would.

        Measuring the baseline too made this test depend on two noisy numbers
        instead of one: a contended runner could produce a baseline p95 large
        enough to swallow the injected shift, which is exactly how it flaked.
        Pinning the baseline leaves only the current run's latency to observe,
        and the injected delay dwarfs any plausible jitter.
        """
        stats = pywrkr.WorkerStats()
        for _ in range(100):
            stats.total_requests += 1
            stats.status_codes[200] += 1
            stats.latencies.append(p95_seconds)
        results = pywrkr.build_results_dict(stats, 1.0, 4, self._config())
        pywrkr.write_json_output(path, results)

    async def test_save_baseline_writes_a_comparable_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        baseline_path = os.path.join(tmp.name, "baseline.json")

        with patch("sys.stdout", new_callable=StringIO):
            _, code = await pywrkr.run_benchmark(self._config(save_baseline=baseline_path))
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(baseline_path))
        # What was written is a valid baseline for a later comparison.
        saved = load_results(baseline_path)
        self.assertEqual(saved["schema_version"], SCHEMA_VERSION)
        self.assertGreater(saved["total_requests"], 0)
        self.assertEqual(compare_results(saved, saved).config_warnings, [])

    async def test_injected_latency_trips_the_gate(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        baseline_path = os.path.join(tmp.name, "baseline.json")
        self._write_fast_baseline(baseline_path)

        # 100ms against a 1ms baseline is a ~100x shift: no amount of CI jitter
        # turns that into "within +50%".
        self.delay = 0.1
        out = StringIO()
        with patch("sys.stdout", out):
            _, code = await pywrkr.run_benchmark(
                self._config(baseline=baseline_path, fail_on=[parse_fail_on("p95 > +50%")])
            )
        self.assertEqual(code, EXIT_REGRESSION)
        self.assertIn("REGRESSION", out.getvalue())

    async def test_no_regression_passes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        baseline_path = os.path.join(tmp.name, "baseline.json")
        # A deliberately slow baseline, so the live run can only look better.
        # Comparing two measured runs would make the assertion depend on which
        # of them the runner happened to starve.
        self._write_fast_baseline(baseline_path, p95_seconds=0.5)

        out = StringIO()
        with patch("sys.stdout", out):
            _, code = await pywrkr.run_benchmark(
                self._config(baseline=baseline_path, fail_on=[parse_fail_on("p95 > +50%")])
            )
        self.assertEqual(code, 0)
        self.assertIn("OK:", out.getvalue())
        self.assertIn("OK:", out.getvalue())

    async def test_unmeasured_rule_exits_3(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        baseline_path = os.path.join(tmp.name, "baseline.json")
        self._write_fast_baseline(baseline_path)

        out = StringIO()
        with patch("sys.stdout", out):
            _, code = await pywrkr.run_benchmark(
                self._config(
                    baseline=baseline_path,
                    fail_on=[parse_fail_on("step:checkout.mean > +20ms")],
                )
            )
        self.assertEqual(code, EXIT_REGRESSION)
        self.assertIn("[UNKNOWN]", out.getvalue())
        self.assertNotIn("OK:", out.getvalue())

    async def test_baseline_vanishing_mid_run_exits_1(self):
        out = StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", new_callable=StringIO):
            _, code = await pywrkr.run_benchmark(
                self._config(
                    baseline="/nonexistent/base.json", fail_on=[parse_fail_on("p95 > +1%")]
                )
            )
        self.assertEqual(code, EXIT_FAILED)

    async def test_threshold_breach_outranks_a_regression(self):
        # Both gates fire; exit 2 wins because an absolute SLO breach is the
        # stronger statement.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        baseline_path = os.path.join(tmp.name, "baseline.json")
        self._write_fast_baseline(baseline_path)

        self.delay = 0.1
        with patch("sys.stdout", new_callable=StringIO):
            _, code = await pywrkr.run_benchmark(
                self._config(
                    baseline=baseline_path,
                    fail_on=[parse_fail_on("p95 > +1%")],
                    thresholds=[pywrkr.parse_threshold("p95 < 1ms")],
                )
            )
        self.assertEqual(code, 2)

    async def test_sub_runs_do_not_gate(self):
        # A distributed worker or an autofind step sees only part of the load;
        # gating on it (or letting several of them race to overwrite the
        # baseline file) would be meaningless. The master gates the merged result.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        baseline_path = os.path.join(tmp.name, "never-written.json")

        with patch("sys.stdout", new_callable=StringIO):
            _, code = await pywrkr.run_benchmark(
                self._config(
                    save_baseline=baseline_path,
                    baseline="/nonexistent/base.json",
                    fail_on=[parse_fail_on("p95 > +1%")],
                    _quiet=True,
                )
            )
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(baseline_path))

    async def test_strict_config_mismatch_exits_1(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        baseline_path = os.path.join(tmp.name, "baseline.json")

        with patch("sys.stdout", new_callable=StringIO):
            await pywrkr.run_benchmark(self._config(save_baseline=baseline_path))
        with patch("sys.stdout", new_callable=StringIO), patch("sys.stderr", new_callable=StringIO):
            _, code = await pywrkr.run_benchmark(
                self._config(connections=8, baseline=baseline_path, strict_config=True)
            )
        self.assertEqual(code, EXIT_FAILED)


class TestAveragedBaselineUnion(unittest.TestCase):
    """An averaged --baseline glob takes every step and metric any run recorded (#414)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _baseline_dir(self, docs):
        directory = os.path.join(self.tmp.name, "base")
        os.makedirs(directory, exist_ok=True)
        for i, doc in enumerate(docs):
            with open(os.path.join(directory, f"b{i + 1}.json"), "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
        return os.path.join(directory, "*.json")

    @staticmethod
    def _with_steps(steps, **overrides):
        doc = variant(**overrides)
        doc["step_stats"] = steps
        return doc

    def _three_runs(self):
        return [
            self._with_steps({"a": {"count": 10, "p95": 0.1}, "b": {"count": 5, "p95": 0.3}}),
            self._with_steps({"a": {"count": 20, "p95": 0.2}, "c": {"count": 8, "p95": 0.4}}),
            self._with_steps({"a": {"count": 30, "p95": 0.3}, "c": {"count": 4, "p95": 0.6}}),
        ]

    def _run_compare(self, argv):
        args = _build_compare_parser().parse_args(argv)
        out, err = StringIO(), StringIO()
        with (
            self.assertRaises(SystemExit) as ctx,
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            _run_compare(args)
        return ctx.exception.code, out.getvalue(), err.getvalue()

    def test_steps_from_later_files_survive(self):
        baseline, _ = load_baseline(self._baseline_dir(self._three_runs()))
        steps = baseline["step_stats"]
        self.assertEqual(list(steps), ["a", "b", "c"])
        self.assertEqual(baseline["baseline_runs"], 3)
        self.assertEqual(steps["a"]["baseline_runs"], 3)
        self.assertEqual(steps["b"]["baseline_runs"], 1)
        self.assertEqual(steps["c"]["baseline_runs"], 2)
        self.assertAlmostEqual(steps["c"]["p95"], 0.5)
        self.assertAlmostEqual(steps["c"]["count"], 6.0)
        self.assertAlmostEqual(steps["a"]["p95"], 0.2)

    def test_fail_on_a_step_missing_from_the_first_file_is_evaluated(self):
        pattern = self._baseline_dir(self._three_runs())
        current = write_json(
            self._with_steps({"a": {"count": 1, "p95": 0.2}, "c": {"count": 1, "p95": 0.5}}),
            self.tmp.name,
        )
        code, out, _ = self._run_compare([pattern, current, "--fail-on", "step:c.p95 > +10%"])
        self.assertEqual(code, 0)
        self.assertNotIn("UNKNOWN", out)
        self.assertIn("[PASS] step:c.p95 > +10%", out)
        self.assertIn("baseline from 2 of 3 runs", out)
        self.assertIn("c (2 of 3)", out)
        # A fully recorded step carries no per-rule note.
        code, out, _ = self._run_compare([pattern, current, "--fail-on", "step:a.p95 > +10%"])
        self.assertNotIn("baseline from", out.split("[PASS]")[-1])

    def test_partial_steps_do_not_trip_strict_config(self):
        pattern = self._baseline_dir(self._three_runs())
        current = write_json(variant(), self.tmp.name)
        code, _, _ = self._run_compare([pattern, current, "--strict-config"])
        self.assertEqual(code, 0)

    def test_note_is_in_json_and_markdown(self):
        pattern = self._baseline_dir(self._three_runs())
        current = write_json(variant(), self.tmp.name)
        _, out, _ = self._run_compare([pattern, current, "--format", "json"])
        self.assertTrue(any("c (2 of 3)" in n for n in json.loads(out)["baseline_notes"]))
        _, out, _ = self._run_compare([pattern, current, "--format", "markdown"])
        self.assertIn("c (2 of 3)", out)

    def test_nested_percentile_missing_from_first_file_survives(self):
        first = variant()
        second = variant()
        second["percentiles"]["p99.9"] = 0.9
        merged = average_results([first, second])
        self.assertAlmostEqual(merged["percentiles"]["p99.9"], 0.9)
        self.assertAlmostEqual(merged["percentiles"]["p95"], 0.05)

    def test_error_rate_is_pooled_not_averaged(self):
        steps = [
            {"a": {"count": 10, "errors": 5, "error_rate": 50.0}},
            {"a": {"count": 990, "errors": 0, "error_rate": 0.0}},
        ]
        merged = average_results([self._with_steps(s) for s in steps])
        block = merged["step_stats"]["a"]
        self.assertAlmostEqual(block["error_rate"], 0.5)  # 5 / 1000, not mean(50, 0)
        self.assertAlmostEqual(block["count"], 500.0)
        self.assertAlmostEqual(block["errors"], 2.5)
        self.assertAlmostEqual(metric_value(merged, "step:a.error_rate"), 0.5)

    def test_error_rate_is_pooled_for_files_without_it(self):
        steps = [
            {"a": {"count": 10, "errors": 5}},
            {"a": {"count": 990, "errors": 0}},
            # A step whose every attempt failed: its sample count is below errors.
            {"b": {"count": 0, "errors": 4}},
        ]
        merged = average_results([self._with_steps(s) for s in steps])
        self.assertAlmostEqual(merged["step_stats"]["a"]["error_rate"], 0.5)
        self.assertAlmostEqual(merged["step_stats"]["b"]["error_rate"], 100.0)

    def test_error_rate_absent_when_no_attempts(self):
        steps = [{"a": {"count": 0, "errors": 0}}, {"a": {"count": 0, "errors": 0}}]
        merged = average_results([self._with_steps(s) for s in steps])
        self.assertNotIn("error_rate", merged["step_stats"]["a"])
        self.assertIsNone(metric_value(merged, "step:a.error_rate"))

    def test_config_mismatch_between_baseline_files_warns(self):
        docs = [variant(), variant(), variant(**{"config.connections": 50})]
        pattern = self._baseline_dir(docs)
        baseline, paths = load_baseline(pattern)
        self.assertEqual(len(baseline["baseline_config_warnings"]), 1)
        self.assertIn("connections", baseline["baseline_config_warnings"][0])
        self.assertIn(paths[2], baseline["baseline_config_warnings"][0])
        current = write_json(variant(), self.tmp.name)
        code, out, _ = self._run_compare([pattern, current])
        self.assertEqual(code, 0)
        self.assertIn("baseline files differ in connections", out)
        code, _, err = self._run_compare([pattern, current, "--strict-config"])
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("--strict-config", err)

    def test_odd_file_first_is_named_once_per_field(self):
        docs = [variant(**{"config.connections": 20}), variant(), variant()]
        pattern = self._baseline_dir(docs)
        baseline, paths = load_baseline(pattern)
        (line,) = baseline["baseline_config_warnings"]
        self.assertEqual(
            line,
            f"baseline files differ in connections: 20 ({paths[0]}), 10 ({paths[1]}, {paths[2]})",
        )
        report = compare_results(baseline, variant())
        self.assertEqual(report.config_warnings, [line + "; current run has 10"])

    def _warnings(self, docs, current):
        baseline, _ = load_baseline(self._baseline_dir(docs))
        return compare_results(baseline, current).config_warnings

    def test_config_warnings_do_not_depend_on_file_order(self):
        for docs in (
            [variant(**{"config.connections": 10}), variant(**{"config.connections": 50})],
            [variant(**{"config.connections": 50}), variant(**{"config.connections": 10})],
        ):
            for value in (10, 50, 100):
                with self.subTest(value=value):
                    current = variant(**{"config.connections": value})
                    (line,) = self._warnings(docs, current)
                    self.assertTrue(line.startswith("baseline files differ in connections:"))
                    self.assertTrue(line.endswith(f"; current run has {value}"))
                    pattern = self._baseline_dir(docs)
                    path = write_json(current, self.tmp.name)
                    code, _, _ = self._run_compare([pattern, path, "--strict-config"])
                    self.assertEqual(code, EXIT_FAILED)

    def test_field_recorded_only_in_a_later_file_is_compared(self):
        withf = variant(**{"config.keep_alive": True})
        without = variant()
        no_config = variant()
        del no_config["config"]
        current = variant(**{"config.keep_alive": False})
        for first in (without, no_config):
            for docs in ([first, withf], [withf, first]):
                with self.subTest(first_has_config="config" in first, order=docs[0] is withf):
                    self.assertEqual(
                        self._warnings(docs, current),
                        ["keep_alive: baseline True vs current False"],
                    )
                    pattern = self._baseline_dir(docs)
                    path = write_json(current, self.tmp.name)
                    code, _, _ = self._run_compare([pattern, path, "--strict-config"])
                    self.assertEqual(code, EXIT_FAILED)

    def test_field_recorded_only_in_the_third_file_is_compared(self):
        docs = [variant(), variant(), variant(**{"config.keep_alive": True})]
        self.assertEqual(
            self._warnings(docs, variant(**{"config.keep_alive": False})),
            ["keep_alive: baseline True vs current False"],
        )

    def test_null_think_time_is_not_a_baseline_value(self):
        none_doc = variant(**{"config.think_time": None})
        four_doc = variant(**{"config.think_time": 4})
        for docs in ([none_doc, four_doc], [four_doc, none_doc]):
            with self.subTest(first_is_none=docs[0] is none_doc):
                self.assertEqual(
                    self._warnings(docs, variant(**{"config.think_time": 8})),
                    ["think_time: baseline 4 vs current 8"],
                )
                self.assertEqual(self._warnings(docs, variant(**{"config.think_time": 4})), [])
                self.assertEqual(self._warnings(docs, variant(**{"config.think_time": None})), [])

    def test_average_results_called_directly_keeps_the_warning(self):
        merged = average_results(
            [variant(**{"config.connections": 10}), variant(**{"config.connections": 50})]
        )
        self.assertEqual(
            config_differences(merged, variant(**{"config.connections": 50})),
            ["baseline files differ in connections: 10 (run 1), 50 (run 2); current run has 50"],
        )

    def test_average_does_not_mutate_its_inputs(self):
        runs = [
            variant(**{"config.connections": 50}),
            variant(**{"config.keep_alive": True}),
        ]
        before = copy.deepcopy(runs)
        average_results(runs)
        self.assertEqual(runs, before)

    def test_saved_average_keeps_its_warning(self):
        docs = [variant(**{"config.connections": 10}), variant(**{"config.connections": 50})]
        merged = average_results(docs)
        path = write_json(json.loads(json.dumps(merged)), self.tmp.name)
        saved, _ = load_baseline(path)
        current = variant(**{"config.connections": 50})
        self.assertEqual(
            compare_results(saved, current).config_warnings,
            config_differences(merged, current),
        )
        self.assertEqual(len(compare_results(saved, current).config_warnings), 1)

    def test_current_without_config_still_reports_differing_files(self):
        current = variant()
        del current["config"]
        (line,) = self._warnings(
            [variant(**{"config.connections": 10}), variant(**{"config.connections": 50})],
            current,
        )
        self.assertTrue(line.startswith("baseline files differ in connections:"))
        self.assertNotIn("current run has", line)

    def test_single_file_baseline_is_unchanged(self):
        baseline, _ = load_baseline(self._baseline_dir([variant()]))
        self.assertEqual(
            compare_results(baseline, variant(**{"config.connections": 50})).config_warnings,
            ["connections: baseline 10 vs current 50"],
        )

    def test_non_numeric_errors_do_not_crash(self):
        steps = [{"a": {"count": 10, "errors": "x"}}, {"a": {"count": 10, "errors": 5}}]
        merged = average_results([self._with_steps(s) for s in steps])
        self.assertAlmostEqual(merged["step_stats"]["a"]["error_rate"], 25.0)

    def test_stored_rate_is_weighted_by_count_without_errors(self):
        steps = [{"a": {"count": 100, "error_rate": 10.0}}, {"a": {"count": 100, "errors": 0}}]
        merged = average_results([self._with_steps(s) for s in steps])
        self.assertAlmostEqual(merged["step_stats"]["a"]["error_rate"], 5.0)

    def test_fractional_errors_are_not_truncated(self):
        steps = [{"a": {"count": 10, "errors": 0.5}}, {"a": {"count": 10, "errors": 0.5}}]
        merged = average_results([self._with_steps(s) for s in steps])
        self.assertAlmostEqual(merged["step_stats"]["a"]["error_rate"], 5.0)

    def test_stale_warnings_from_a_saved_average_are_dropped(self):
        stale = variant()
        stale["baseline_config_warnings"] = ["baseline files differ in users: 1 (x), 2 (y)"]
        stale["baseline_notes"] = ["old note"]
        merged = average_results([stale, variant()])
        self.assertNotIn("baseline_config_warnings", merged)
        self.assertNotIn("baseline_notes", merged)

    def test_matching_baseline_configs_do_not_warn(self):
        baseline, _ = load_baseline(self._baseline_dir([variant(), variant()]))
        self.assertNotIn("baseline_config_warnings", baseline)

    def test_url_file_in_glob_names_the_glob_and_the_file(self):
        pattern = self._baseline_dir([variant(), dict(MULTI_URL)])
        with self.assertRaises(ResultsError) as ctx:
            load_baseline(pattern)
        message = str(ctx.exception)
        self.assertIn(f"baseline glob '{pattern}' matched a --url-file result", message)
        self.assertIn("b2.json", message)
        self.assertIn("narrow the glob or move it out", message)

    def test_averaged_result_round_trips_through_json(self):
        merged = average_results(
            [self._with_steps(s) for s in ({"a": {"count": 1}, "b": {}}, {"a": {"count": 3}})]
        )
        path = write_json(merged, self.tmp.name)
        loaded = load_results(path)
        self.assertEqual(loaded["step_stats"]["a"]["baseline_runs"], 2)
        self.assertEqual(loaded["step_stats"]["b"]["baseline_runs"], 1)
        self.assertEqual(loaded["baseline_runs"], 2)
        # And it can serve as a baseline itself.
        report = compare_results(loaded, variant())
        self.assertEqual(report.baseline_runs, 2)
        self.assertTrue(any("b (1 of 2)" in n for n in report.baseline_notes))


# ---------------------------------------------------------------------------
# Unusable values in a results file (#434)
# ---------------------------------------------------------------------------

_TOKEN = "@@TOKEN@@"
#: What Python's json reads as a number that is not a finite float.
_NON_FINITE = ["NaN", "Infinity", "-Infinity", "1e999", "9" * 400]
#: A dummy credential; it must never appear in any output.
_SECRET = "PASSWORD"


def write_raw(doc, token, directory):
    """Write *doc* with every ``"@@TOKEN@@"`` string replaced by the raw JSON *token*."""
    handle = tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, dir=directory, encoding="utf-8"
    )
    handle.write(json.dumps(doc).replace(f'"{_TOKEN}"', token))
    handle.close()
    return handle.name


class _CompareCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_compare(self, *argv):
        args = _build_compare_parser().parse_args(list(argv))
        out, err = StringIO(), StringIO()
        with (
            self.assertRaises(SystemExit) as ctx,
            patch("sys.stdout", out),
            patch("sys.stderr", err),
        ):
            _run_compare(args)
        return ctx.exception.code, out.getvalue(), err.getvalue()

    def write(self, doc):
        return write_json(doc, self.tmp.name)


class TestNonFiniteValues(_CompareCli):
    """NaN, Infinity and out-of-range numbers are not measured, so a rule on them fails."""

    def test_baseline_p95_is_unknown_not_a_pass(self):
        current = self.write(BASE)
        for token in _NON_FINITE:
            with self.subTest(token=token[:12]):
                base = write_raw(variant(**{"percentiles.p95": _TOKEN}), token, self.tmp.name)
                code, out, _ = self.run_compare(base, current, "--fail-on", "p95 > +10%")
                self.assertEqual(code, EXIT_REGRESSION)
                self.assertIn("[UNKNOWN] p95", out)
                self.assertNotIn("[PASS]", out)

    def test_current_p95_is_unknown_not_a_pass(self):
        for token in _NON_FINITE:
            with self.subTest(token=token[:12]):
                cur = write_raw(variant(**{"percentiles.p95": _TOKEN}), token, self.tmp.name)
                code, out, _ = self.run_compare(self.write(BASE), cur, "--fail-on", "p95 > +10%")
                self.assertEqual(code, EXIT_REGRESSION)
                self.assertIn("[UNKNOWN] p95", out)

    def test_other_metrics_are_unknown_too(self):
        cases = [
            ("requests_per_sec", "rps < -10%"),
            ("total_errors", "total_errors > +10%"),
            ("total_errors", "error_rate > +10%"),
        ]
        for key, rule in cases:
            with self.subTest(key=key, rule=rule):
                base = write_raw(variant(**{key: _TOKEN}), "NaN", self.tmp.name)
                code, out, _ = self.run_compare(base, self.write(BASE), "--fail-on", rule)
                self.assertEqual(code, EXIT_REGRESSION)
                self.assertIn("[UNKNOWN]", out)

    def test_step_error_rate_with_valid_counts_is_unknown(self):
        steps = {"a": {"count": 100, "errors": 1, "error_rate": _TOKEN}}
        base = write_raw(variant(step_stats=steps), "NaN", self.tmp.name)
        cur = self.write(variant(step_stats={"a": {"count": 100, "errors": 1, "error_rate": 1.0}}))
        code, out, _ = self.run_compare(base, cur, "--fail-on", "step:a.error_rate > +10%")
        self.assertEqual(code, EXIT_REGRESSION)
        self.assertIn("[UNKNOWN] step:a.error_rate", out)

    def test_step_metric_value_does_not_fall_back_for_a_stored_nan(self):
        doc = variant(step_stats={"a": {"count": 100, "errors": 50}})
        doc["step_stats"]["a"]["error_rate"] = float("nan")
        self.assertIsNone(metric_value(doc, "step:a.error_rate"))
        del doc["step_stats"]["a"]["error_rate"]  # absent: the fallback still applies
        self.assertAlmostEqual(metric_value(doc, "step:a.error_rate"), 50.0)

    def test_json_format_is_valid_json_with_null(self):
        base = write_raw(variant(**{"percentiles.p95": _TOKEN}), "NaN", self.tmp.name)
        code, out, _ = self.run_compare(
            base, self.write(BASE), "--fail-on", "p95 > +10%", "--format", "json"
        )
        self.assertEqual(code, EXIT_REGRESSION)

        def reject(name):
            raise AssertionError(f"{name} in the output")

        payload = json.loads(out, parse_constant=reject)
        row = next(m for m in payload["metrics"] if m["metric"] == "p95")
        self.assertIsNone(row["baseline"])

    def test_a_non_finite_value_without_a_rule_is_shown_as_missing(self):
        base = write_raw(variant(**{"percentiles.p95": _TOKEN}), "NaN", self.tmp.name)
        code, out, _ = self.run_compare(base, self.write(BASE))
        self.assertEqual(code, 0)
        self.assertNotIn("nan", out.lower())

    def test_metric_value_refuses_non_finite_numbers(self):
        for value in (float("nan"), float("inf"), float("-inf"), 10**400):
            with self.subTest(value=str(value)[:10]):
                self.assertIsNone(metric_value(variant(**{"percentiles.p95": value}), "p95"))


class TestNonFiniteAverage(unittest.TestCase):
    """One bad run makes the metric unmeasured in the average, whatever the order."""

    @staticmethod
    def _with_steps(steps):
        doc = variant()
        doc["step_stats"] = steps
        return doc

    def test_nan_in_the_first_and_in_the_last_file(self):
        for position in (0, 2):
            with self.subTest(position=position):
                docs = [variant(), variant(), variant()]
                docs[position]["percentiles"]["p95"] = float("nan")
                merged = average_results(docs)
                self.assertIsNone(metric_value(merged, "p95"))
                self.assertAlmostEqual(merged["percentiles"]["p99"], 0.12)

    def test_infinity_is_not_averaged_in(self):
        merged = average_results([variant(**{"percentiles.p95": float("-inf")}), variant()])
        self.assertIsNone(metric_value(merged, "p95"))

    def test_nan_total_errors_leaves_error_rate_unmeasured(self):
        merged = average_results([variant(), variant(**{"total_errors": float("nan")})])
        self.assertIsNone(metric_value(merged, "error_rate"))

    def test_nan_step_count_leaves_the_pooled_step_error_rate_unmeasured(self):
        steps = [
            {"a": {"count": 10, "errors": 5, "error_rate": 50.0}},
            {"a": {"count": float("nan"), "errors": 0, "error_rate": 0.0}},
        ]
        merged = average_results([self._with_steps(s) for s in steps])
        self.assertIn("error_rate", merged["step_stats"]["a"])
        self.assertIsNone(merged["step_stats"]["a"]["error_rate"])
        self.assertIsNone(metric_value(merged, "step:a.error_rate"))

    def test_a_key_missing_from_one_file_is_still_averaged_over_the_others(self):
        first = variant()
        del first["percentiles"]["p95"]
        merged = average_results([first, variant(**{"percentiles.p95": 0.2})])
        self.assertAlmostEqual(merged["percentiles"]["p95"], 0.2)


class TestMalformedShape(_CompareCli):
    BAD_STEPS = [[1], "x", {"a": 1}]

    def test_step_stats_of_the_wrong_type_is_rejected_by_both_loaders(self):
        for steps in self.BAD_STEPS:
            with self.subTest(steps=steps):
                path = self.write(variant(step_stats=steps))
                with self.assertRaisesRegex(ResultsError, "step_stats"):
                    load_results(path)
                with self.assertRaisesRegex(ResultsError, "step_stats"):
                    load_baseline(path)

    def test_baseline_runs_of_the_wrong_type_is_rejected_for_a_single_run(self):
        for value in ("x", 0, True, 1.5):
            with self.subTest(value=value):
                path = self.write(variant(baseline_runs=value))
                with self.assertRaisesRegex(ResultsError, "baseline_runs"):
                    load_results(path)

    def test_compare_exits_64_for_either_side(self):
        good = self.write(BASE)
        for steps in self.BAD_STEPS:
            bad = self.write(variant(step_stats=steps))
            for argv in ([bad, good], [good, bad]):
                with self.subTest(steps=steps, bad_first=argv[0] == bad):
                    code, _, err = self.run_compare(*argv, "--fail-on", "p95 > +10%")
                    self.assertEqual(code, EXIT_USAGE)
                    self.assertIn("step_stats", err)
                    self.assertNotIn("Traceback", err)

    def test_null_and_absent_step_stats_still_load(self):
        self.assertIsNone(load_results(self.write(variant(step_stats=None)))["step_stats"])
        absent = variant()
        del absent["step_stats"]
        self.assertNotIn("step_stats", load_results(self.write(absent)))


class TestCredentialsInUrlHost(_CompareCli):
    """pywrkr 1.6.0 recorded url_host with userinfo: it must not be printed (#434)."""

    HOSTS = [
        f"http://user:{_SECRET}@other.example.com",
        f"user:{_SECRET}@other.example.com",
        f"http://u/x:{_SECRET}@other.example.com",
        ["list", _SECRET],
        {"k": _SECRET},
    ]

    def _all_formats(self, *paths, extra=()):
        outputs = []
        for fmt in ("table", "markdown", "json"):
            code, out, err = self.run_compare(*paths, "--format", fmt, *extra)
            outputs.append((fmt, out + err))
        return outputs

    def test_single_file_on_either_side(self):
        current = self.write(BASE)
        for host in self.HOSTS:
            bad = self.write(variant(**{"config.url_host": host}))
            for first, second in ((bad, current), (current, bad)):
                for fmt, text in self._all_formats(first, second):
                    with self.subTest(host=str(host)[:25], fmt=fmt, bad_first=first == bad):
                        self.assertNotIn(_SECRET, text)

    def test_glob_whose_files_disagree(self):
        current = self.write(BASE)
        for n, host in enumerate(self.HOSTS):
            directory = os.path.join(self.tmp.name, f"runs{n}")
            os.makedirs(directory)
            for h in (host, "api.example.com"):
                write_json(variant(**{"config.url_host": h}), directory)
            for fmt, text in self._all_formats(os.path.join(directory, "*.json"), current):
                with self.subTest(host=str(host)[:25], fmt=fmt):
                    self.assertNotIn(_SECRET, text)

    def test_a_different_host_is_still_reported_by_its_host_only(self):
        base = self.write(variant(**{"config.url_host": f"user:{_SECRET}@other.example.com"}))
        _, out, _ = self.run_compare(base, self.write(BASE))
        self.assertIn("other.example.com", out)
        self.assertIn("api.example.com", out)

    def test_a_1_6_0_baseline_for_the_same_host_does_not_warn(self):
        base = self.write(variant(**{"config.url_host": f"user:{_SECRET}@api.example.com"}))
        code, out, _ = self.run_compare(base, self.write(BASE), "--strict-config")
        self.assertEqual(code, 0)
        self.assertNotIn("url_host", out)


class TestOverflow(_CompareCli):
    """Finite inputs whose derived values overflow are not measured or not written (#434)."""

    def _reject(self, name):
        raise AssertionError(f"{name} in the output")

    def test_a_derived_error_rate_that_overflows_is_unknown(self):
        docs = {
            "total": variant(total_requests=1, total_errors=1e307),
            "step": variant(step_stats={"a": {"count": 1, "errors": -1e307}}),
        }
        rules = {"total": "error_rate > +10%", "step": "step:a.error_rate > +10%"}
        good = {
            "total": BASE,
            "step": variant(step_stats={"a": {"count": 1, "errors": 0}}),
        }
        for kind, doc in docs.items():
            for fmt in ("table", "markdown", "json"):
                with self.subTest(kind=kind, fmt=fmt):
                    code, out, err = self.run_compare(
                        self.write(doc),
                        self.write(good[kind]),
                        "--fail-on",
                        rules[kind],
                        "--format",
                        fmt,
                    )
                    self.assertEqual(code, EXIT_REGRESSION)
                    self.assertNotIn("Traceback", err)
                    if fmt == "json":
                        json.loads(out, parse_constant=self._reject)

    def test_metric_value_returns_none_for_an_overflowing_rate(self):
        self.assertIsNone(metric_value(variant(total_requests=1, total_errors=1e307), "error_rate"))
        steps = variant(step_stats={"a": {"count": 1, "errors": -1e307}})
        self.assertIsNone(metric_value(steps, "step:a.error_rate"))

    def test_json_is_valid_when_the_delta_overflows(self):
        for base_p95, cur_p95 in ((-1e308, 1e308), (5e-324, 1.0)):
            with self.subTest(base=base_p95):
                code, out, err = self.run_compare(
                    self.write(variant(**{"percentiles.p95": base_p95})),
                    self.write(variant(**{"percentiles.p95": cur_p95})),
                    "--fail-on",
                    "p95 > +10%",
                    "--format",
                    "json",
                )
                self.assertEqual(code, EXIT_REGRESSION)
                self.assertNotIn("Traceback", err)
                payload = json.loads(out, parse_constant=self._reject)
                row = next(m for m in payload["metrics"] if m["metric"] == "p95")
                self.assertIsNone(row["delta_pct"] if base_p95 == 5e-324 else row["delta"])

    def test_table_verdict_for_finite_extremes_stays_fail(self):
        code, out, _ = self.run_compare(
            self.write(variant(**{"percentiles.p95": -1e308})),
            self.write(variant(**{"percentiles.p95": 1e308})),
            "--fail-on",
            "p95 > +10%",
        )
        self.assertEqual(code, EXIT_REGRESSION)
        self.assertIn("[FAIL]", out)


class TestUrlHostCut(unittest.TestCase):
    def test_only_host_and_port_survive(self):
        cases = {
            "api.example.com:8443": "api.example.com:8443",
            "http://u:PASSWORD@api.example.com:8443/x?t=PASSWORD": "api.example.com:8443",
            "u:PASSWORD@api.example.com/p;q#f": "api.example.com",
            "http://u/x:PASSWORD@api.example.com": "api.example.com",
            "https://api.example.com?token=PASSWORD": "api.example.com",
        }
        for raw, shown in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(config_value({"url_host": raw}, "url_host"), shown)

    def test_other_fields_and_non_strings(self):
        self.assertEqual(config_value({"mode": "x@y"}, "mode"), "x@y")
        self.assertEqual(config_value({"url_host": 5}, "url_host"), "<redacted>")
        self.assertIsNone(config_value({"url_host": None}, "url_host"))
        self.assertNotEqual(
            config_value({"url_host": "a.example"}, "url_host"),
            config_value({"url_host": "b.example"}, "url_host"),
        )


if __name__ == "__main__":
    unittest.main()
