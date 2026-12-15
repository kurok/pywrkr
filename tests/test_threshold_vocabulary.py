"""--threshold and --fail-on share one metric vocabulary (#392)."""

from __future__ import annotations

import unittest

from pywrkr.compare import _ALIASES, _METRICS, _PERCENT, _SECONDS, _STEP_METRIC_FIELDS, metric_unit
from pywrkr.reporting import _STEP_THRESHOLD_NAMES, parse_threshold

_SAMPLE_VALUE = {_SECONDS: "5ms", _PERCENT: "5%"}


def _expr(name: str) -> str:
    return f"{name} < {_SAMPLE_VALUE.get(metric_unit(name), '5')}"


class TestVocabularyInSync(unittest.TestCase):
    def test_every_fail_on_metric_parses_as_a_threshold(self):
        for name in _METRICS:
            with self.subTest(metric=name):
                self.assertEqual(parse_threshold(_expr(name)).metric, name)

    def test_every_alias_parses_and_resolves(self):
        for alias, canonical in _ALIASES.items():
            with self.subTest(alias=alias):
                self.assertEqual(parse_threshold(_expr(alias)).metric, canonical)

    def test_every_recorded_step_field_is_a_step_threshold_name(self):
        # p75 and p90 are accepted in the step form but a step block does not
        # record them, so they read as not measured; that predates #392.
        self.assertLessEqual(set(_STEP_METRIC_FIELDS) | {"error_rate"}, set(_STEP_THRESHOLD_NAMES))

    def test_every_step_name_is_a_valid_aggregate_name(self):
        for name in _STEP_THRESHOLD_NAMES:
            with self.subTest(metric=name):
                self.assertIn(name, _METRICS)
                parse_threshold(f"step:checkout {_expr(name)}")
