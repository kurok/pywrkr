"""The Action must survive a `summary` that refuses its input (#476).

`pywrkr summary` writes no file when it exits 64, but "Job summary" ran
`cat "$SUMMARY_FILE"`, which failed the step. Steps after a failure are skipped,
so the "Verdict" step never ran: its usage-error message was hidden and
``soft-fail: true`` was ignored.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _steps() -> "list[dict]":
    action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
    return action["runs"]["steps"]


def _step(name: str) -> dict:
    for step in _steps():
        if step.get("name") == name:
            return step
    raise AssertionError(f"step {name!r} not found")


class TestOutputs(unittest.TestCase):
    """A workflow has to be able to branch on the usage error (#476)."""

    def _outputs(self) -> dict:
        action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
        return action["outputs"]

    def test_summary_exit_code_is_an_output(self):
        outputs = self._outputs()
        self.assertIn("summary-exit-code", outputs)
        value = outputs["summary-exit-code"]["value"]
        self.assertIn("steps.summary.outputs.summary-exit-code", value)

    def test_verdict_is_documented_as_usage_error_capable(self):
        description = self._outputs()["verdict"]["description"]
        self.assertIn("usage-error", description)
        self.assertIn("64", description)


class TestLaterStepsAlwaysRun(unittest.TestCase):
    """A failure above must not hide the reason or bypass soft-fail."""

    def test_verdict_always_runs(self):
        self.assertIn("always()", str(_step("Verdict").get("if")), "Verdict is gated")

    def test_job_summary_tolerates_a_failure_above(self):
        self.assertIn("always()", str(_step("Job summary").get("if")))

    def test_pr_comment_tolerates_a_failure_above(self):
        self.assertIn("always()", str(_step("Comment on the pull request").get("if")))


class TestSummaryFallback(unittest.TestCase):
    """When pywrkr writes no summary, the action writes the reason."""

    def _run_render(self, *, pywrkr_rc: int, writes_file: bool) -> "tuple[int, str, dict, str]":
        script = _step("Render summary")["run"]
        with tempfile.TemporaryDirectory() as d:
            tmp = pathlib.Path(d)
            summary = tmp / "summary.md"
            gh_out = tmp / "gh_out"
            fake = tmp / "pywrkr"
            body = ["#!/bin/sh"]
            if writes_file:
                body.append(f'printf "## t\\n" > "{summary}"')
            body.append(f"exit {pywrkr_rc}")
            fake.write_text("\n".join(body) + "\n")
            fake.chmod(0o755)

            env = {
                **os.environ,
                "PYWRKR_BIN": str(fake),
                "PYWRKR_PY": "python3",
                "GITHUB_OUTPUT": str(gh_out),
                "RESULTS_FILE": str(tmp / "results.json"),
                "SUMMARY_FILE": str(summary),
                "THRESHOLDS": "",
                "BASELINE": "",
                "FAIL_ON": "",
                "TITLE": "t",
            }
            (tmp / "results.json").write_text("{}")
            proc = subprocess.run(  # noqa: S603
                ["bash", "-c", script], capture_output=True, text=True, env=env, cwd=d
            )
            outputs = {}
            if gh_out.exists():
                for line in gh_out.read_text().splitlines():
                    if "=" in line:
                        key, _, value = line.partition("=")
                        outputs[key] = value
            text = summary.read_text() if summary.exists() else ""
            return proc.returncode, text, outputs, proc.stderr

    def test_usage_error_leaves_a_file_with_the_reason(self):
        rc, text, outputs, err = self._run_render(pywrkr_rc=64, writes_file=False)
        self.assertEqual(rc, 0, err)
        self.assertTrue(text, "no summary file was written")
        self.assertIn("rejected its command line or inputs", text)
        self.assertIn("thresholds", text)
        self.assertEqual(outputs["summary-exit-code"], "64")
        self.assertEqual(outputs["verdict"], "usage-error")

    def test_other_failure_still_leaves_a_file(self):
        rc, text, outputs, err = self._run_render(pywrkr_rc=1, writes_file=False)
        self.assertEqual(rc, 0, err)
        self.assertIn("produced no report", text)
        self.assertEqual(outputs["summary-exit-code"], "1")
        self.assertEqual(outputs["verdict"], "error")

    def test_a_real_summary_is_not_overwritten(self):
        rc, text, outputs, err = self._run_render(pywrkr_rc=0, writes_file=True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(text.strip(), "## t")
        self.assertEqual(outputs["verdict"], "pass")
        self.assertEqual(outputs["summary-exit-code"], "0")


class TestActionTestCoversIt(unittest.TestCase):
    """The dogfood workflow must exercise both halves of the issue."""

    def test_usage_error_and_soft_fail_are_exercised(self):
        path = REPO_ROOT / ".github" / "workflows" / "action-test.yml"
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        steps = workflow["jobs"]["dogfood"]["steps"]
        ids = {s.get("id") for s in steps if s.get("id")}
        self.assertIn("usage_error", ids)
        self.assertIn("usage_error_soft", ids)
        uses = [s for s in steps if s.get("uses") == "./"]
        # Both cases pass an unparseable threshold, which is what makes summary 64.
        bad = [s for s in uses if "<<<" in str((s.get("with") or {}).get("thresholds", ""))]
        self.assertGreaterEqual(len(bad), 2)
        soft = [s for s in bad if str((s.get("with") or {}).get("soft-fail")) == "true"]
        self.assertEqual(len(soft), 1)


if __name__ == "__main__":
    unittest.main()
