"""Tests for reporting.py formatting, percentiles, thresholds, and output functions."""

import io
import json
import os
import pathlib
import re
import tempfile
import unittest

from pywrkr.config import BenchmarkConfig, LatencyBreakdown, Threshold, WorkerStats
from pywrkr.multi_url import MultiUrlResult
from pywrkr.reporting import (
    _EXPORT_METRICS,
    _bucket_timeline,
    _resolve_metric_value,
    build_results_dict,
    compute_percentiles,
    evaluate_thresholds,
    format_bytes,
    format_duration,
    generate_gatling_html_report,
    parse_threshold,
    print_latency_histogram,
    print_multi_url_summary,
    print_percentiles,
    print_rps_timeline,
    print_threshold_results,
    write_csv_output,
    write_json_output,
)


class TestFormatBytes(unittest.TestCase):
    """Tests for format_bytes helper."""

    def test_bytes(self):
        self.assertEqual(format_bytes(0), "0.00B")
        self.assertEqual(format_bytes(512), "512.00B")

    def test_kilobytes(self):
        self.assertEqual(format_bytes(1024), "1.00KB")
        self.assertEqual(format_bytes(1536), "1.50KB")

    def test_megabytes(self):
        self.assertEqual(format_bytes(1024 * 1024), "1.00MB")

    def test_gigabytes(self):
        self.assertEqual(format_bytes(1024**3), "1.00GB")

    def test_terabytes(self):
        self.assertEqual(format_bytes(1024**4), "1.00TB")

    def test_negative(self):
        # Negative values should still format correctly
        result = format_bytes(-512)
        self.assertIn("512", result)
        self.assertIn("B", result)


class TestFormatDuration(unittest.TestCase):
    """Tests for format_duration helper."""

    def test_microseconds(self):
        self.assertEqual(format_duration(0.0005), "500.00us")
        self.assertEqual(format_duration(0.000001), "1.00us")

    def test_milliseconds(self):
        self.assertEqual(format_duration(0.1), "100.00ms")
        self.assertEqual(format_duration(0.999), "999.00ms")

    def test_seconds(self):
        self.assertEqual(format_duration(1.0), "1.00s")
        self.assertEqual(format_duration(60.5), "60.50s")


class TestComputePercentiles(unittest.TestCase):
    """Tests for compute_percentiles."""

    def test_empty_list(self):
        self.assertEqual(compute_percentiles([]), [])

    def test_single_value(self):
        result = compute_percentiles([0.5])
        # All percentiles should be the same single value
        for pct, val in result:
            self.assertEqual(val, 0.5)

    def test_known_distribution(self):
        # 100 values from 0.01 to 1.00
        latencies = [i / 100 for i in range(1, 101)]
        result = dict(compute_percentiles(latencies))
        # p50 should be ~0.50
        self.assertAlmostEqual(result[50], 0.50, delta=0.02)
        # p95 should be ~0.95
        self.assertAlmostEqual(result[95], 0.95, delta=0.02)
        # p99 should be ~0.99
        self.assertAlmostEqual(result[99], 0.99, delta=0.02)

    def test_returns_expected_percentiles(self):
        result = compute_percentiles([1.0, 2.0, 3.0])
        pcts = [p for p, _ in result]
        # p99.9 (n>=1000) and p99.99 (n>=10000) are omitted for small samples
        # that cannot resolve them; n=3 here yields only the core percentiles.
        self.assertEqual(pcts, [50, 75, 90, 95, 99])


