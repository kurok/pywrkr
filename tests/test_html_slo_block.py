"""The HTML report must carry the SLO verdict (#444).

The terminal prints a threshold table and the JSON records ``thresholds[].passed``,
but the HTML report — the artefact attached to a PR or uploaded as a CI artifact —
contained no trace of the configured thresholds. A run that failed its gate read
as a clean one: 100 % success rate, no failing marker.
"""

from __future__ import annotations

import re
import unittest

from pywrkr.config import BenchmarkConfig, Threshold, WorkerStats
from pywrkr.reporting import generate_gatling_html_report


def _stats(total: int = 100, errors: int = 0, p95: float = 0.05) -> WorkerStats:
    stats = WorkerStats()
    stats.total_requests = total
    stats.errors = errors
    stats.latencies = [p95] * total
    stats.rps_per_second = [float(total)]
    stats.rps_timeline = [[0.0, total]]
    return stats


def _text(html: str) -> str:
    text = re.sub(r"(?s)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"<[^>]+>", " ", text)
    for entity, char in (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"), ("&mdash;", "—"),
                         ("&bull;", "•")):
        text = text.replace(entity, char)
    return re.sub(r"\s+", " ", text)


class TestSloBlock(unittest.TestCase):
    def _report(self, thresholds, *, total=100, errors=0, p95=0.05):
        config = BenchmarkConfig(
            url="http://127.0.0.1:1/",
            connections=1,
            duration=1.0,
            thresholds=thresholds,
        )
        return generate_gatling_html_report(
            _stats(total, errors, p95), 1.0, 1, config
        )

    def test_passing_threshold_is_rendered(self):
        html = self._report([Threshold("p95", "<", 5.0, "p95 < 5s")])
        text = _text(html)
        self.assertIn("SLO Thresholds", text)
        self.assertIn("p95 < 5s", text)
        self.assertIn("PASS", text)
        self.assertIn("All 1 threshold(s) passed", text)

    def test_breached_threshold_is_rendered(self):
        html = self._report([Threshold("p95", "<", 0.01, "p95 < 10ms")])
        text = _text(html)
        self.assertIn("p95 < 10ms", text)
        self.assertIn("FAIL", text)
        self.assertIn("1 of 1 threshold(s) failed", text)
        # The measured value is there, in the metric's own unit.
        self.assertIn("50.00ms", text)

    def test_multiple_thresholds_counted(self):
        html = self._report(
            [Threshold("p95", "<", 5.0, "p95 < 5s"),
             Threshold("error_rate", "<", 1.0, "error_rate < 1%"),
             Threshold("rps", ">", 1e9, "rps > 1000000000")]
        )
        text = _text(html)
        self.assertIn("1 of 3 threshold(s) failed", text)
        self.assertEqual(text.count("PASS"), 2)
        self.assertEqual(text.count("FAIL"), 1)

    def test_unmeasurable_metric_says_not_measured(self):
        html = self._report([Threshold("p95", "<", 5.0, "p95 < 5s")], total=0)
        self.assertIn("not measured", _text(html))

    def test_no_thresholds_means_no_block(self):
        html = self._report([])
        self.assertNotIn("SLO Thresholds", _text(html))

    def test_step_threshold_keeps_its_expression(self):
        html = self._report([Threshold("p95", "<", 5.0, "step:login p95 < 5s", step="login")])
        self.assertIn("step:login p95 < 5s", _text(html))

    def test_expression_is_html_escaped(self):
        html = self._report([Threshold("error_rate", "<", 1.0, "error_rate < 1% & <script>")])
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
