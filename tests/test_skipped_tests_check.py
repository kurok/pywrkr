"""CI fails when a test skips itself for a missing package (#720)."""

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "check_skipped_tests.py"

MISSING_MODULE = """
import pytest
pytest.importorskip("no_such_package_for_pywrkr")
def test_a(): pass
"""
MISSING_IN_TEST = """
import unittest
class TestB(unittest.TestCase):
    @unittest.skipUnless(False, "some package not installed")
    def test_b(self): pass
"""
EXPECTED_SKIP = """
import pytest
def test_c(): pytest.skip("not triggered by pull_request")
def test_d(): pass
"""


def _check(tmp_path, *, workers="0", **modules):
    """Run pytest on *modules*, then the check on its report."""
    for name, source in modules.items():
        (tmp_path / f"test_{name}.py").write_text(source)
    report = tmp_path / "junit.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "-n", workers, f"--junitxml={report}", str(tmp_path)],
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(report)], capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize("workers", ["0", "2"])
def test_a_missing_package_fails_the_job(workers, tmp_path):
    done = _check(tmp_path, workers=workers, a=MISSING_MODULE, b=MISSING_IN_TEST, c=EXPECTED_SKIP)
    assert done.returncode == 1
    lines = [line for line in done.stdout.splitlines() if line.startswith("::error::")]
    assert len(lines) == 2
    assert any("no_such_package_for_pywrkr" in line for line in lines)
    assert any("test_b" in line and "some package not installed" in line for line in lines)


def test_an_expected_skip_passes(tmp_path):
    done = _check(tmp_path, c=EXPECTED_SKIP)
    assert (done.returncode, done.stdout) == (0, "No unexpected skips.\n")


def test_a_report_without_tests_fails(tmp_path):
    assert _check(tmp_path).returncode == 1
    missing = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path / "none.xml")], capture_output=True, check=False
    )
    assert missing.returncode == 1


def test_the_job_runs_every_test_and_the_check():
    text = (ROOT / ".github/workflows/python-package.yml").read_text(encoding="utf-8")
    steps = [step.get("run", "") for step in yaml.safe_load(text)["jobs"]["test-otel"]["steps"]]
    assert any('".[dev,lint,otel]"' in run for run in steps)
    # No path and no -k: a list of files would miss the next test that is added.
    assert "uv run pytest --junitxml=junit.xml" in steps
    assert steps[-1] == "uv run python .github/scripts/check_skipped_tests.py junit.xml"


def test_the_job_has_terraform_and_accepts_no_skip_without_it(tmp_path):
    text = (ROOT / ".github/workflows/python-package.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["test-otel"]["steps"]
    uses = [step.get("uses", "").partition("@")[0] for step in steps]
    runs = [step.get("run", "") for step in steps]
    assert uses.index("hashicorp/setup-terraform") < runs.index(
        "uv run pytest --junitxml=junit.xml"
    )

    source = 'import pytest\ndef test_e(): pytest.skip("terraform is not installed")\n'
    done = _check(tmp_path, e=source)
    assert done.returncode == 1
    assert "terraform is not installed" in done.stdout
