"""The action never drops a ``fail-on`` rule without a word (#686)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _step(name: str) -> str:
    action = yaml.safe_load((ROOT / "action.yml").read_text())
    return next(step["run"] for step in action["runs"]["steps"] if step.get("name") == name)


@pytest.mark.parametrize(
    ("baseline", "rules", "code", "verdict"),
    [
        ("", "p95 > +10%", 64, "usage-error"),
        ("  ", "p95 > +10%", 64, "usage-error"),
        ("missing.json", "p95 > +10%", 64, "usage-error"),
        ("", "\n  \np95 > +10%\n", 64, "usage-error"),
        ("", "", 0, "pass"),
        ("", "  \n\n", 0, "pass"),
        ("base.json", "", 0, "pass"),
        ("base.json", "p95 > +300%", 0, "pass"),
        ("base.json", "p95 > +300%\np95 > +10%\n", 3, "regression"),
    ],
)
def test_rules_need_a_baseline(tmp_path, baseline, rules, code, verdict):
    for name, p95 in (("base", 0.1), ("run", 0.2)):
        (tmp_path / f"{name}.json").write_text(
            f'{{"total_requests": 1, "percentiles": {{"p95": {p95}}}}}'
        )
    pywrkr = tmp_path / "pywrkr"
    pywrkr.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m pywrkr "$@"\n')
    pywrkr.chmod(0o755)
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "PYWRKR_BIN": str(pywrkr),
        "PYWRKR_PY": sys.executable,
        "RESULTS_FILE": "run.json",
        "SUMMARY_FILE": "summary.md",
        "TITLE": "Test",
        "THRESHOLDS": "",
        "BASELINE": baseline,
        "FAIL_ON": rules,
        "GITHUB_OUTPUT": "outputs",
    }
    done = subprocess.run(
        ["bash", "-c", _step("Render summary")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,  # the Verdict step fails the job, which keeps soft-fail working
    )
    outputs = (tmp_path / "outputs").read_text().splitlines()
    assert f"summary-exit-code={code}" in outputs, done.stdout
    assert f"verdict={verdict}" in outputs
    if code == 64:
        reason = "Results file not found" if baseline else "--fail-on requires --baseline"
        assert reason in done.stdout
        assert "`baseline` and `fail-on` inputs" in (tmp_path / "summary.md").read_text()