class TestParseThreshold(unittest.TestCase):
    """Tests for parse_threshold."""

    def test_p95_milliseconds(self):
        th = parse_threshold("p95 < 300ms")
        self.assertEqual(th.metric, "p95")
        self.assertEqual(th.operator, "<")
        self.assertAlmostEqual(th.value, 0.3)

    def test_p99_seconds(self):
        th = parse_threshold("p99 <= 1s")
        self.assertEqual(th.metric, "p99")
        self.assertEqual(th.operator, "<=")
        self.assertAlmostEqual(th.value, 1.0)

    def test_error_rate_percent(self):
        th = parse_threshold("error_rate < 5%")
        self.assertEqual(th.metric, "error_rate")
        self.assertAlmostEqual(th.value, 5.0)

    def test_rps_no_unit(self):
        th = parse_threshold("rps >= 1000")
        self.assertEqual(th.metric, "rps")
        self.assertEqual(th.operator, ">=")
        self.assertAlmostEqual(th.value, 1000.0)

    def test_microseconds(self):
        th = parse_threshold("p50 < 500us")
        self.assertAlmostEqual(th.value, 0.0005)

    def test_invalid_expression(self):
        with self.assertRaises(ValueError):
            parse_threshold("invalid threshold")

    def test_invalid_unit_for_latency(self):
        with self.assertRaises(ValueError):
            parse_threshold("p95 < 5%")

    def test_tail_percentiles_parse(self):
        th = parse_threshold("p99.9 < 5s")
        self.assertEqual((th.metric, th.operator, th.value), ("p99.9", "<", 5.0))
        th = parse_threshold("p99.99 <= 200ms")
        self.assertEqual((th.metric, th.operator), ("p99.99", "<="))
        self.assertAlmostEqual(th.value, 0.2)

    def test_tail_percentile_step_form(self):
        th = parse_threshold("step:GET /a p99.9 < 1s")
        self.assertEqual((th.step, th.metric), ("GET /a", "p99.9"))

    def test_near_miss_tail_percentiles_are_rejected(self):
        for expr in ("p9909 < 5s", "p99.95 < 1s", "p99.999 < 1s"):
            with self.subTest(expr=expr), self.assertRaises(ValueError):
                parse_threshold(expr)

    def test_avg_latency(self):
        th = parse_threshold("avg_latency < 100ms")
        self.assertEqual(th.metric, "avg_latency")
        self.assertAlmostEqual(th.value, 0.1)

    def test_every_fail_on_metric_parses(self):
        for name, expected in (
            ("median_latency < 200ms", 0.2),
            ("stdev_latency < 50ms", 0.05),
            ("duration > 30s", 30.0),
            ("total_requests >= 1000", 1000.0),
            ("total_errors <= 5", 5.0),
            ("total_bytes > 1024", 1024.0),
            ("transfer_rate > 5000", 5000.0),
        ):
            with self.subTest(expr=name):
                th = parse_threshold(name)
                self.assertAlmostEqual(th.value, expected)
                self.assertEqual(th.raw_expr, name)

    def test_aliases_store_the_canonical_name(self):
        for alias, canonical in (
            ("mean_latency", "avg_latency"),
            ("p50_latency", "p50"),
            ("requests_per_sec", "rps"),
        ):
            with self.subTest(alias=alias):
                unit = "ms" if canonical != "rps" else ""
                th = parse_threshold(f"{alias} < 5{unit}")
                self.assertEqual(th.metric, canonical)
                self.assertEqual(th.raw_expr, f"{alias} < 5{unit}")

    def test_unit_rules_for_non_latency_metrics(self):
        for expr in (
            "total_requests < 5ms",
            "total_errors < 5s",
            "total_bytes < 5%",
            "transfer_rate < 5us",
            "rps > 5%",
        ):
            with self.subTest(expr=expr), self.assertRaises(ValueError) as ctx:
                parse_threshold(expr)
            self.assertIn("Invalid unit", str(ctx.exception))

    def test_percent_is_optional_for_error_rate(self):
        self.assertEqual(parse_threshold("error_rate < 1").value, 1.0)
        self.assertEqual(parse_threshold("error_rate < 1%").value, 1.0)

    def test_equality_for_counts_and_error_rate(self):
        for expr in ("total_requests == 100", "total_errors == 0", "total_bytes == 0"):
            with self.subTest(expr=expr):
                self.assertEqual(parse_threshold(expr).operator, "==")
        self.assertEqual(parse_threshold("error_rate == 0%").operator, "==")

    def test_equality_is_rejected_elsewhere(self):
        for expr in ("p95 == 300ms", "rps == 10", "duration == 30s", "transfer_rate == 5"):
            with self.subTest(expr=expr), self.assertRaises(ValueError) as ctx:
                parse_threshold(expr)
            self.assertIn("'==' applies to counts and error_rate; use <= or >=", str(ctx.exception))

    def test_unknown_metric_lists_names_aliases_and_operators(self):
        with self.assertRaises(ValueError) as ctx:
            parse_threshold("foo < 1")
        msg = str(ctx.exception)
        self.assertIn("Unknown metric 'foo' in --threshold 'foo < 1'", msg)
        for name in (
            "median_latency",
            "transfer_rate",
            "p99.99",
            "mean_latency",
            "requests_per_sec",
        ):
            self.assertIn(name, msg)
        self.assertIn("Operators: <, <=, >, >=, ==", msg)
        self.assertIn("step:<name> <metric> <op> <value>", msg)

    def test_step_form_rejects_other_metrics_and_equality(self):
        for expr in ("step:x total_requests > 3", "step:x p95 == 1s"):
            with self.subTest(expr=expr), self.assertRaises(ValueError) as ctx:
                parse_threshold(expr)
            msg = str(ctx.exception)
            self.assertIn("avg_latency", msg)
            self.assertIn("<, <=, > and >= only", msg)

    def test_malformed_expression_says_what_is_expected(self):
        with self.assertRaises(ValueError) as ctx:
            parse_threshold("invalid threshold")
        msg = str(ctx.exception)
        self.assertIn("Invalid threshold expression: 'invalid threshold'", msg)
        self.assertIn("Expected '<metric> <op> <value>[unit]'", msg)


