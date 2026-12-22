"""Run the actual summary step with and without a baseline input."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "baseline, rule, expected",
    [
        (None, "p95 > +10%", 64),
        ("", "p95 > +10%", 64),
        ("  ", "p95 > +10%", 64),
        ("", "  \n", 0),
        ("base.json", "p95 > +10%", 3),
    ],
)
def test_summary_does_not_drop_explicit_rules(tmp_path, baseline, rule, expected):
    action = yaml.safe_load((ROOT / "action.yml").read_text())
    step = next(s for s in action["runs"]["steps"] if s.get("id") == "summary")
    (tmp_path / "base.json").write_text('{"total_requests":1,"percentiles":{"p95":0.1}}')
    (tmp_path / "run.json").write_text('{"total_requests":1,"percentiles":{"p95":0.2}}')
    cli = tmp_path / "cli"
    cli.write_text(f"#!{sys.executable}\nfrom pywrkr.main import main\nmain()\n")
    cli.chmod(0o755)
    env = dict(
        os.environ,
        PYWRKR_BIN=str(cli),
        PYWRKR_PY=sys.executable,
        PYTHONPATH=str(ROOT / "src"),
        RESULTS_FILE="run.json",
        TITLE="Test",
        THRESHOLDS="",
        FAIL_ON=rule,
        GITHUB_OUTPUT="out",
        SUMMARY_FILE="summary.md",
    )
    env.pop("BASELINE", None)
    if baseline is not None:
        env["BASELINE"] = baseline
    proc = subprocess.run(
        ["bash", "-c", step["run"]], env=env, cwd=tmp_path, text=True, capture_output=True
    )
    assert proc.returncode == 0, proc.stderr
    output = (tmp_path / "out").read_text().splitlines()
    assert f"summary-exit-code={expected}" in output, proc.stdout
    if expected == 64:
        assert "verdict=usage-error" in output
        assert "exit 64" in (tmp_path / "summary.md").read_text()
