"""Tests for action/check_baseline.py, the Action's guard against self-comparison."""

from __future__ import annotations

import glob
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from action.check_baseline import validate_baseline_paths

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "action" / "check_baseline.py"


class TestCheckBaseline(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self._write("perf/run-1.json")

    def _path(self, name: str) -> str:
        return str(self.root / name) if name else ""

    def _write(self, name: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")

    def _check(self, baseline: str, save: str = "", results: str = "res.json") -> str | None:
        return validate_baseline_paths(self._path(baseline), self._path(save), self._path(results))

    def _refused(self, label: str, baseline: str, **paths: str) -> None:
        error = self._check(baseline, **paths)
        self.assertIsNotNone(error)
        self.assertIn(label, error)

    def test_same_file(self) -> None:
        self._refused("save-baseline", "new.json", save="new.json")
        self._refused("results-file", "new.json", results="new.json")
        self._refused("save-baseline", "perf/run-1.json", save="perf/../perf/./run-1.json")

    def test_distinct_files_are_allowed(self) -> None:
        self.assertIsNone(self._check("perf/run-1.json", save="perf/run-2.json"))
        self.assertIsNone(self._check("perf/*.json", save="next/run-2.json"))
        self.assertIsNone(self._check("perf/run-?.json", save="perf/run-10.json"))

    def test_no_baseline_is_allowed(self) -> None:
        self.assertIsNone(self._check("", save="other.json"))

    def test_results_file_cannot_alias_save_baseline(self) -> None:
        self.assertIn("results-file", self._check("", save="res.json"))
        os.link(self.root / "perf/run-1.json", self.root / "hard.json")
        self.assertIn("results-file", self._check("", save="hard.json", results="perf/run-1.json"))

    def test_script_rejects_destination_aliases_passed_via_args(self) -> None:
        for args in [
            "--baseline perf/run-1.json",
            "--save-baseline=perf/run-1.json",
            "--save-b perf/run-1.json",
        ]:
            with self.subTest(args=args):
                proc = subprocess.run(
                    [sys.executable, str(SCRIPT)],
                    cwd=self.root,
                    env={
                        **os.environ,
                        "BASELINE": "",
                        "SAVE_BASELINE": "",
                        "RESULTS_FILE": "perf/run-1.json",
                        "PYWRKR_ARGS": args,
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 64, proc.stdout + proc.stderr)
                self.assertIn("results-file", proc.stdout)

    def test_script_allows_an_args_baseline_glob_that_matches_an_output(self) -> None:
        glob_args = "--baseline 'perf/*.json' --fail-on 'p95 > +10%'"
        for args, baseline, save, results, expected in [
            (glob_args, "", "perf/new.json", "res.json", 0),
            (glob_args + " --save-baseline perf/new.json", "", "", "res.json", 0),
            (glob_args, "", "", "perf/new.json", 0),
            (glob_args, "", "", "perf/run-1.json", 0),
            # `summary` reads the baseline input after the run: still refused.
            ("", "perf/*.json", "perf/new.json", "res.json", 64),
            ("", "perf/*.json", "", "perf/new.json", 64),
        ]:
            with self.subTest(args=args, baseline=baseline, save=save, results=results):
                proc = subprocess.run(
                    [sys.executable, str(SCRIPT)],
                    cwd=self.root,
                    env={
                        **os.environ,
                        "BASELINE": baseline,
                        "SAVE_BASELINE": save,
                        "RESULTS_FILE": results,
                        "PYWRKR_ARGS": args,
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)

    def test_script_rejects_a_nonregular_results_destination(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=self.root,
            env={
                **os.environ,
                "BASELINE": "",
                "SAVE_BASELINE": "",
                "RESULTS_FILE": "perf",
                "PYWRKR_ARGS": "",
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 64, proc.stdout + proc.stderr)
        self.assertIn("regular file", proc.stdout)

    def test_glob_matching_an_existing_file(self) -> None:
        self._refused("save-baseline", "perf/*.json", save="perf/run-1.json")

    def test_glob_matching_a_file_the_run_will_create(self) -> None:
        self._refused("save-baseline", "perf/*.json", save="perf/run-2.json")
        self._refused("save-baseline", "p*/run-[0-9].json", save="perf/run-2.json")
        self._refused("results-file", "*.json", results="res.json")

    def test_relative_paths(self) -> None:
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.root)
        self.assertIsNotNone(validate_baseline_paths("*.json", "", "res.json"))
        self.assertIsNotNone(validate_baseline_paths("./*.json", "", self._path("res.json")))
        self.assertIsNone(validate_baseline_paths("perf/*.json", "", "res.json"))

    def test_double_star_is_one_level_as_in_pywrkr(self) -> None:
        self._write("perf/a/b/old.json")
        self.assertIsNone(self._check("perf/**/*.json", save="perf/a/b/old.json"))
        self.assertIsNone(self._check("perf/**/*.json", save="perf/a/b/new.json"))
        self._refused("save-baseline", "perf/**/*.json", save="perf/a/new.json")

    def test_existing_file_with_glob_characters_is_a_plain_path(self) -> None:
        self._write("run[1].json")
        self._refused("save-baseline", "run[1].json", save="run[1].json")
        self.assertIsNone(self._check("run[1].json", save="run1.json"))

    def test_hidden_files_are_not_matched(self) -> None:
        self.assertIsNone(self._check("perf/*.json", save="perf/.new.json"))
        self._refused("save-baseline", "perf/.*.json", save="perf/.new.json")

    def test_hard_link(self) -> None:
        os.link(self.root / "perf/run-1.json", self.root / "hard.json")
        self._refused("save-baseline", "hard.json", save="perf/run-1.json")
        self._refused("save-baseline", "h*.json", save="perf/run-1.json")

    def test_symlinks(self) -> None:
        (self.root / "link").symlink_to(self.root / "perf")
        (self.root / "latest.json").symlink_to(self.root / "perf" / "run-2.json")
        self._refused("save-baseline", "perf/*.json", save="link/run-2.json")
        self._refused("save-baseline", "link/*.json", save="perf/run-2.json")
        self._refused("save-baseline", "perf/*.json", save="latest.json")

    def test_prediction_agrees_with_glob(self) -> None:
        """What is refused before the file exists is what glob returns once it does."""
        patterns = ["*.json", "perf/*", "perf/**", "**/*.json", "perf/run-[!1].json", "*/.n*"]
        targets = ["n.json", "perf/run-1.json", "perf/run-3.json", "perf/.n.json", "perf/a/n.json"]
        (self.root / "perf" / "a").mkdir()
        for pattern in patterns:
            for target in targets:
                with self.subTest(pattern=pattern, target=target):
                    path = self.root / target
                    existed = path.exists()
                    refused = self._check(pattern, save=target, results="") is not None
                    path.touch()
                    self.assertEqual(refused, str(path) in glob.glob(self._path(pattern)))
                    if not existed:
                        path.unlink()

    def test_script_exit_codes(self) -> None:
        def _run(save: str) -> subprocess.CompletedProcess[str]:
            env = {
                **os.environ,
                "BASELINE": self._path("perf/*.json"),
                "SAVE_BASELINE": self._path(save),
                "RESULTS_FILE": self._path("res.json"),
            }
            return subprocess.run(
                [sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True
            )

        refused = _run("perf/run-2.json")
        self.assertEqual(refused.returncode, 64)
        self.assertTrue(refused.stdout.startswith("::error::baseline "))
        self.assertEqual(_run("next.json").returncode, 0)


class TestActionUsesTheGuard(unittest.TestCase):
    def test_guard_runs_before_the_benchmark(self) -> None:
        action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
        step = next(s for s in action["runs"]["steps"] if s.get("id") == "run")
        guard = step["run"].index("action/check_baseline.py")
        self.assertLess(guard, step["run"].index('"${CMD[@]}"'))
        for name, value in {
            "BASELINE": "${{ inputs.baseline }}",
            "SAVE_BASELINE": "${{ inputs.save-baseline }}",
            "RESULTS_FILE": "${{ inputs.results-file }}",
        }.items():
            self.assertEqual(step["env"][name], value)


if __name__ == "__main__":
    unittest.main()


def test_summary_collisions_are_rejected_before_benchmark(tmp_path, monkeypatch):
    from action.check_baseline import main

    action = yaml.safe_load((REPO_ROOT / "action.yml").read_text())
    step = next(step for step in action["runs"]["steps"] if step.get("id") == "run")
    assert step["env"].get("SUMMARY_FILE") == "${{ inputs.summary-file }}"
    monkeypatch.chdir(tmp_path)
    report = tmp_path / "report.json"
    report.write_text("untouched")
    (tmp_path / "alias").symlink_to(report)
    monkeypatch.setenv("SUMMARY_FILE", "alias")
    fields = ["RESULTS_FILE", "BASELINE", "SAVE_BASELINE", "HTML_REPORT", "PYWRKR_ARGS"]
    for field in fields:
        monkeypatch.setenv(field, "")
    for field in fields:
        monkeypatch.setenv(
            field, "--baseline report.json" if field == "PYWRKR_ARGS" else "report.json"
        )
        assert main() == 64, field
        monkeypatch.setenv(field, "")
    monkeypatch.setenv("BASELINE", "rep*.json")
    assert main() == 64
    monkeypatch.setenv("SUMMARY_FILE", "summary.md")
    assert main() == 0
    assert report.read_text() == "untouched"
