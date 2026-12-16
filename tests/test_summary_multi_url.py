"""`summary` must gate a --url-file result per endpoint (#459).

The top-level document of a `--url-file` run deliberately has no latency fields
(they differ per endpoint), so evaluating thresholds there found nothing: every
latency threshold reported "not measured" and a passing multi-URL run could
never pass `summary` or the GitHub Action that calls it.
"""

from __future__ import annotations

import json
import unittest

from pywrkr.ci import endpoint_outcomes, render_markdown, summary_outputs
from pywrkr.config import Threshold


def _endpoint(p95: float, *, errors: int = 0, total: int = 100, url: str = "http://h/") -> dict:
    return {
        "url": url,
        "schema_version": 1,
        "total_requests": total,
        "total_errors": errors,
        "successful_requests": total - errors,
        "requests_per_sec": 48.0,
        "percentiles": {"p50": p95 * 0.9, "p95": p95, "p99": p95 * 1.1},
        "latency": {"min": 0.001, "max": p95, "mean": p95, "median": p95, "stdev": 0.001},
        "config": {"mode": "duration", "connections": 2, "duration": 2.0, "url_host": "h"},
    }


def _multi(*endpoints: dict) -> dict:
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
        self.assertEqual([label for label, _ in rows], ["http://h/slow", "http://h/fast"])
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

    def test_run_recorded_verdicts_are_reused(self):
        recorded = {
            "url": "http://h/x",
            "total_requests": 1,
            "thresholds": [
                {
                    "expression": "p95 < 100ms",
                    "metric": "p95",
                    "operator": "<",
                    "value": 0.1,
                    "actual": 0.2,
                    "passed": False,
                }
            ],
        }
        rows = endpoint_outcomes(_multi(recorded), [])
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0][1][0].passed)
        self.assertAlmostEqual(rows[0][1][0].actual, 0.2)


class TestMarkdown(unittest.TestCase):
    def test_per_endpoint_table_names_the_failing_endpoint(self):
        results = _multi(_endpoint(0.2, url="http://h/slow"), _endpoint(0.02, url="http://h/fast"))
        rows = endpoint_outcomes(results, [SLOW])
        outcomes = [o for _, block in rows for o in block]
        text = render_markdown(results, outcomes, endpoint_rows=rows)
        self.assertIn("### Thresholds per endpoint", text)
        self.assertIn("`http://h/slow`", text)
        self.assertIn("❌ **fail**", text)
        self.assertIn("**Failed:** 1 of 2 endpoint(s) breached a threshold", text)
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
