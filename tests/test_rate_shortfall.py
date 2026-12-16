"""A --rate run that misses its target must say so (#451).

`--rate` promises a controlled rate, but when the target cannot be sustained the
run exited 0 and printed `Target RPS` and `Requests/sec` as two unrelated lines
with no verdict — 41.5 rps against a target of 200 read like a normal run.
"""

from __future__ import annotations

import io
import unittest

from pywrkr.config import BenchmarkConfig, Threshold, WorkerStats
from pywrkr.reporting import (
    RATE_SHORTFALL_RATIO,
    build_results_dict,
    print_results,
    rate_shortfall,
)


def _stats(total: int = 100, duration: float = 2.0) -> WorkerStats:
    stats = WorkerStats()
    stats.total_requests = total
    stats.errors = 0
    stats.latencies = [0.05] * total
    stats.rps_per_second = [float(total) // 2] * 2
    stats.rps_timeline = [[0.0, total]]
    return stats


class TestHelper(unittest.TestCase):
    def test_shortfall_is_a_percentage_of_the_target(self):
        self.assertAlmostEqual(rate_shortfall(200.0, 41.5), 79.25, places=2)

    def test_meeting_or_beating_the_target_is_zero(self):
        self.assertEqual(rate_shortfall(100.0, 100.0), 0.0)
        self.assertEqual(rate_shortfall(100.0, 150.0), 0.0)

    def test_zero_target_is_not_a_division_by_zero(self):
        self.assertEqual(rate_shortfall(0.0, 50.0), 0.0)

    def test_threshold_is_the_documented_tolerance(self):
        self.assertEqual(RATE_SHORTFALL_RATIO, 0.9)


class TestResultsDict(unittest.TestCase):
    def _results(self, total, duration, rate):
        config = BenchmarkConfig(
            url="http://127.0.0.1:1/", connections=4, duration=duration, rate=rate
        )
        return build_results_dict(_stats(total, duration), duration, 4, config)

    def test_records_target_and_achieved(self):
        results = self._results(100, 2.0, 200.0)
        self.assertEqual(results["target_rps"], 200.0)
        self.assertAlmostEqual(results["rate_achieved"], results["requests_per_sec"])
        self.assertGreater(results["rate_shortfall_pct"], 0)

    def test_no_rate_means_no_rate_fields(self):
        config = BenchmarkConfig(url="http://127.0.0.1:1/", connections=4, duration=2.0)
        results = build_results_dict(_stats(), 2.0, 4, config)
        for key in ("target_rps", "rate_achieved", "rate_shortfall_pct"):
            self.assertNotIn(key, results)


class TestConsole(unittest.TestCase):
    def _print(self, total, rate):
        config = BenchmarkConfig(
            url="http://127.0.0.1:1/", connections=4, duration=2.0, rate=rate
        )
        out = io.StringIO()
        print_results(_stats(total, 2.0), 2.0, 4, 0.0, config, file=out)
        return out.getvalue()

    def test_prints_actual_against_target(self):
        text = self._print(100, 50.0)
        self.assertIn("Target RPS:", text)
        self.assertIn("Actual RPS:", text)

    def test_warns_when_the_target_is_missed(self):
        text = self._print(20, 500.0)  # 10 rps achieved against 500
        self.assertIn("WARNING", text)
        self.assertIn("not sent", text)
        self.assertIn("--connections", text)

    def test_no_warning_when_the_target_is_met(self):
        text = self._print(200, 100.0)  # 100 rps achieved against 100
        self.assertNotIn("WARNING", text)

    def test_no_actual_line_without_rate(self):
        config = BenchmarkConfig(url="http://127.0.0.1:1/", connections=4, duration=2.0)
        out = io.StringIO()
        print_results(_stats(), 2.0, 4, 0.0, config, file=out)
        self.assertNotIn("Actual RPS:", out.getvalue())
