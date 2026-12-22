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
import sys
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

    def test_verdict_runs_after_a_failure(self):
        self.assertIn("!cancelled()", str(_step("Verdict").get("if")), "Verdict is gated")

    def test_job_summary_tolerates_a_failure_above(self):
        self.assertIn("!cancelled()", str(_step("Job summary").get("if")))

    def test_pr_comment_tolerates_a_failure_above(self):
        self.assertIn("!cancelled()", str(_step("Comment on the pull request").get("if")))

    def test_pr_comment_needs_a_summary_file_output(self):
        # A failed install leaves PYWRKR_PY unset; without the output the step
        # would die with "unbound variable".
        cond = str(_step("Comment on the pull request").get("if"))
        self.assertIn("steps.summary.outputs.summary-file != ''", cond)

    def test_summary_exit_code_is_an_output_of_the_action(self):
        action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
        out = action["outputs"]["summary-exit-code"]
        self.assertEqual(out["value"], "${{ steps.summary.outputs.summary-exit-code }}")

    def test_summary_exit_code_is_in_the_documented_outputs(self):
        docs = (REPO_ROOT / "docs" / "ci.md").read_text(encoding="utf-8")
        self.assertIn("`summary-exit-code`", docs)


class TestSummaryFallback(unittest.TestCase):
    """When pywrkr writes no summary, the action writes the reason."""

    def _run_render(
        self,
        *,
        pywrkr_rc: int,
        writes_file: bool,
        rel_summary: str = "summary.md",
        stale: "str | None" = None,
        block_dir: bool = False,
        make_dir: bool = True,
    ) -> "tuple[int, str, dict, str]":
        script = _step("Render summary")["run"]
        with tempfile.TemporaryDirectory() as d:
            tmp = pathlib.Path(d)
            summary = tmp / rel_summary
            if block_dir:
                # The parent of the summary path is a regular file: neither
                # mkdir nor the fallback write can succeed.
                (tmp / pathlib.Path(rel_summary).parts[0]).write_text("in the way")
            elif stale is not None:
                summary.parent.mkdir(parents=True, exist_ok=True)
                summary.write_text(stale)
            gh_out = tmp / "gh_out"
            fake = tmp / "pywrkr"
            body = ["#!/bin/sh"]
            # Like pywrkr: the results must still be there when it reads them.
            body.append(f'[ -s "{tmp / "results.json"}" ] || exit 64')
            if writes_file:
                if make_dir:
                    body.append(f'mkdir -p "$(dirname "{summary}")"')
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

    def test_every_exit_code_maps_to_its_verdict(self):
        for rc, verdict in (
            (0, "pass"),
            (2, "threshold"),
            (3, "regression"),
            (4, "export-failed"),
            (64, "usage-error"),
            (1, "error"),
        ):
            with self.subTest(rc=rc):
                step_rc, _text, outputs, err = self._run_render(pywrkr_rc=rc, writes_file=False)
                self.assertEqual(step_rc, 0, err)
                self.assertEqual(outputs["verdict"], verdict)
                self.assertEqual(outputs["summary-exit-code"], str(rc))

    def test_nested_summary_path_does_not_hide_the_verdict(self):
        # reports/ does not exist. On Linux bash a failed `> file` redirect used
        # to end the step before any output was written (macOS bash 3.2 hides it).
        rc, text, outputs, err = self._run_render(
            pywrkr_rc=64, writes_file=False, rel_summary="reports/deep/s.md"
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("rejected its command line or inputs", text)
        self.assertEqual(outputs["verdict"], "usage-error")
        self.assertEqual(outputs["summary-exit-code"], "64")

    def test_an_unwritable_summary_path_is_not_fatal(self):
        rc, _text, outputs, err = self._run_render(
            pywrkr_rc=64, writes_file=False, rel_summary="blocker/s.md", block_dir=True
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(outputs["verdict"], "usage-error")
        self.assertEqual(outputs["summary-exit-code"], "64")

    def test_a_stale_summary_file_is_not_this_runs_result(self):
        rc, text, outputs, err = self._run_render(
            pywrkr_rc=64, writes_file=False, stale="## OLD RESULT from an earlier call\n"
        )
        self.assertEqual(rc, 0, err)
        self.assertNotIn("OLD RESULT", text)
        self.assertIn("rejected its command line or inputs", text)
        self.assertEqual(outputs["verdict"], "usage-error")

    def test_a_summary_file_that_is_also_the_input_is_read_first(self):
        rc, text, outputs, err = self._run_render(
            pywrkr_rc=0, writes_file=True, rel_summary="results.json"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(outputs["verdict"], "pass")
        self.assertIn("## t", text)

    def test_a_missing_summary_folder_is_created_for_pywrkr(self):
        rc, text, outputs, err = self._run_render(
            pywrkr_rc=0, writes_file=True, rel_summary="reports/deep/s.md", make_dir=False
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(outputs["verdict"], "pass")
        self.assertIn("## t", text)

    def test_a_real_summary_is_not_overwritten(self):
        rc, text, outputs, err = self._run_render(pywrkr_rc=0, writes_file=True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(text.strip(), "## t")
        self.assertEqual(outputs["verdict"], "pass")
        self.assertEqual(outputs["summary-exit-code"], "0")


class TestJobSummaryStep(unittest.TestCase):
    def _run(self, content: "str | None") -> "tuple[int, str]":
        script = _step("Job summary")["run"]
        with tempfile.TemporaryDirectory() as d:
            tmp = pathlib.Path(d)
            summary = tmp / "s.md"
            if content is not None:
                summary.write_text(content)
            step_summary = tmp / "step_summary"
            env = {
                **os.environ,
                "SUMMARY_FILE": str(summary),
                "GITHUB_STEP_SUMMARY": str(step_summary),
            }
            proc = subprocess.run(  # noqa: S603
                ["bash", "-c", script], capture_output=True, text=True, env=env, cwd=d
            )
            out = step_summary.read_text() if step_summary.exists() else ""
            return proc.returncode, out

    def test_appends_the_report(self):
        rc, out = self._run("## the report\n")
        self.assertEqual(rc, 0)
        self.assertIn("## the report", out)

    def test_missing_or_empty_file_does_not_fail_the_step(self):
        for content in (None, ""):
            with self.subTest(content=content):
                rc, out = self._run(content)
                self.assertEqual(rc, 0)
                self.assertIn("no summary", out)


class TestVerdictStep(unittest.TestCase):
    def _run(
        self, verdict: str, *, soft: bool, run_rc: str = "0", summary_rc: str = ""
    ) -> "tuple[int, str]":
        script = _step("Verdict")["run"]
        env = {
            **os.environ,
            "SOFT_FAIL": "true" if soft else "false",
            "VERDICT": verdict,
            "RUN_RC": run_rc,
            "SUMMARY_RC": summary_rc,
        }
        proc = subprocess.run(  # noqa: S603
            ["bash", "-c", script], capture_output=True, text=True, env=env
        )
        return proc.returncode, proc.stdout + proc.stderr

    def test_verdict_and_soft_fail_matrix(self):
        cases = (
            ("pass", "0"),
            ("threshold", "2"),
            ("regression", "3"),
            ("export-failed", "4"),
            ("usage-error", "64"),
            ("error", "1"),
        )
        for verdict, summary_rc in cases:
            for soft in (False, True):
                with self.subTest(verdict=verdict, soft=soft):
                    rc, out = self._run(verdict, soft=soft, summary_rc=summary_rc)
                    expected = 0 if verdict == "pass" or soft else 1
                    self.assertEqual(rc, expected, out)

    def test_usage_error_prints_the_reason(self):
        rc, out = self._run("usage-error", soft=False, summary_rc="64")
        self.assertEqual(rc, 1)
        self.assertIn("rejected its command line or inputs", out)

    def test_empty_verdict_fails_whatever_soft_fail_says(self):
        for soft in (False, True):
            with self.subTest(soft=soft):
                rc, out = self._run("", soft=soft, run_rc="")
                self.assertEqual(rc, 1, out)
                self.assertIn("did not complete", out)
                self.assertNotIn("exit )", out)
                self.assertNotIn("soft-fail is on", out)


class TestPrCommentShim(unittest.TestCase):
    def test_a_missing_summary_file_does_not_fail_the_step(self):
        script = REPO_ROOT / "action" / "pr_comment.py"
        with tempfile.TemporaryDirectory() as d:
            env = {
                **os.environ,
                "GITHUB_TOKEN": "t",
                "GITHUB_REPOSITORY": "o/r",
                "PR_NUMBER": "1",
                "SUMMARY_FILE": str(pathlib.Path(d) / "absent.md"),
            }
            proc = subprocess.run(  # noqa: S603
                [sys.executable, str(script)], capture_output=True, text=True, env=env, cwd=d
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("could not post", proc.stderr)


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
        # The job summary is the step that crashed, so the soft-fail case needs it.
        self.assertNotIn("job-summary", soft[0]["with"])


if __name__ == "__main__":
    unittest.main()
