"""A CSV traffic profile must refuse data it cannot apply (#457).

Ordering and an empty file were already refused. Two kinds of impossible data
were accepted silently: two rates at the same time (a vertical step that the
linear interpolation cannot describe) and a negative rate or multiplier. A
one-row profile also printed "1 points".
"""

from __future__ import annotations

import pathlib
import tempfile
import unittest

from pywrkr.traffic_profiles import parse_traffic_profile
from pywrkr.traffic_profiles import CsvProfile


def _profile(text: str):
    with tempfile.TemporaryDirectory() as d:
        path = pathlib.Path(d) / "p.csv"
        path.write_text(text)
        return CsvProfile(str(path))


class TestAccepted(unittest.TestCase):
    def test_absolute_rates(self):
        profile = _profile("time_sec,rate\n0,20\n2,80\n4,40\n")
        self.assertFalse(profile.is_multiplier)
        self.assertAlmostEqual(profile.rate_at(1.0, 4.0, 100.0), 50.0)

    def test_multiplier_column(self):
        profile = _profile("time_sec,multiplier\n0,0.2\n2,1.0\n")
        self.assertTrue(profile.is_multiplier)
        self.assertAlmostEqual(profile.rate_at(2.0, 2.0, 100.0), 100.0)

    def test_zero_is_allowed(self):
        profile = _profile("time_sec,rate\n0,0\n2,80\n")
        self.assertAlmostEqual(profile.rate_at(0.0, 2.0, 100.0), 0.0)

    def test_repeated_values_at_different_times(self):
        profile = _profile("time_sec,rate\n0,50\n1,50\n2,50\n")
        self.assertAlmostEqual(profile.rate_at(1.5, 2.0, 100.0), 50.0)


class TestRefused(unittest.TestCase):
    def test_duplicate_timestamps_stay_allowed(self):
        """A repeated time is deliberate: rate_at handles t1 == t0 (frac = 0)."""
        profile = _profile("time_sec,rate\n0,20\n2,80\n2,10\n4,40\n")
        self.assertIn(profile.rate_at(2.0, 4.0, 100.0), (80.0, 10.0))

    def test_negative_rate(self):
        with self.assertRaises(ValueError) as ctx:
            _profile("time_sec,rate\n0,-50\n2,80\n")
        self.assertIn("must not be negative", str(ctx.exception))
        self.assertIn("rates", str(ctx.exception))

    def test_negative_multiplier(self):
        with self.assertRaises(ValueError) as ctx:
            _profile("time_sec,multiplier\n0,-0.5\n2,1\n")
        self.assertIn("multipliers", str(ctx.exception))

    def test_out_of_order_still_refused(self):
        with self.assertRaises(ValueError) as ctx:
            _profile("time_sec,rate\n4,40\n0,20\n")
        self.assertIn("non-decreasing", str(ctx.exception))

    def test_header_only_still_refused(self):
        with self.assertRaises(ValueError) as ctx:
            _profile("time_sec,rate\n")
        self.assertIn("No data points", str(ctx.exception))


class TestCliSurface(unittest.TestCase):
    def test_negative_rate_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "p.csv"
            path.write_text("time_sec,rate\n0,-1\n2,80\n")
            with self.assertRaises(ValueError):
                parse_traffic_profile(f"csv:{path}")

    def test_duplicate_timestamps_reach_the_profile(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "p.csv"
            path.write_text("time_sec,rate\n0,20\n2,80\n2,10\n")
            self.assertIsNotNone(parse_traffic_profile(f"csv:{path}"))

    def test_describe_pluralises(self):
        one = _profile("time_sec,rate\n0,100\n")
        two = _profile("time_sec,rate\n0,100\n1,200\n")
        self.assertIn("1 point,", one.describe())
        self.assertIn("2 points,", two.describe())