class TestParseThresholdUnitlessWarning(unittest.TestCase):
    """#174: a unitless latency threshold is still parsed as seconds, but must warn."""

    def test_unitless_latency_warns_and_stays_seconds(self):
        with self.assertLogs("pywrkr.reporting", level="WARNING") as cm:
            th = parse_threshold("p99<5")
        self.assertAlmostEqual(th.value, 5.0)  # seconds, unchanged (non-breaking)
        self.assertTrue(any("no time unit" in line for line in cm.output))

    def test_unit_bearing_latency_does_not_warn(self):
        with self.assertNoLogs("pywrkr.reporting", level="WARNING"):
            parse_threshold("p95 < 50ms")

    def test_unitless_rps_does_not_warn(self):
        # rps is legitimately unitless; only latency metrics should warn.
        with self.assertNoLogs("pywrkr.reporting", level="WARNING"):
            parse_threshold("rps > 100")


class TestEvaluateThresholds(unittest.TestCase):
    """Tests for evaluate_thresholds."""

    def _make_stats(self, latencies, errors=0, total=100):
        stats = WorkerStats()
        stats.latencies.extend(latencies)
        stats.total_requests = total
        stats.errors = errors
        return stats

    def test_passing_p95(self):
        stats = self._make_stats([0.1] * 100)
        thresholds = [Threshold(metric="p95", operator="<", value=0.5, raw_expr="p95 < 500ms")]
        results = evaluate_thresholds(thresholds, stats, 10.0)
        self.assertTrue(results[0][2])  # passed

    def test_failing_p95(self):
        stats = self._make_stats([1.0] * 100)
        thresholds = [Threshold(metric="p95", operator="<", value=0.5, raw_expr="p95 < 500ms")]
        results = evaluate_thresholds(thresholds, stats, 10.0)
        self.assertFalse(results[0][2])  # failed

    def test_error_rate(self):
        stats = self._make_stats([0.1] * 100, errors=10, total=100)
        thresholds = [
            Threshold(metric="error_rate", operator="<", value=5.0, raw_expr="error_rate < 5%")
        ]
        results = evaluate_thresholds(thresholds, stats, 10.0)
        self.assertFalse(results[0][2])  # 10% > 5%

    def test_rps_threshold(self):
        stats = self._make_stats([0.1] * 100, total=1000)
        thresholds = [Threshold(metric="rps", operator=">=", value=50.0, raw_expr="rps >= 50")]
        results = evaluate_thresholds(thresholds, stats, 10.0)
        # 1000 reqs / 10s = 100 rps >= 50
        self.assertTrue(results[0][2])


class TestPrintLatencyHistogram(unittest.TestCase):
    """Tests for print_latency_histogram."""

    def test_empty_latencies(self):
        buf = io.StringIO()
        print_latency_histogram([], file=buf)
        self.assertEqual(buf.getvalue(), "")

    def test_single_value(self):
        buf = io.StringIO()
        print_latency_histogram([0.5], file=buf)
        self.assertIn("All requests", buf.getvalue())

    def test_histogram_output(self):
        buf = io.StringIO()
        latencies = [i * 0.01 for i in range(1, 101)]
        print_latency_histogram(latencies, buckets=5, file=buf)
        output = buf.getvalue()
        self.assertIn("Latency Distribution", output)
        self.assertIn("#", output)


class TestPrintPercentiles(unittest.TestCase):
    """Tests for print_percentiles."""

    def test_output_contains_percentile_labels(self):
        buf = io.StringIO()
        latencies = [i * 0.01 for i in range(1, 101)]
        print_percentiles(latencies, file=buf)
        output = buf.getvalue()
        self.assertIn("p50", output)
        self.assertIn("p99", output)


class TestPrintThresholdResults(unittest.TestCase):
    """Tests for print_threshold_results."""

    def test_pass_and_fail_output(self):
        buf = io.StringIO()
        results = [
            (Threshold(metric="p95", operator="<", value=0.5, raw_expr="p95 < 500ms"), 0.3, True),
            (
                Threshold(metric="error_rate", operator="<", value=5.0, raw_expr="error_rate < 5%"),
                10.0,
                False,
            ),
        ]
        print_threshold_results(results, file=buf)
        output = buf.getvalue()
        self.assertIn("PASS", output)
        self.assertIn("FAIL", output)
        self.assertNotIn("Note:", output)

    def test_unmeasured_tail_percentile_explains_why(self):
        buf = io.StringIO()
        th = Threshold(metric="p99.99", operator="<", value=0.2, raw_expr="p99.99 < 200ms")
        print_threshold_results([(th, None, False)], file=buf)
        self.assertIn("not measured", buf.getvalue())
        self.assertIn(
            "Note: p99.99 is recorded only for runs with at least 10,000 latency samples.",
            buf.getvalue(),
        )


class TestStepThresholdNote(unittest.TestCase):
    def _print(self, known_steps):
        buf = io.StringIO()
        th = Threshold(
            metric="p99.9", operator="<", value=1.0, raw_expr="step:login p99.9 < 1s", step="login"
        )
        print_threshold_results([(th, None, False)], file=buf, known_steps=known_steps)
        return buf.getvalue()

    def test_no_note_for_a_step_that_never_ran(self):
        self.assertNotIn("Note:", self._print(known_steps=[]))
        self.assertNotIn("Note:", self._print(known_steps=None))

    def test_note_when_the_step_ran(self):
        self.assertIn("Note: p99.9 is recorded only", self._print(known_steps=["login"]))


