"""Malformed ramps cannot publish partial or successful verdicts."""

import json

import pytest

from tests.test_usage_exit_code import cli


@pytest.mark.parametrize(
    "steps,maximum,field",
    [
        ([], -2, "max_sustainable_users"),
        ([{"users": 2, "total_requests": 3, "passed": True, "p95": 10**400}], 2, "p95"),
        ([], True, "max_sustainable_users"),
        ([], 5, "max_sustainable_users"),
        (1, 5, "steps"),
        ([None], None, "steps"),
        ([{"users": 2, "total_requests": "bad", "passed": True}], 2, "total_requests"),
        ([{"users": 2, "total_requests": 3, "passed": "no"}], 2, "passed"),
        ([{"users": 2, "total_requests": 3, "passed": True, "p95": "bad"}], 2, "p95"),
        ([{"users": 2, "total_requests": 3, "passed": False}], 2, "max_sustainable_users"),
    ],
)
def test_invalid_ramp_is_a_usage_error(tmp_path, steps, maximum, field):
    ramp = tmp_path / "ramp.json"
    ramp.write_text(json.dumps({"steps": steps, "max_sustainable_users": maximum}))
    output, report = tmp_path / "output", tmp_path / "report"
    proc = cli("summary", str(ramp), "--github-output", str(output), "--output", str(report))
    assert proc.returncode == 64, proc
    assert field in proc.stderr
    assert "Traceback" not in proc.stderr
    assert not report.exists() and not output.exists()


@pytest.mark.parametrize("interrupted,expected", [(False, 2), (True, 0)])
def test_ramp_without_result_is_still_reported(tmp_path, interrupted, expected):
    ramp = tmp_path / "ramp.json"
    ramp.write_text(
        json.dumps({"steps": [], "max_sustainable_users": None, "interrupted": interrupted})
    )
    proc = cli("summary", str(ramp))
    assert proc.returncode == expected, proc
    assert "Max sustainable users" in proc.stdout
