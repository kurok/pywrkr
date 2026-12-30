"""A CSV traffic profile must refuse data it cannot apply (#457).

Ordering and an empty file were already refused. A negative, NaN or infinite
rate or multiplier and a NaN or infinite time were accepted silently (NaN even
switched the rate limiter off). A repeated time is accepted and documented as a
step. A one-row profile also printed "1 points".
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

from pywrkr import main as pywrkr_main
from pywrkr.distributed import _deserialize_traffic_profile
from pywrkr.traffic_profiles import CsvProfile, parse_traffic_profile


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

    def test_a_byte_order_mark_changes_nothing(self):
        for text in ("0,200\n1,0\n", "time_sec,multiplier\n0,0.2\n2,1.0\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as d:
                path = pathlib.Path(d) / "p.csv"
                path.write_text(text, encoding="utf-8-sig")
                profile = CsvProfile(str(path))
                self.assertEqual(profile.points, _profile(text).points)
                self.assertEqual(len(profile.points), 2)
                self.assertEqual(profile.is_multiplier, "multiplier" in text)

    def test_zero_is_allowed(self):
        profile = _profile("time_sec,rate\n0,0\n2,80\n")
        self.assertAlmostEqual(profile.rate_at(0.0, 2.0, 100.0), 0.0)

    def test_repeated_values_at_different_times(self):
        profile = _profile("time_sec,rate\n0,50\n1,50\n2,50\n")
        self.assertAlmostEqual(profile.rate_at(1.5, 2.0, 100.0), 50.0)

    def test_duplicate_timestamps_are_a_step(self):
        # Two rows at t=2 (80 then 10): the rate interpolates toward the first
        # row until t=2, and from t=2 on the last row applies.
        profile = _profile("time_sec,rate\n0,20\n2,80\n2,10\n4,40\n")
        self.assertAlmostEqual(profile.rate_at(1.999, 4.0, 100.0), 80.0, delta=0.1)
        self.assertEqual(profile.rate_at(2.0, 4.0, 100.0), 10.0)
        self.assertAlmostEqual(profile.rate_at(3.0, 4.0, 100.0), 25.0)

    def test_middle_rows_of_a_repeated_time_are_ignored(self):
        profile = _profile("time_sec,rate\n0,20\n2,80\n2,50\n2,10\n4,40\n")
        self.assertEqual(profile.rate_at(2.0, 4.0, 100.0), 10.0)

    def test_a_repeated_first_time_also_takes_the_last_row(self):
        # Before the fix the first row applied at exactly t=0.
        profile = _profile("time_sec,rate\n0,100\n0,10\n4,50\n")
        self.assertEqual(profile.rate_at(0.0, 4.0, 100.0), 10.0)
        self.assertAlmostEqual(profile.rate_at(2.0, 4.0, 100.0), 30.0)


class TestFirstRow(unittest.TestCase):
    def test_leading_blank_line_before_header(self):
        profile = _profile("\ntime_sec,multiplier\n0,0.5\n10,1.0\n")
        self.assertTrue(profile.is_multiplier)
        self.assertEqual(profile.points, [(0.0, 0.5), (10.0, 1.0)])

    def test_blank_data_lines_preserve_points_and_physical_line_numbers(self):
        profile = _profile("\n0,10\n\n2,20\n")
        self.assertEqual(profile.points, [(0.0, 10.0), (2.0, 20.0)])

        with self.assertRaisesRegex(ValueError, r"line 4"):
            _profile("\n0,10\n\nbad,20\n")

    def test_quoted_whitespace_single_column_is_not_blank(self):
        with self.assertRaisesRegex(ValueError, r"at least two columns .*line 2"):
            _profile('\n" "\n0,10\n')

    def test_a_damaged_point_is_not_taken_for_a_header(self):
        for row in ("O,10", ",10", "0s,10"):
            with (
                self.subTest(row=row),
                self.assertRaisesRegex(ValueError, r"Invalid time .*p\.csv \(line 1\)"),
            ):
                _profile(f"{row}\n1,20\n2,30\n")

    def test_a_file_that_is_not_utf8_is_named(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "p.csv"
            path.write_bytes(b"\xff\xfe0\x00,\x001\x00")
            with self.assertRaisesRegex(ValueError, r"CSV traffic profile .*p\.csv: not UTF-8"):
                CsvProfile(str(path))


class TestRefused(unittest.TestCase):
    def test_malformed_single_column_row_refused(self):
        for contents, line in (("time_sec,rate\n0,100\n5\n10,200\n", 3), ("5\n10,200\n", 1)):
            with (
                self.subTest(contents=contents),
                self.assertRaisesRegex(ValueError, rf"at least two columns .*line {line}"),
            ):
                _profile(contents)

    def test_negative_rate(self):
        with self.assertRaises(ValueError) as ctx:
            _profile("time_sec,rate\n0,-50\n2,80\n")
        msg = str(ctx.exception)
        self.assertIn("rate must not be negative", msg)
        self.assertIn("p.csv", msg)
        self.assertIn("line 2", msg)
        self.assertIn("-50", msg)

    def test_negative_multiplier(self):
        with self.assertRaises(ValueError) as ctx:
            _profile("time_sec,multiplier\n0,-0.5\n2,1\n")
        msg = str(ctx.exception)
        self.assertIn("multiplier must not be negative", msg)
        self.assertIn("line 2", msg)
        self.assertIn("-0.5", msg)

    def test_non_finite_rates(self):
        for bad in ("nan", "inf", "-inf", "1e400"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as ctx:
                    _profile(f"time_sec,rate\n0,{bad}\n2,20\n")
                msg = str(ctx.exception)
                self.assertIn("finite", msg)
                self.assertIn("line 2", msg)

    def test_non_finite_multiplier(self):
        with self.assertRaises(ValueError) as ctx:
            _profile("time_sec,multiplier\n0,1\n2,nan\n")
        self.assertIn("multiplier must be finite", str(ctx.exception))
        self.assertIn("line 3", str(ctx.exception))

    def test_non_finite_time(self):
        for bad in ("nan", "inf"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as ctx:
                    _profile(f"time_sec,rate\n0,10\n{bad},20\n")
                self.assertIn("time must be finite", str(ctx.exception))
                self.assertIn("line 3", str(ctx.exception))

    def test_out_of_order_still_refused(self):
        with self.assertRaises(ValueError) as ctx:
            _profile("time_sec,rate\n4,40\n0,20\n")
        self.assertIn("non-decreasing", str(ctx.exception))

    def test_header_only_still_refused(self):
        with self.assertRaises(ValueError) as ctx:
            _profile("time_sec,rate\n")
        self.assertIn("No data points", str(ctx.exception))


class TestWorkerAndLibraryPath(unittest.TestCase):
    """CsvProfile.from_points (used by a worker) applies the same checks."""

    def test_from_points_refuses_negative(self):
        with self.assertRaises(ValueError) as ctx:
            CsvProfile.from_points("m.csv", [(0.0, -5.0), (2.0, 10.0)], False)
        self.assertIn("must not be negative", str(ctx.exception))

    def test_from_points_refuses_decreasing_times(self):
        with self.assertRaisesRegex(ValueError, "non-decreasing"):
            CsvProfile.from_points("m.csv", [(0.0, 1.0), (2.0, 2.0), (1.0, 3.0)], True)

    def test_deserialize_refuses_decreasing_times(self):
        data = {
            "kind": "csv",
            "filepath": "m.csv",
            "points": [[0.0, 1.0], [2.0, 2.0], [1.0, 3.0]],
            "is_multiplier": True,
        }
        with self.assertRaisesRegex(ValueError, "non-decreasing"):
            _deserialize_traffic_profile(data)

    def test_deserialize_refuses_negative_and_nan(self):
        for bad in (-5.0, float("nan"), float("inf")):
            with self.subTest(bad=bad):
                data = {
                    "kind": "csv",
                    "filepath": "m.csv",
                    "points": [[0.0, bad], [2.0, 10.0]],
                    "is_multiplier": False,
                }
                with self.assertRaises(ValueError):
                    _deserialize_traffic_profile(data)

    def test_deserialize_accepts_good_points(self):
        data = {"kind": "csv", "filepath": "m.csv", "points": [[0, 1], [2, 10]]}
        self.assertIsNotNone(_deserialize_traffic_profile(data))


class TestCliSurface(unittest.TestCase):
    def test_negative_rate_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "p.csv"
            path.write_text("time_sec,rate\n0,-50\n2,80\n")
            argv = [
                "pywrkr",
                "http://127.0.0.1:9/",
                "--traffic-profile",
                f"csv:{path}",
                "--rate",
                "100",
                "-d",
                "1",
            ]
            err = io.StringIO()
            with (
                patch.object(sys, "argv", argv),
                contextlib.redirect_stderr(err),
                self.assertRaises(SystemExit) as ctx,
            ):
                pywrkr_main.main()
            self.assertEqual(ctx.exception.code, 64)
            self.assertIn("must not be negative", err.getvalue())
            self.assertIn("line 2", err.getvalue())
            self.assertIn("-50", err.getvalue())

    def test_negative_rate_is_refused_by_parse(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "p.csv"
            path.write_text("time_sec,rate\n0,-1\n2,80\n")
            with self.assertRaises(ValueError):
                parse_traffic_profile(f"csv:{path}")

    def test_describe_pluralises(self):
        one = _profile("time_sec,rate\n0,100\n")
        two = _profile("time_sec,rate\n0,100\n1,200\n")
        self.assertIn("1 point,", one.describe())
        self.assertIn("2 points,", two.describe())
