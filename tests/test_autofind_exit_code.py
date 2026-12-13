"""``--autofind`` exit codes: 1 all failed, 2 unsustainable, 4 export failed (#376)."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from io import StringIO
from unittest.mock import patch

import pytest

from pywrkr.config import StepResult
from pywrkr.exit_codes import autofind_exit_code
from pywrkr.reporting import print_autofind_summary
from pywrkr.workers import _dedupe_step_export_errors
from tests.collector_fixture import CollectorReceiver

EXPORT_ERR = {
    "exporter": "prometheus",
    "endpoint": "http://127.0.0.1:1/gw?<redacted>",
    "error": "boom",
}


def step(requests=10, errors=0, passed=False, export=False, users=1) -> StepResult:
    return StepResult(
        users=users,
        rps=1.0,
        p50=0.01,
        p95=0.02,
        p99=0.03,
        error_rate=0.0,
        total_requests=requests,
        total_errors=errors,
        passed=passed,
        export_errors=[dict(EXPORT_ERR)] if export else [],
    )


@pytest.mark.parametrize(
    "steps,expected",
    [
        ([step(10, 10), step(5, 5)], 1),
        ([step(10, 10), step(10, 0)], 2),
        ([step(10, 0, passed=True), step(10, 0)], 0),
        ([step(10, 0, passed=True, export=True)], 4),
        ([step(10, 0, export=True)], 2),
        ([step(10, 10, export=True)], 1),
        ([], 2),
        ([step(0, 0)], 2),
        ([step(0, 0), step(10, 10)], 2),
    ],
)
def test_autofind_exit_code_table(steps, expected):
    assert autofind_exit_code(steps) == expected


def test_step_result_positional_construction_still_works():
    s = StepResult(1, 2.0, 0.1, 0.2, 0.3, 0.0, 10, 0, True, True, 10)
    assert s.measured is True and s.latency_samples == 10 and s.export_errors == []


def test_json_top_level_export_errors_are_deduped():
    merged = _dedupe_step_export_errors(
        [step(export=True, users=1), step(export=True, users=2), step()]
    )
    assert len(merged) == 1
    assert merged[0]["steps"] == 2 and merged[0]["users"] == [1, 2]


def test_summary_footer_prints_once_per_endpoint():
    out = StringIO()
    with patch("sys.stdout", out):
        print_autofind_summary([step(export=True), step(export=True, users=2)], None)
    assert out.getvalue().count("WARNING: metrics export failed (prometheus") == 1


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_cli(url: str, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pywrkr",
            "--autofind",
            "--start-users",
            "1",
            "--max-users",
            "2",
            "--step-duration",
            "1",
            "--timeout",
            "2",
            *extra,
            url,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_closed_port_exits_1():
    assert run_cli(f"http://127.0.0.1:{closed_port()}/").returncode == 1


def test_dead_prometheus_with_working_target_exits_4(tmp_path):
    out = tmp_path / "af.json"
    with CollectorReceiver() as target:
        proc = run_cli(
            f"{target.url}/",
            "--json",
            str(out),
            "--prom-remote-write",
            f"http://127.0.0.1:{closed_port()}/gw?token=hunter2",
        )
    assert proc.returncode == 4, proc.stdout + proc.stderr
    assert "WARNING: metrics export failed (prometheus" in proc.stdout
    data = json.loads(out.read_text())
    assert data["export_errors"] and all(s["export_errors"] for s in data["steps"])
    assert "hunter2" not in out.read_text()


def test_unwritable_json_and_all_failed_exits_1(tmp_path):
    bad = tmp_path  # a directory: passes the parent check, fails at write time
    assert run_cli(f"http://127.0.0.1:{closed_port()}/", "--json", str(bad)).returncode == 1


def test_unwritable_json_and_unsustainable_exits_2(tmp_path):
    bad = tmp_path  # a directory: passes the parent check, fails at write time
    with CollectorReceiver() as target:
        proc = run_cli(f"{target.url}/", "--json", str(bad), "--max-p95", "0.0000001")
    assert proc.returncode == 2, proc.stdout + proc.stderr
