"""Tests for action/check_baseline.py, the Action's guard against self-comparison."""

from __future__ import annotations

import glob
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from action.check_baseline import validate_baseline_paths
from pywrkr.main import _build_parser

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


INPUTS = {
    "RESULTS_FILE": "results-file",
    "BASELINE": "baseline",
    "SAVE_BASELINE": "save-baseline",
    "HTML_REPORT": "html-report",
}


class TestSummaryDestination(unittest.TestCase):
    """The Markdown report must not replace another file of the run (#670)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kept = self.root / "kept.json"
        self.kept.write_text('{"total_requests": 1}', encoding="utf-8")
        (self.root / "soft.md").symlink_to(self.kept)
        os.link(self.kept, self.root / "hard.md")

    def _run(self, **env: str) -> subprocess.CompletedProcess[str]:
        blank = dict.fromkeys([*INPUTS, "SUMMARY_FILE", "PYWRKR_ARGS"], "")
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=self.root,
            env={**os.environ, **blank, **env},
            capture_output=True,
            text=True,
        )

    def _refused(self, label: str, **env: str) -> str:
        proc = self._run(**env)
        self.assertEqual(proc.returncode, 64, proc.stdout + proc.stderr)
        self.assertTrue(proc.stdout.startswith("::error::"), proc.stdout)
        self.assertIn(label, proc.stdout)
        self.assertEqual(self.kept.read_text(encoding="utf-8"), '{"total_requests": 1}')
        return proc.stdout

    def _allowed(self, **env: str) -> None:
        proc = self._run(**env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_every_input_is_compared_through_every_alias(self) -> None:
        for variable, label in INPUTS.items():
            for alias in ("kept.json", "./kept.json", str(self.kept), "soft.md", "hard.md"):
                with self.subTest(input=label, alias=alias):
                    message = self._refused(label, SUMMARY_FILE=alias, **{variable: "kept.json"})
                    self.assertIn("summary-file", message)

    def test_a_file_that_does_not_exist_yet(self) -> None:
        self._refused("results-file", SUMMARY_FILE="new/../run.json", RESULTS_FILE="run.json")

    def test_options_in_args_are_compared_too(self) -> None:
        for args in (
            "--baseline kept.json",
            "--baseline 'k*.json'",
            "--save-baseline=kept.json",
            "--csv kept.json",
            "--cs=kept.json",
            "-e kept.json",
            "-ekept.json",
            "--html-report kept.json",
            "--html-r=kept.json",
        ):
            with self.subTest(args=args):
                self._refused("summary-file", SUMMARY_FILE="kept.json", PYWRKR_ARGS=args)
        # The Action stages the results, so pywrkr cannot see these collisions.
        for args in ("--csv kept.json", "--html-report kept.json"):
            with self.subTest(args=args):
                self._refused("results-file", RESULTS_FILE="kept.json", PYWRKR_ARGS=args)

    def test_csv_short_options_guard_the_path_pywrkr_writes(self) -> None:
        parser = _build_parser()
        for args in (
            "-ke out.csv",
            "-lRweout.csv",
            "-e=out.csv",
            "-e==out.csv",
            "-ke=out.csv",
            "-ke==out.csv",
            "--csv old.csv -keout.csv",
            "-keold.csv --cs=out.csv",
        ):
            with self.subTest(args=args):
                # argparse's handling of '=' in clusters varies by Python release.
                csv = parser.parse_args(shlex.split(args)).csv
                self._refused("--csv", RESULTS_FILE=csv, PYWRKR_ARGS=args)
                self._allowed(RESULTS_FILE="=" + csv, PYWRKR_ARGS=args)

    def test_other_short_option_values_are_not_csv_paths(self) -> None:
        self._allowed(RESULTS_FILE="out.csv", PYWRKR_ARGS="-kbeout.csv")
        self._allowed(RESULTS_FILE="out.csv", PYWRKR_ARGS="-e= out.csv")
        self._refused("--csv", RESULTS_FILE="run.csv", PYWRKR_ARGS="-kbeout.csv -e run.csv")

    def test_a_baseline_glob_must_not_match_a_report(self) -> None:
        for variable in ("SUMMARY_FILE", "HTML_REPORT"):
            with self.subTest(variable=variable):
                message = self._refused("a report", BASELINE="k*", **{variable: "keep.out"})
                self.assertNotIn("compared with itself", message)

    def test_valid_runs_pass(self) -> None:
        names = {
            "SUMMARY_FILE": "report.md",
            "RESULTS_FILE": "run.json",
            "BASELINE": "k*.json",
            "SAVE_BASELINE": "next.json",
            "HTML_REPORT": "report.html",
        }
        self._allowed(**names, PYWRKR_ARGS="-c 1 --csv run.csv --html -- --csv report.md")
        self._allowed(**{**names, "PYWRKR_ARGS": "--html-report report.md"})  # the input wins

    def test_reports_may_share_a_device(self) -> None:
        self._allowed(SUMMARY_FILE=os.devnull, HTML_REPORT=os.devnull, RESULTS_FILE="run.json")

    def test_a_failed_summary_writes_only_the_checked_file(self) -> None:
        """The fallback report goes to the same input that the guard has checked."""
        steps = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))["runs"][
            "steps"
        ]
        run, render = (next(s for s in steps if s.get("id") == name) for name in ("run", "summary"))
        self.assertEqual(run["env"]["SUMMARY_FILE"], "${{ inputs.summary-file }}")
        self.assertEqual(render["env"]["SUMMARY_FILE"], run["env"]["SUMMARY_FILE"])
        self.assertEqual(run["env"]["HTML_REPORT"], "${{ inputs.html-report }}")
        self.assertIn('} > "$SUMMARY_FILE"', render["run"])
        # A refused run fails its step, so the summary step does not start.
        self.assertNotIn("if", render)
        self.assertNotIn("continue-on-error", run)


if __name__ == "__main__":
    unittest.main()
