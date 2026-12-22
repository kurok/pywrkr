"""The Action only makes results from its current benchmark visible."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    "args, soft_fail, exit_code",
    [
        ("--help", "false", 0),
        ("--no-such-option", "true", 64),
        ("partial-write", "true", 1),
        ("non-object", "true", 1),
        ("non-json-constant", "true", 1),
        ("threshold-failure", "false", 2),
    ],
)
def test_second_run_publishes_only_complete_results(tmp_path, args, soft_fail, exit_code):
    action = yaml.safe_load((REPO_ROOT / "action.yml").read_text())
    scripts = {step["name"]: step["run"] for step in action["runs"]["steps"]}
    fake = tmp_path / "pywrkr"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "if sys.argv[1] == '-n':\n"
        "    Path(sys.argv[sys.argv.index('--json') + 1]).write_text('{\"total_requests\": 1}')\n"
        "elif sys.argv[1] == 'partial-write':\n"
        "    Path(sys.argv[sys.argv.index('--json') + 1]).write_text('{')\n"
        "    sys.exit(1)\n"
        "elif sys.argv[1] == 'non-object':\n"
        "    Path(sys.argv[sys.argv.index('--json') + 1]).write_text('[]')\n"
        "    sys.exit(1)\n"
        "elif sys.argv[1] == 'non-json-constant':\n"
        "    Path(sys.argv[sys.argv.index('--json') + 1]).write_text('{\"rps\": NaN}')\n"
        "    sys.exit(1)\n"
        "elif sys.argv[1] == 'threshold-failure':\n"
        "    Path(sys.argv[sys.argv.index('--json') + 1]).write_text('{\"total_requests\": 2}')\n"
        "    sys.exit(2)\n"
        "else:\n"
        "    os.execv(sys.executable, [sys.executable, '-m', 'pywrkr', *sys.argv[1:]])\n"
    )
    fake.chmod(0o755)
    output = tmp_path / "github-output"
    env = {
        **os.environ,
        "PYWRKR_BIN": str(fake),
        "PYWRKR_PY": sys.executable,
        "ACTION_PATH": str(REPO_ROOT),
        "PYWRKR_URL": "http://127.0.0.1:8080/",
        "PYWRKR_ARGS": "-n 1",
        "BASELINE": "",
        "RESULTS_FILE": "pywrkr-results.json",
        "SAVE_BASELINE": "",
        "HTML_REPORT": "",
        "GITHUB_OUTPUT": str(output),
        "SOFT_FAIL": soft_fail,
        "VERDICT": "",
        "RUN_RC": "",
        "SUMMARY_RC": "",
    }

    def run_step(name):
        return subprocess.run(  # noqa: S603
            ["bash", "-c", scripts[name]], cwd=tmp_path, env=env, capture_output=True, text=True
        )

    first = run_step("Run benchmark")
    assert first.returncode == 0, first
    assert output.read_text().splitlines() == [
        "results-file=pywrkr-results.json",
        "run-exit-code=0",
    ]
    results = tmp_path / "pywrkr-results.json"
    first_bytes = results.read_bytes()
    assert first_bytes == b'{"total_requests": 1}'

    output.write_text("")
    env["PYWRKR_ARGS"] = args
    second = run_step("Run benchmark")

    if args == "threshold-failure":
        assert second.returncode == 0, second
        assert results.read_bytes() == b'{"total_requests": 2}'
        assert output.read_text().splitlines() == [
            "results-file=pywrkr-results.json",
            "run-exit-code=2",
        ]
        return

    assert second.returncode == 1, second
    if exit_code == 1:
        assert "invalid JSON results" in second.stdout
    else:
        assert f"pywrkr exited {exit_code} without writing results" in second.stdout
    assert results.read_bytes() == first_bytes
    assert output.read_text() == ""
    assert run_step("Verdict").returncode == 1
    assert set(tmp_path.iterdir()) == {fake, output, results}