class TestWriteCsvOutput(unittest.TestCase):
    """Tests for write_csv_output."""

    def test_csv_file_created(self):
        stats = WorkerStats()
        stats.latencies.extend([0.1, 0.2, 0.3])
        with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as f:
            path = f.name
        try:
            write_csv_output(path, stats)
            self.assertTrue(os.path.exists(path))
            with open(path) as f:
                content = f.read()
            self.assertIn("percentage", content.lower())
        finally:
            os.unlink(path)


class TestWriteJsonOutput(unittest.TestCase):
    """Tests for write_json_output."""

    def test_json_file_created(self):
        data = {"total_requests": 100, "rps": 50.0}
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
            path = f.name
        try:
            write_json_output(path, data)
            self.assertTrue(os.path.exists(path))
            with open(path) as f:
                loaded = json.load(f)
            self.assertEqual(loaded["total_requests"], 100)
        finally:
            os.unlink(path)


class TestBuildResultsDict(unittest.TestCase):
    """Tests for build_results_dict."""

    def test_contains_expected_keys(self):
        stats = WorkerStats()
        stats.total_requests = 1000
        stats.total_bytes = 50000
        stats.errors = 5
        stats.latencies.extend([0.05, 0.1, 0.15])
        config = BenchmarkConfig(url="http://localhost/")
        result = build_results_dict(stats, 10.0, 4, config)
        self.assertIn("total_requests", result)
        self.assertIn("requests_per_sec", result)
        self.assertIn("latency", result)
        self.assertIn("percentiles", result)


class TestPrintMultiUrlSummary(unittest.TestCase):
    """Tests for print_multi_url_summary."""

    def test_output_contains_url_and_stats(self):
        stats = WorkerStats()
        stats.total_requests = 500
        stats.total_bytes = 25000
        stats.errors = 2
        # Latencies from 50ms to 149ms
        stats.latencies.extend([0.05 + i * 0.001 for i in range(100)])
        stats.status_codes[200] = 498
        stats.status_codes[500] = 2

        result = MultiUrlResult(
            url="http://localhost:8080/api",
            method="GET",
            stats=stats,
            duration=10.0,
            exit_code=0,
        )
        buf = io.StringIO()
        print_multi_url_summary([result], file=buf)
        output = buf.getvalue()
        self.assertIn("MULTI-URL COMPARISON", output)
        self.assertIn("localhost:8080/api", output)
        self.assertIn("500", output)  # total requests
        # Verify percentile durations appear (formatted as ms)
        self.assertIn("ms", output)
        self.assertNotIn("SLO", output)

    def test_unmeasured_metric_counts_as_breach(self):
        th = parse_threshold("p95 < 500ms")
        stats = WorkerStats()
        result = MultiUrlResult(
            url="http://localhost:8080/api",
            method="GET",
            stats=stats,
            duration=10.0,
            exit_code=2,
            thresholds=evaluate_thresholds([th], stats, 10.0),
        )
        buf = io.StringIO()
        print_multi_url_summary([result], file=buf)
        output = buf.getvalue()
        self.assertIn("FAIL", output)
        self.assertIn("Thresholds: 1 of 1 endpoint breached (#1)", output)


class TestExportMetrics(unittest.TestCase):
    """Tests for shared export metric definitions."""

    def test_resolve_flat_metric(self):
        results = {"total_requests": 1000, "total_errors": 5}
        val = _resolve_metric_value(results, "total_requests", None, 1)
        self.assertEqual(val, 1000)

    def test_resolve_nested_metric(self):
        results = {"percentiles": {"p50": 0.05, "p95": 0.1}}
        val = _resolve_metric_value(results, "percentiles", "p50", 1000)
        self.assertAlmostEqual(val, 50.0)

    def test_resolve_missing_returns_none(self):
        # Absent data resolves to None (not a fabricated 0) so exporters can
        # omit the metric instead of reporting a false healthy zero.
        results = {}
        val = _resolve_metric_value(results, "total_requests", None, 1)
        self.assertIsNone(val)

    def test_export_metrics_list_not_empty(self):
        self.assertGreater(len(_EXPORT_METRICS), 0)

    def test_all_metrics_have_valid_type(self):
        for spec in _EXPORT_METRICS:
            self.assertIn(spec.metric_type, ("counter", "gauge"))

    def test_otel_names_are_explicit(self):
        for spec in _EXPORT_METRICS:
            self.assertTrue(spec.otel_name.startswith("pywrkr."))


