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


def _run_with_results_file(tmp_path, results_file, body):
    """Run the benchmark step in tmp_path/ws with a fake pywrkr that runs *body*."""
    action = yaml.safe_load((REPO_ROOT / "action.yml").read_text())
    script = next(s["run"] for s in action["runs"]["steps"] if s["name"] == "Run benchmark")
    fake = tmp_path / "pywrkr"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(tmp_path / 'called')!r}).touch()\n"
        "out = Path(sys.argv[sys.argv.index('--json') + 1])\n"
        f"{body}\n"
    )
    fake.chmod(0o755)
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()
    output = tmp_path / "github-output"
    output.touch()
    env = {
        **os.environ,
        "PYWRKR_BIN": str(fake),
        "PYWRKR_PY": sys.executable,
        "ACTION_PATH": str(REPO_ROOT),
        "PYWRKR_URL": "http://127.0.0.1:8080/",
        "PYWRKR_ARGS": "-n 1",
        "BASELINE": "",
        "RESULTS_FILE": results_file,
        "SAVE_BASELINE": "",
        "HTML_REPORT": "",
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(runner_temp),
    }
    proc = subprocess.run(  # noqa: S603
        ["bash", "-c", script], cwd=tmp_path / "ws", env=env, capture_output=True, text=True
    )
    assert list(runner_temp.iterdir()) == []
    return proc, output.read_text(), (tmp_path / "called").exists()


def test_missing_results_folder_is_named_before_the_benchmark(tmp_path):
    (tmp_path / "ws").mkdir()
    proc, output, called = _run_with_results_file(tmp_path, "out/res.json", "")

    assert proc.returncode != 0
    assert "::error::" in proc.stdout
    assert "results-file" in proc.stdout and "out/res.json" in proc.stdout
    assert not called
    assert output == ""


def test_log_ends_with_the_published_path(tmp_path):
    (tmp_path / "ws").mkdir()
    proc, _, _ = _run_with_results_file(tmp_path, "my res.json", "out.write_text('{}')")

    assert proc.returncode == 0, proc
    assert proc.stdout.splitlines()[-1] == "JSON results published to: my res.json"
    assert (tmp_path / "ws/my res.json").read_text() == "{}"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a read-only folder")
@pytest.mark.parametrize(
    "file_mode, body, code, content",
    [
        (0o644, "out.write_text('{\"total_requests\": 1}')", 0, '{"total_requests": 1}'),
        (0o644, "out.write_text('{')", 1, "old"),
        (0o644, "sys.exit(64)", 1, "old"),
        (0o444, "out.write_text('{}')", 64, "old"),
        (None, "out.write_text('{}')", 64, None),
    ],
    ids=["complete", "partial", "no-results", "read-only-file", "no-file"],
)
def test_read_only_folder(tmp_path, file_mode, body, code, content):
    folder = tmp_path / "ws" / "read only"
    folder.mkdir(parents=True)
    results = folder / "res.json"
    if file_mode is not None:
        results.write_text("old")
        results.chmod(file_mode)
    folder.chmod(0o555)
    try:
        proc, output, called = _run_with_results_file(tmp_path, "read only/res.json", body)
        assert proc.returncode == code, proc
        assert called == (code != 64)
        assert (results.read_text() if results.exists() else None) == content
        assert ("results-file=read only/res.json" in output) == (code == 0)
        if code:
            assert "::error::" in proc.stdout
    finally:
        folder.chmod(0o755)
