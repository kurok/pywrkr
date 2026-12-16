"""An --autofind result is pywrkr output, and must be read as what it is (#473).

`compare`, `--baseline` and `summary` treated the file as if it were a single
run: compare said it "does not look like pywrkr --json output", and summary
printed an empty metrics table whose header presented the offered pool size
("10 connections") as the load.
"""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

from pywrkr.ci import render_markdown, summary_outputs


def _autofind_doc(*, max_sustainable=2, interrupted=False, with_mode=True) -> dict:
    steps = [
        {
            "users": 1,
            "rps": 120.0,
            "p50": 0.001,
            "p95": 0.004,
            "p99": 0.005,
            "error_rate": 0.0,
            "total_requests": 120,
            "total_errors": 0,
            "passed": True,
            "interrupted": False,
            "measured": True,
        },
        {
            "users": 2,
            "rps": 95.0,
            "p50": 0.002,
            "p95": 0.02,
            "p99": 0.03,
            "error_rate": 0.0,
            "total_requests": 190,
            "total_errors": 0,
            "passed": max_sustainable is not None,
            "interrupted": interrupted,
            "measured": True,
        },
    ]
    doc = {
        "schema_version": 1,
        "pywrkr_version": "4.0.3",
        "url": "http://h/",
        "started_at": "2026-12-16T00:00:00+00:00",
        "step_duration": 1.0,
        "max_error_rate": 1.0,
        "max_p95": 5.0,
        "max_sustainable_users": max_sustainable,
        "interrupted": interrupted,
        "steps": steps,
        "export_errors": [],
        "tags": {},
        "config": {
            "mode": "autofind" if with_mode else "duration",
            "url": "http://h/",
            "url_host": "h",
            "connections": 10,
            "start_users": 1,
            "max_users": 2,
        },
    }
    if not with_mode:
        doc["config"].pop("mode")
    return doc


class TestSummaryRenders(unittest.TestCase):
    def test_steps_and_verdict_are_rendered(self):
        text = render_markdown(_autofind_doc())
        self.assertIn("| Users | req/s |", text)
        self.assertIn("| 1 |", text)
        self.assertIn("| 2 |", text)
        self.assertIn("**Max sustainable users:** 2", text)
        # No empty metrics table.
        self.assertNotIn("| Metric | Value |", text)

    def test_header_shows_the_ramp_not_the_pool(self):
        text = render_markdown(_autofind_doc())
        header = next(line for line in text.splitlines() if line.startswith("`"))
        self.assertIn("1-2 users", header)
        self.assertIn("1s per step", header)
        self.assertIn("autofind", header)
        self.assertNotIn("10 connections", header)

    def test_inconclusive_ramp(self):
        text = render_markdown(_autofind_doc(max_sustainable=None))
        self.assertIn("none found within the ramp", text)

    def test_interrupted_ramp(self):
        text = render_markdown(_autofind_doc(max_sustainable=None, interrupted=True))
        self.assertIn("inconclusive — the ramp was interrupted", text)
        self.assertIn("interrupted", text)

    def test_step_verdicts(self):
        text = render_markdown(_autofind_doc())
        self.assertIn("pass", text)


class TestSummaryOutputs(unittest.TestCase):
    def test_reports_the_verdict(self):
        out = summary_outputs(_autofind_doc(), ())
        self.assertEqual(out["max_sustainable_users"], "2")
        self.assertEqual(out["passed"], "true")
        self.assertEqual(out["p95"], "0.0200")
        self.assertEqual(out["total_requests"], "310")

    def test_no_sustainable_count_is_not_passed(self):
        out = summary_outputs(_autofind_doc(max_sustainable=None), ())
        self.assertEqual(out["passed"], "false")
        self.assertEqual(out["max_sustainable_users"], "")


class TestSummaryExitCode(unittest.TestCase):
    """`summary` mirrors the run's own verdict: 0 found, 2 not."""

    def _run(self, doc: dict) -> int:
        from pywrkr import main as pywrkr_main

        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "af.json"
            path.write_text(json.dumps(doc))
            argv = ["pywrkr", "summary", str(path)]
            with (
                patch.object(sys, "argv", argv),
                contextlib.redirect_stderr(io.StringIO()),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                try:
                    pywrkr_main.main()
                except SystemExit as exc:  # a gated run exits; a clean one returns
                    return 0 if exc.code is None else int(exc.code)
        return 0

    def test_sustainable_found_exits_zero(self):
        self.assertEqual(self._run(_autofind_doc()), 0)

    def test_no_sustainable_users_exits_two(self):
        self.assertEqual(self._run(_autofind_doc(max_sustainable=None)), 2)

    def test_interrupted_ramp_does_not_fail(self):
        self.assertEqual(self._run(_autofind_doc(max_sustainable=None, interrupted=True)), 0)