class TestGatlingHtmlReport(unittest.TestCase):
    """Tests for generate_gatling_html_report."""

    def _make_stats(self):
        stats = WorkerStats()
        stats.total_requests = 1000
        stats.total_bytes = 500000
        stats.errors = 10
        stats.latencies.extend([0.05 + i * 0.001 for i in range(200)])
        stats.status_codes[200] = 950
        stats.status_codes[500] = 50
        stats.rps_timeline = [(1000.0 + i, 10) for i in range(100)]
        return stats

    def test_tail_percentile_in_chart_only_with_enough_samples(self):
        config = BenchmarkConfig(url="http://localhost:8080/api", method="GET")
        small = self._make_stats()
        html = generate_gatling_html_report(small, 10.0, 4, config, start_time=1000.0)
        self.assertNotIn("p99.9", html)
        big = self._make_stats()
        big.latencies.extend([0.05 + i * 0.0001 for i in range(800)])
        self.assertEqual(len(big.latencies), 1000)
        html = generate_gatling_html_report(big, 10.0, 4, config, start_time=1000.0)
        self.assertIn("p99.9", html)
        self.assertNotIn("p99.99", html)

    def test_returns_valid_html(self):
        stats = self._make_stats()
        config = BenchmarkConfig(url="http://localhost:8080/api", method="POST")
        html = generate_gatling_html_report(stats, 10.0, 4, config, start_time=1000.0)
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("</html>", html)
        self.assertIn("pywrkr", html)

    def test_rps_timeline_bucket_at_duration_not_spike(self):
        """The last bucket routinely lands at or past duration.

        Workers flush their final interval after the stop signal, so
        `duration - b * bucket_size` comes out zero or negative for it. The
        console timeline falls back to a full bucket; the HTML path clamped to
        1e-9 instead, so that bucket became count/1e-9 -- a five-billion-req/s
        bar that rescaled the y-axis and flattened the real timeline into the
        baseline.
        """
        stats = WorkerStats()
        stats.total_requests = 1005
        stats.latencies.extend([0.05] * 100)
        # Ten full seconds at 100/s, then the post-stop flush landing exactly
        # on the duration boundary.
        stats.rps_timeline = [(1000.0 + i, 100) for i in range(10)]
        stats.rps_timeline.append((1010.0, 5))

        config = BenchmarkConfig(url="http://localhost:8080/", method="GET")
        html = generate_gatling_html_report(stats, 10.0, 4, config, start_time=1000.0)

        # Read the RPS chart's point tooltips (the only titles in req/s).
        values = [float(v.replace(",", "")) for v in re.findall(r": ([\d,.]+) req/s</title>", html)]
        self.assertTrue(values, "timeline must not be empty")
        self.assertTrue(
            all(v <= 200 for v in values),
            f"a bucket at t == duration produced an impossible rate: {values}",
        )

    def test_histogram_ignores_non_finite_latencies(self):
        """build_results_dict, compute_percentiles and the console histogram
        all filter non-finite samples; the HTML histogram used the raw list.

        One inf makes the bucket step inf, (inf - lo) / inf is NaN, and int()
        raises -- so --html-report died after the run had finished and its
        results were otherwise fine. A NaN is quieter and worse: hi > lo is
        False, so every request is drawn as a single bar.
        """
        stats = WorkerStats()
        stats.total_requests = 5
        stats.latencies.extend([0.1, 0.2, 0.3, float("inf"), float("nan")])
        config = BenchmarkConfig(url="http://localhost:8080/", method="GET")

        html = generate_gatling_html_report(stats, 10.0, 4, config, start_time=1000.0)

        counts = [int(c) for c in re.findall(r": ([\d,]+) requests</title>", html)]
        self.assertTrue(counts, "the histogram must carry its counts")
        self.assertEqual(
            sum(counts), 3, f"only the finite samples belong in the histogram: {counts}"
        )

    def test_csv_output_skips_non_finite(self):
        """An inf in a column of millisecond timings is not a number any
        spreadsheet or plotting tool reads back."""
        stats = WorkerStats()
        stats.latencies.extend([0.1, 0.2, 0.3, float("inf"), float("nan")])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.csv")
            write_csv_output(path, stats)
            body = pathlib.Path(path).read_text()
        self.assertNotIn("inf", body.lower())
        self.assertNotIn("nan", body.lower())
        # 1..100 percentiles plus the header.
        self.assertEqual(len(body.strip().splitlines()), 101)

    def test_csv_output_with_only_non_finite_writes_nothing(self):
        stats = WorkerStats()
        stats.latencies.extend([float("inf"), float("nan")])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.csv")
            write_csv_output(path, stats)
            self.assertFalse(os.path.exists(path), "nothing measurable means no file")

    def test_contains_chart_data(self):
        stats = self._make_stats()
        config = BenchmarkConfig(url="http://localhost:8080/", method="GET")
        html = generate_gatling_html_report(stats, 10.0, 4, config, start_time=1000.0)
        self.assertEqual(html.count("<svg"), 4)
        self.assertNotIn("<canvas", html)

    def test_contains_indicators(self):
        stats = self._make_stats()
        config = BenchmarkConfig(url="http://localhost:8080/", method="GET")
        html = generate_gatling_html_report(stats, 10.0, 4, config, start_time=1000.0)
        self.assertIn("Total Requests", html)
        self.assertIn("1,000", html)
        self.assertIn("Errors", html)

    def test_escapes_html_in_url(self):
        stats = self._make_stats()
        config = BenchmarkConfig(url="http://example.com/<script>alert(1)</script>", method="GET")
        html = generate_gatling_html_report(stats, 10.0, 4, config, start_time=1000.0)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_empty_latencies(self):
        stats = WorkerStats()
        stats.total_requests = 0
        config = BenchmarkConfig(url="http://localhost/", method="GET")
        html = generate_gatling_html_report(stats, 0.0, 1, config, start_time=0.0)
        self.assertIn("<!DOCTYPE html>", html)

    def test_identical_latencies_render_single_bucket(self):
        """When every recorded latency is the same value, the histogram must
        render as one bar at that value rather than spanning an arbitrary
        range with a degenerate step. Regression test for the case where
        ``hi == lo`` made ``step`` default to 1 second."""
        stats = WorkerStats()
        stats.total_requests = 50
        stats.latencies = [0.005] * 50
        stats.status_codes = {200: 50}
        config = BenchmarkConfig(url="http://localhost/", method="GET")
        html = generate_gatling_html_report(stats, 1.0, 1, config, start_time=0.0)
        self.assertIn("<!DOCTYPE html>", html)
        # Exactly one histogram bucket should be emitted, holding all 50
        # samples at the actual 5 ms value. Previously the code emitted
        # ~10 buckets with the entire count piled into the first and
        # stretched the chart across whole seconds.
        self.assertEqual(
            re.findall(r"<title>([^<]*requests)</title>", html), ["5.00ms: 50 requests"]
        )


