"""Tests for action/check_baseline.py."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from action.check_baseline import validate_baseline_paths


class TestCheckBaseline(unittest.TestCase):
    def test_same_file_for_baseline_and_save_baseline_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = str(Path(tmp) / "baseline.json")
            err = validate_baseline_paths(p, p, str(Path(tmp) / "results.json"))
            self.assertIsNotNone(err)
            self.assertIn("save-baseline", err)

    def test_same_file_for_baseline_and_results_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = str(Path(tmp) / "results.json")
            err = validate_baseline_paths(p, "", p)
            self.assertIsNotNone(err)
            self.assertIn("results-file", err)

    def test_glob_matching_save_baseline_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "perf"
            base.mkdir()
            target = base / "baseline.json"
            target.write_text("{}", encoding="utf-8")
            err = validate_baseline_paths(str(base / "*.json"), str(target), str(Path(tmp) / "out.json"))
            self.assertIsNotNone(err)
            self.assertIn("save-baseline", err)

    def test_distinct_files_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            err = validate_baseline_paths(
                str(Path(tmp) / "baseline.json"),
                str(Path(tmp) / "next-baseline.json"),
                str(Path(tmp) / "results.json"),
            )
            self.assertIsNone(err)


if __name__ == "__main__":
    unittest.main()
