"""`summary` must gate a --url-file result per endpoint (#459).

The top-level document of a `--url-file` run deliberately has no latency fields
(they differ per endpoint), so evaluating thresholds there found nothing: every
latency threshold reported "not measured" and a passing multi-URL run could
never pass `summary` or the GitHub Action that calls it.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from io import StringIO
from unittest.mock import patch

import pytest

from pywrkr.ci import endpoint_outcomes, load_results, render_markdown, summary_outputs
from pywrkr.config import Threshold, WorkerStats
from pywrkr.main import _build_summary_parser, _run_summary
from pywrkr.multi_types import MultiUrlResult
from pywrkr.reporting import build_multi_url_json


def _endpoint(
    p95: float,
    *,
    errors: int = 0,
    total: int = 100,
    url: str = "http://h/",
    method: str = "GET",
    index: int = 1,
    seconds: float = 2.0,
    rps: float = 48.0,
    **extra,
) -> dict:
    return {
        "index": index,
        "method": method,
        "url": url,
        "duration_sec": seconds,
        "total_bytes": total * 100,
        "transfer_per_sec_bytes": total * 100 / seconds,
        "schema_version": 1,
        "total_requests": total,
        "total_errors": errors,
        "successful_requests": total - errors,
        "requests_per_sec": rps,
        "percentiles": {"p50": p95 * 0.9, "p95": p95, "p99": p95 * 1.1},
        "latency": {"min": 0.001, "max": p95, "mean": p95, "median": p95, "stdev": 0.001},
        "config": {"mode": "duration", "connections": 2, "duration": 2.0, "url_host": "h"},
        **extra,
    }


def _multi(*endpoints: dict) -> dict:
    endpoints = tuple(dict(e, index=i) for i, e in enumerate(endpoints, 1))
    return {
        "schema_version": 1,
        "mode": "multi_url",
        "endpoint_count": len(endpoints),
        "total_requests": sum(e.get("total_requests", 0) for e in endpoints),
        "total_errors": sum(e.get("total_errors", 0) for e in endpoints),
        "config": {"mode": "duration", "connections": 2, "duration": 2.0},
        "endpoints": list(endpoints),
    }


SLOW = Threshold("p95", "<", 0.1, "p95 < 100ms")
FAST = Threshold("p95", "<", 5.0, "p95 < 5s")


class TestEndpointOutcomes(unittest.TestCase):
    def test_each_endpoint_is_evaluated_on_its_own_numbers(self):
        results = _multi(_endpoint(0.2, url="http://h/slow"), _endpoint(0.02, url="http://h/fast"))
        rows = endpoint_outcomes(results, [SLOW])
        self.assertEqual(
            [label for label, _ in rows], ["#1 GET http://h/slow", "#2 GET http://h/fast"]
        )
        slow, fast = rows[0][1][0], rows[1][1][0]
        self.assertAlmostEqual(slow.actual, 0.2)
        self.assertAlmostEqual(fast.actual, 0.02)
        self.assertFalse(slow.passed)
        self.assertTrue(fast.passed)

    def test_a_run_where_every_endpoint_passes_has_no_failures(self):
        results = _multi(_endpoint(0.02), _endpoint(0.03))
        outcomes = [o for _, rows in endpoint_outcomes(results, [FAST]) for o in rows]
        self.assertTrue(all(o.passed for o in outcomes))
        self.assertIsNotNone(outcomes[0].actual)

    def test_aggregate_file_still_reports_not_measured(self):
        """Documents the bug: on the top-level doc there is nothing to read."""
        from pywrkr.ci import evaluate_from_results

        results = _multi(_endpoint(0.02))
        self.assertIsNone(evaluate_from_results(results, [FAST])[0].actual)


class TestMarkdown(unittest.TestCase):
    def test_per_endpoint_table_names_the_failing_endpoint(self):
        results = _multi(_endpoint(0.2, url="http://h/slow"), _endpoint(0.02, url="http://h/fast"))
        rows = endpoint_outcomes(results, [SLOW])
        outcomes = [o for _, block in rows for o in block]
        text = render_markdown(results, outcomes, endpoint_rows=rows)
        self.assertIn("### Thresholds per endpoint", text)
        self.assertIn("`#1 GET http://h/slow`", text)
        self.assertIn("❌ **fail**", text)
        self.assertIn("**Failed:** 1 of 2 endpoint(s) breached a threshold", text)
        self.assertIn("`#1 GET http://h/slow`", text.splitlines()[-1])
        self.assertEqual(text.count("**Failed:**") + text.count("**Passed:**"), 1)
        # The unattributed flat list is gone.
        self.assertNotIn("### Thresholds\n", text)

    def test_all_green_message(self):
        results = _multi(_endpoint(0.02, url="http://h/a"), _endpoint(0.03, url="http://h/b"))
        rows = endpoint_outcomes(results, [FAST])
        outcomes = [o for _, block in rows for o in block]
        text = render_markdown(results, outcomes, endpoint_rows=rows)
        self.assertIn("**Passed:** all checks green on 2 endpoint(s).", text)

    def test_github_output_reports_the_worst_endpoint(self):
        results = _multi(_endpoint(0.2, url="http://h/slow"), _endpoint(0.02, url="http://h/fast"))
        outcomes = [o for _, block in endpoint_outcomes(results, [FAST]) for o in block]
        out = summary_outputs(results, outcomes)
        # p95 was empty before: the top level has no latency fields.
        self.assertNotEqual(out["p95"], "")
        self.assertAlmostEqual(float(out["p95"]), 0.2)
        self.assertEqual(out["total_requests"], "200")

    def test_markdown_rows_show_the_worst_latency(self):
        results = _multi(_endpoint(0.2, url="http://h/slow"), _endpoint(0.02, url="http://h/fast"))
        text = render_markdown(results, (), endpoint_rows=None)
        self.assertIn("| Latency p95 |", text)
        self.assertIn("200.00ms", text)

    def test_github_output_passed_is_false_when_one_endpoint_fails(self):
        results = _multi(_endpoint(0.2, url="http://h/slow"), _endpoint(0.02, url="http://h/fast"))
        rows = endpoint_outcomes(results, [SLOW])
        outcomes = [o for _, block in rows for o in block]
        self.assertEqual(summary_outputs(results, outcomes)["passed"], "false")

    def test_single_url_keeps_the_flat_list(self):
        results = _endpoint(0.02)
        outcomes = [
            o
            for _, block in [(None, endpoint_outcomes(_multi(results), [FAST])[0][1])]
            for o in block
        ]
        text = render_markdown(results, outcomes)
        self.assertIn("### Thresholds\n", text)
        self.assertNotIn("per endpoint", text)


class TestNoThresholds(unittest.TestCase):
    def test_a_recorded_verdict_is_not_reused(self):
        """Without --threshold a multi-URL summary only reports, like a single run (#459)."""
        recorded = _endpoint(
            0.2,
            thresholds=[
                {
                    "expression": "p95 < 100ms",
                    "metric": "p95",
                    "operator": "<",
                    "value": 0.1,
                    "actual": 0.2,
                    "passed": False,
                }
            ],
        )
        rows = endpoint_outcomes(_multi(recorded), [])
        self.assertEqual(
            [(label, outcomes) for label, outcomes in rows], [("#1 GET http://h/", [])]
        )

    def test_no_thresholds_renders_no_threshold_table_and_one_line(self):
        results = _multi(_endpoint(0.2, url="http://h/a"), _endpoint(0.02, url="http://h/b"))
        text = render_markdown(results, [], endpoint_rows=endpoint_outcomes(results, []))
        self.assertNotIn("Thresholds per endpoint", text)
        self.assertNotIn("**Passed:**", text)
        self.assertNotIn("**Failed:**", text)
        self.assertIn("_No thresholds or baseline configured — reporting only._", text)
        self.assertIn("### Endpoints", text)


class TestLabelsAndRows(unittest.TestCase):
    def test_labels_tell_two_methods_on_one_path_apart(self):
        results = _multi(
            _endpoint(0.2, url="http://h/x", method="GET"),
            _endpoint(0.2, url="http://h/x", method="POST"),
        )
        labels = [label for label, _ in endpoint_outcomes(results, [FAST])]
        self.assertEqual(labels, ["#1 GET http://h/x", "#2 POST http://h/x"])

    def test_header_names_the_endpoints_and_total_requests(self):
        results = _multi(_endpoint(0.02, total=7000), _endpoint(0.03, total=7917))
        header = render_markdown(results).splitlines()[2]
        self.assertIn("`2 endpoints`", header)
        self.assertIn("`14,917 requests`", header)
        self.assertNotIn("`duration`", header)

    def test_per_endpoint_table_without_thresholds(self):
        results = _multi(
            _endpoint(0.2, errors=5, url="http://h/a", method="POST", rps=40.0),
            _endpoint(0.02, url="http://h/b"),
        )
        text = render_markdown(results)
        self.assertIn("| # | Method | URL | Requests | Error rate | Latency p95 | Throughput", text)
        self.assertIn("| 1 | POST | `http://h/a` | 100 | 5.00% | 200.00ms | 40.00 |", text)
        self.assertIn("| 2 | GET | `http://h/b` | 100 | 0.00% | 20.00ms | 48.00 |", text)

    def test_per_endpoint_table_with_thresholds_too(self):
        results = _multi(_endpoint(0.2), _endpoint(0.02, url="http://h/b"))
        rows = endpoint_outcomes(results, [SLOW])
        text = render_markdown(results, [o for _, b in rows for o in b], endpoint_rows=rows)
        self.assertIn("### Endpoints", text)
        self.assertIn("### Thresholds per endpoint", text)

    def test_worst_endpoint_and_all_endpoint_rows_are_labelled(self):
        results = _multi(
            _endpoint(0.2, errors=100, total=100, url="http://h/dead"),
            _endpoint(0.02, total=900, url="http://h/ok"),
        )
        text = render_markdown(results)
        self.assertIn("| Latency p95 (worst endpoint) | 200.00ms |", text)
        self.assertIn("| Latency p50 (worst endpoint) |", text)
        self.assertIn("| Latency max (worst endpoint) |", text)
        # 100 errors in 1000 requests, not the dead endpoint's 100%.
        self.assertIn("| Error rate (errors / requests, all endpoints) | 10.00% |", text)
        self.assertIn("| Throughput (req/s, all endpoints) |", text)
        self.assertEqual(summary_outputs(results, [])["error_rate"], "10.0000")

    def test_percentile_sample_note_survives_in_the_endpoint_table(self):
        results = _multi(_endpoint(0.02))
        tail = Threshold("p99.99", "<", 1.0, "p99.99 < 1s")
        rows = endpoint_outcomes(results, [tail])
        text = render_markdown(results, [o for _, b in rows for o in b], endpoint_rows=rows)
        self.assertIn("not measured", text)
        self.assertIn("Note: p99.99 is recorded only for runs with at least", text)


class TestThroughput(unittest.TestCase):
    def test_rate_is_total_requests_over_summed_durations(self):
        # Two endpoints run one after the other: 2 x 5589 requests in 2 x 1 s.
        results = _multi(
            _endpoint(0.01, total=5589, seconds=1.0, rps=5589.0),
            _endpoint(0.01, total=5589, seconds=1.0, rps=5589.0),
        )
        out = summary_outputs(results, [])
        self.assertEqual(out["rps"], "5589.00")  # not 11178
        self.assertEqual(out["total_requests"], "11178")

    def test_unequal_durations_are_weighted_by_time(self):
        results = _multi(
            _endpoint(0.01, total=1000, seconds=1.0), _endpoint(0.01, total=1000, seconds=3.0)
        )
        self.assertEqual(summary_outputs(results, [])["rps"], "500.00")

    def test_transfer_rate_is_total_bytes_over_summed_durations(self):
        from pywrkr.ci import _multi_url_metric

        results = _multi(
            _endpoint(0.01, total=100, seconds=1.0), _endpoint(0.01, total=300, seconds=3.0)
        )
        # 100*100 + 300*100 bytes in 4 s.
        self.assertAlmostEqual(_multi_url_metric(results, "transfer_rate"), 10000.0)

    def test_a_missing_duration_leaves_the_rate_empty(self):
        endpoint = _endpoint(0.01)
        del endpoint["duration_sec"]
        self.assertEqual(summary_outputs(_multi(endpoint), [])["rps"], "")


def _load_legacy_results(tmp_path, *endpoints: dict) -> dict:
    path = tmp_path / "results.json"
    path.write_text(json.dumps({"mode": "multi_url", "endpoints": endpoints}), encoding="utf-8")
    return load_results(str(path))


def test_partial_error_counts_are_unknown_in_the_summary(tmp_path):
    results = _load_legacy_results(
        tmp_path,
        {"url": "http://h/a", "total_requests": 1, "total_errors": 1, "duration_sec": 1},
        {"url": "http://h/b", "total_requests": 99, "duration_sec": 3},
    )
    threshold = Threshold("error_rate", "<=", 100, "error_rate <= 100%")
    rows = endpoint_outcomes(results, [threshold])
    outcomes = [outcome for _, block in rows for outcome in block]
    outputs = summary_outputs(results, outcomes)
    report = render_markdown(results, outcomes, endpoint_rows=rows)

    assert outputs["error_rate"] == ""
    assert "| Errors |" not in report
    assert "| Error rate (errors / requests, all endpoints) |" not in report
    assert outputs["total_requests"] == "100"
    assert outputs["rps"] == "25.00"
    assert "| Requests | 100 |" in report
    assert "| Throughput (req/s, all endpoints) | 25.00 |" in report
    assert "`http://h/a` | 1 | 100.00% |" in report
    assert "`http://h/b` | 99 | n/a |" in report
    assert [(o.actual, o.passed) for o in outcomes] == [(100.0, True), (None, False)]
    assert outputs["passed"] == "false"


@pytest.mark.parametrize(
    "first_endpoint",
    [{"total_requests": 4, "total_errors": 1}, {"total_requests": 0}],
    ids=["recorded", "all-idle-and-missing"],
)
def test_legacy_idle_endpoint_without_errors(tmp_path, first_endpoint):
    results = _load_legacy_results(tmp_path, first_endpoint, {"total_requests": 0})
    endpoint_outcomes(results, None)

    outputs = summary_outputs(results, [])
    report = render_markdown(results)

    if "total_errors" in first_endpoint:
        assert outputs["error_rate"] == "25.0000"
        assert "| Errors | 1 |" in report
        assert "| Error rate (errors / requests, all endpoints) | 25.00% |" in report
    else:
        assert outputs["error_rate"] == ""
        assert "| Errors |" not in report
        assert "| Error rate (errors / requests, all endpoints) |" not in report


def test_idle_legacy_endpoint_without_byte_count_makes_byte_metrics_unknown(tmp_path):
    from pywrkr.ci import _multi_url_metric

    results = _load_legacy_results(
        tmp_path,
        {"total_requests": 1, "total_bytes": 400, "duration_sec": 1},
        {"total_requests": 0, "duration_sec": 1},
    )
    endpoint_outcomes(results, None)

    assert _multi_url_metric(results, "total_bytes") is None
    assert _multi_url_metric(results, "transfer_rate") is None


@pytest.mark.parametrize(
    ("measured_duration", "output_rps", "markdown_rps"),
    [(0.0004, "2500.00", "2,500.00"), (0.0014, "714.29", "714.29")],
    ids=["sub-millisecond", "fractional-milliseconds"],
)
def test_built_multi_url_summary_uses_full_measured_duration(
    measured_duration: float, output_rps: str, markdown_rps: str
) -> None:
    endpoint = MultiUrlResult(
        url="http://h/a",
        method="GET",
        stats=WorkerStats(total_requests=1),
        duration=0.01,
        exit_code=0,
        measured_duration=measured_duration,
    )
    results = json.loads(json.dumps(build_multi_url_json([endpoint])))

    assert summary_outputs(results, [])["rps"] == output_rps
    assert f"| Throughput (req/s, all endpoints) | {markdown_rps} |" in render_markdown(results)


class TestRunSummaryOnMultiUrlFile(unittest.TestCase):
    """The `pywrkr summary` entry point on a --url-file file: the exit code (#459)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.results = os.path.join(self.dir, "multi.json")
        self.github_output = os.path.join(self.dir, "out.txt")
        with open(self.results, "w", encoding="utf-8") as handle:
            json.dump(
                _multi(_endpoint(0.2, url="http://h/slow"), _endpoint(0.02, url="http://h/fast")),
                handle,
            )

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, *argv):
        args = _build_summary_parser().parse_args(
            [self.results, "--github-output", self.github_output, *argv]
        )
        with patch("sys.stdout", new_callable=StringIO) as out:
            try:
                _run_summary(args)
            except SystemExit as exc:
                return exc.code, out.getvalue()
        return 0, out.getvalue()

    def _github_output(self):
        with open(self.github_output, encoding="utf-8") as handle:
            return dict(line.rstrip("\n").split("=", 1) for line in handle if "=" in line)

    def test_passing_threshold_exits_zero(self):
        code, out = self._run("--threshold", "p95 < 5s")
        self.assertEqual(code, 0)
        self.assertIn("**Passed:** all checks green on 2 endpoint(s).", out)
        self.assertEqual(self._github_output()["passed"], "true")

    def test_failing_endpoint_exits_two_and_is_named(self):
        code, out = self._run("--threshold", "p95 < 100ms")
        self.assertEqual(code, 2)
        self.assertIn("`#1 GET http://h/slow`", out)
        self.assertEqual(self._github_output()["passed"], "false")

    def test_no_threshold_reports_only_and_exits_zero(self):
        code, out = self._run()
        self.assertEqual(code, 0)
        self.assertIn("reporting only", out)
        self.assertEqual(self._github_output()["passed"], "true")

    def test_recorded_failure_is_not_reused_without_a_threshold(self):
        with open(self.results, encoding="utf-8") as handle:
            doc = json.load(handle)
        doc["endpoints"][0]["thresholds"] = [
            {
                "expression": "p95 < 100ms",
                "metric": "p95",
                "operator": "<",
                "value": 0.1,
                "actual": 0.2,
                "passed": False,
            }
        ]
        with open(self.results, "w", encoding="utf-8") as handle:
            json.dump(doc, handle)
        self.assertEqual(self._run()[0], 0)