class TestBuildResultsDictRpsTimeline(unittest.TestCase):
    """#173: build_results_dict must export the throughput timeline for JSON/CI."""

    def test_rps_timeline_exported_as_pairs(self):
        stats = WorkerStats()
        stats.total_requests = 30
        stats.rps_timeline = [(0.0, 10), (1.0, 12), (2.0, 8)]
        result = build_results_dict(stats, 3.0, 5)
        self.assertEqual(result["rps_timeline"], [[0.0, 10], [1.0, 12], [2.0, 8]])
        # Survives a JSON round-trip (the whole point of the field).
        round_tripped = json.loads(json.dumps(result))
        self.assertEqual(round_tripped["rps_timeline"][1], [1.0, 12])

    def test_rps_timeline_key_present_even_when_empty(self):
        result = build_results_dict(WorkerStats(), 1.0, 1)
        self.assertEqual(result["rps_timeline"], [])


class TestRpsTimelineRendering(unittest.TestCase):
    """Regression tests for #172.

    merge_stats() rebases each worker's rps_timeline onto a [0, duration) axis,
    yet the console and HTML reporters are still called with the monotonic
    start_time. Bucketing must therefore be relative to the timeline's own
    origin; otherwise the console prints only a header and HTML x-axis labels
    are large negative numbers.
    """

    def test_bucket_timeline_is_origin_relative(self):
        # Raw monotonic timestamps: first entry is the origin, not zero.
        self.assertEqual(
            _bucket_timeline([(1000.0, 5), (1001.0, 7), (1002.0, 9)], 1),
            {0: 5, 1: 7, 2: 9},
        )
        self.assertEqual(_bucket_timeline([], 1), {})

    def test_console_renders_with_nonzero_monotonic_start(self):
        timeline = [(0.0, 100), (1.0, 120), (2.0, 110)]  # already rebased to 0
        buf = io.StringIO()
        # A non-zero monotonic start (as the real CLI passes) must not blank bars.
        print_rps_timeline(timeline, 12345.678, 3, file=buf)
        out = buf.getvalue()
        self.assertEqual(out.count("req/s"), 3)  # one bar per second bucket

    def test_html_labels_non_negative_with_monotonic_start(self):
        stats = WorkerStats()
        stats.total_requests = 300
        stats.latencies = [0.01] * 10
        stats.rps_timeline = [(0.0, 100), (1.0, 100), (2.0, 100)]
        html = generate_gatling_html_report(stats, 3.0, 10, start_time=99999.0)
        self.assertEqual(re.findall(r"<title>-\d+s:", html), [])  # no negative labels
        self.assertRegex(html, r"<title>\d+s: ")  # real second labels present


class TestHtmlRunDetails(unittest.TestCase):
    """The Run details block, the all-failed banner and the export warning (#374)."""

    XSS = "<script>x</script>"

    def _stats(self, total=2000, errors=10):
        stats = WorkerStats()
        stats.total_requests = total
        stats.errors = errors
        stats.total_bytes = 3 * 1024 * 1024
        stats.latencies.extend([0.01 + i * 0.0001 for i in range(200)])
        stats.status_codes[200] = total - errors
        stats.http_versions["1.1"] = total - 10
        stats.http_versions["2"] = 10
        return stats

    def _html(self, config, stats=None, **kwargs):
        return generate_gatling_html_report(
            stats or self._stats(), 10.0, 4, config, start_time=0.0, **kwargs
        )

    def _details(self, html):
        m = re.search(r'<dl class="run-details">.*?</dl>', html, re.S)
        self.assertIsNotNone(m, "no run details block")
        return m.group(0)

    def test_every_field_in_requests_mode(self):
        from pywrkr import __version__

        config = BenchmarkConfig(
            url="http://localhost/",
            num_requests=2000,
            connections=4,
            threads=2,
            timeout_sec=7.0,
            tags={"env": "ci", "run": "42"},
        )
        d = self._details(self._html(config))
        self.assertIn(f"<dd>{__version__}</dd>", d)
        self.assertIn("<dt>Mode</dt><dd>2000 requests</dd>", d)
        self.assertIn("<dt>Connections</dt><dd>4</dd>", d)
        self.assertNotIn("Virtual Users", d)
        self.assertIn("<dt>Threads</dt><dd>2</dd>", d)
        self.assertIn("<dt>Timeout</dt><dd>7.00s</dd>", d)
        self.assertIn("<dt>Keep-Alive</dt><dd>", d)
        self.assertIn("<dt>Success Rate</dt><dd>99.50% (1,990/2,000)</dd>", d)
        self.assertIn("<dt>Total Transfer</dt><dd>3.00MB</dd>", d)
        self.assertIn("<dt>HTTP Versions</dt><dd>1.1: 1,990, 2: 10</dd>", d)
        for label in ("Min", "Max", "Mean", "Median", "Stdev"):
            self.assertIn(f"<dt>Latency {label}</dt>", d)
        self.assertIn("<dt>Tags</dt><dd>env=ci, run=42</dd>", d)

    def test_optional_rows_absent_when_zero(self):
        d = self._details(self._html(BenchmarkConfig(url="http://localhost/", duration=5.0)))
        for label in (
            "Target RPS",
            "Ramp Target RPS",
            "Traffic Profile",
            "Rate Limit Waits",
            "Content-Len Errs",
            "Extract Failures",
            "Template Errors",
            "Read Body",
            "Tags",
        ):
            self.assertNotIn(f"<dt>{label}</dt>", d)
        stats = self._stats()
        stats.http_versions.clear()
        d = self._details(self._html(BenchmarkConfig(url="http://localhost/"), stats))
        self.assertNotIn("HTTP Versions", d)

    def test_counters_and_read_body_shown_when_set(self):
        stats = self._stats()
        stats.content_length_errors = 3
        stats.extract_failures = 4
        stats.template_errors = 5
        config = BenchmarkConfig(url="http://localhost/", read_body=False)
        d = self._details(self._html(config, stats))
        self.assertIn("<dt>Content-Len Errs</dt><dd>3</dd>", d)
        self.assertIn("<dt>Extract Failures</dt><dd>4</dd>", d)
        self.assertIn("<dt>Template Errors</dt><dd>5</dd>", d)
        self.assertIn("<dt>Read Body</dt><dd>no</dd>", d)

    def test_users_mode(self):
        config = BenchmarkConfig(url="http://localhost/", users=25, duration=30.0)
        d = self._details(self._html(config))
        self.assertIn("<dt>Mode</dt><dd>25 virtual users, 30.0s</dd>", d)
        self.assertIn("<dt>Virtual Users</dt><dd>25</dd>", d)
        self.assertNotIn("<dt>Connections</dt>", d)
        self.assertNotIn("<dt>Threads</dt>", d)

    def test_rate_mode_shows_rate_rows(self):
        from pywrkr.traffic_profiles import RateLimiter

        limiter = RateLimiter(100.0)
        limiter.waits = 12
        config = BenchmarkConfig(url="http://localhost/", rate=100.0, rate_ramp=200.0)
        html = generate_gatling_html_report(self._stats(), 10.0, 4, config, limiter, start_time=0.0)
        d = self._details(html)
        self.assertIn("<dt>Target RPS</dt><dd>100.00</dd>", d)
        self.assertIn("<dt>Ramp Target RPS</dt><dd>200.00</dd>", d)
        self.assertIn("<dt>Rate Limit Waits</dt><dd>12</dd>", d)

    def test_mode_matches_terminal(self):
        from pywrkr.config import Scenario
        from pywrkr.reporting import _print_console_results, describe_run_mode

        configs = [
            BenchmarkConfig(url="http://x/", duration=5.0),
            BenchmarkConfig(url="http://x/", num_requests=7),
            BenchmarkConfig(url="http://x/", users=3, duration=9.0),
            BenchmarkConfig(url="http://x/", duration=4.0, scenario=Scenario(name="Login")),
            BenchmarkConfig(
                url="http://x/", users=2, duration=4.0, scenario=Scenario(name="Login")
            ),
        ]
        for config in configs:
            buf = io.StringIO()
            _print_console_results(self._stats(), 5.0, 1, 0.0, config, file=buf)
            mode = describe_run_mode(config)
            self.assertIn(f"  Mode:              {mode}\n", buf.getvalue())
            self.assertIn(f"<dt>Mode</dt><dd>{_esc(mode)}</dd>", self._details(self._html(config)))
        self.assertEqual(describe_run_mode(configs[3]), "scenario 'Login', 4.0s duration")
        self.assertEqual(describe_run_mode(configs[0]), "5.0s duration")

    def test_all_failed_banner_and_na_latency(self):
        stats = self._stats(total=50, errors=50)
        html = self._html(BenchmarkConfig(url="http://localhost/"), stats)
        self.assertIn('<div class="banner red">All 50 requests failed.</div>', html)
        self.assertEqual(html.count(">n/a<"), 3 + 5)  # three indicators, five detail rows
        self.assertIn("<dt>Success Rate</dt><dd>0.00% (0/50)</dd>", html)

    def test_all_failed_charts_are_blank_with_a_note(self):
        html = self._html(
            BenchmarkConfig(url="http://localhost/"), self._stats(total=50, errors=50)
        )
        self.assertIn("Response Time Distribution", html)
        self.assertIn("Response Time Percentiles", html)
        self.assertNotIn("requests</title>", html)
        self.assertNotIn("p50:", html)
        self.assertIn("Every request failed, so there is no response-time distribution.", html)
        self.assertIn("Every request failed, so there are no response-time percentiles.", html)

    def test_partly_failed_run_keeps_its_charts(self):
        html = self._html(BenchmarkConfig(url="http://localhost/"))
        self.assertIn("requests</title>", html)
        self.assertIn("p50:", html)
        self.assertNotIn("Every request failed, so there", html)

    def test_all_failed_run_keeps_the_breakdown_card(self):
        stats = self._stats(total=50, errors=50)
        stats.status_codes.clear()
        stats.status_codes[503] = 50
        for _ in range(5):
            stats.breakdowns.append(
                LatencyBreakdown(dns=0.001, connect=0.002, ttfb=0.003, transfer=0.001)
            )
        html = self._html(BenchmarkConfig(url="http://localhost/"), stats)
        self.assertIn("Latency Breakdown (avg)", html)
        self.assertIn("TTFB", html)

    def test_no_banner_on_a_clean_run(self):
        html = self._html(BenchmarkConfig(url="http://localhost/"))
        self.assertNotIn('class="banner', html)
        self.assertNotIn(">n/a<", html)

    def test_export_errors_one_warning_each(self):
        errors = [
            {"exporter": "otel", "endpoint": "http://c:4318/", "error": "boom"},
            {"exporter": "prometheus", "endpoint": "http://p:9091/", "error": "refused"},
        ]
        html = self._html(BenchmarkConfig(url="http://localhost/"), export_errors=errors)
        self.assertEqual(html.count('<div class="banner yellow">'), 2)
        self.assertIn("otel http://c:4318/: boom", html)
        self.assertIn("prometheus http://p:9091/: refused", html)
        self.assertEqual(html.count("<svg"), 4)
        self.assertNotIn("<table class", html)

    def test_write_output_files_passes_export_errors(self):
        from pywrkr.reporting import _write_output_files

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r.html")
            config = BenchmarkConfig(url="http://localhost/", html_report=path)
            errors = [{"exporter": "otel", "endpoint": "http://c/", "error": "dead"}]
            ok = _write_output_files(
                self._stats(), 1.0, 1, 0.0, config, file=io.StringIO(), export_errors=errors
            )
            self.assertTrue(ok)
            html = pathlib.Path(path).read_text(encoding="utf-8")
        self.assertIn("otel http://c/: dead", html)

    def test_every_value_is_escaped(self):
        from pywrkr.config import Scenario
        from pywrkr.reporting import describe_run_mode

        stats = self._stats()
        stats.http_versions[self.XSS] = 1
        config = BenchmarkConfig(
            url="http://localhost/",
            duration=3.0,
            scenario=Scenario(name=self.XSS),
            tags={self.XSS: self.XSS},
        )
        self.assertIn(self.XSS, describe_run_mode(config))
        errors = [{"exporter": self.XSS, "endpoint": self.XSS, "error": self.XSS}]
        html = self._html(config, stats, export_errors=errors)
        self.assertNotIn(self.XSS, html)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_clean_run_keeps_its_structure(self):
        html = self._html(BenchmarkConfig(url="http://localhost/"))
        self.assertEqual(html.count("<svg"), 4)
        self.assertNotIn("<table class", html)
        self.assertEqual(html.count('<dl class="run-details">'), 1)

    def test_without_config(self):
        d = self._details(generate_gatling_html_report(self._stats(), 10.0, 4))
        self.assertIn("<dt>Connections</dt><dd>4</dd>", d)
        self.assertNotIn("<dt>Mode</dt>", d)
        self.assertNotIn("<dt>Threads</dt>", d)


def _esc(s):
    from html import escape

    return escape(s)


if __name__ == "__main__":
    unittest.main()
