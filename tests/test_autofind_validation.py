"""Malformed ramps cannot publish partial or successful verdicts."""

import json

import pytest

from pywrkr.ci import load_results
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


STEP = {"users": 2, "total_requests": 3, "passed": True}


def write_ramp(tmp_path, **fields):
    path = tmp_path / "ramp.json"
    path.write_text(json.dumps({"steps": [STEP], "max_sustainable_users": 2, **fields}))
    return str(path)


@pytest.mark.parametrize(
    "fields,message",
    [
        ({"steps": 1}, "steps must be an array"),
        ({"steps": [None]}, r"steps\[0\] must be an object"),
        ({"max_sustainable_users": 0}, "must be a positive integer or null"),
        ({"max_sustainable_users": True}, "must be a positive integer or null"),
        ({"max_sustainable_users": 5}, "must identify a passing step"),
        ({"interrupted": True}, "must identify a passing step"),
        ({"interrupted": "no"}, "interrupted must be a boolean"),
        ({"config": []}, "config must be an object"),
        ({"steps": [{**STEP, "users": 0}]}, r"steps\[0\]: invalid users count"),
        ({"steps": [STEP, {**STEP, "total_errors": -1}]}, r"steps\[1\]: invalid total_errors"),
        ({"steps": [{**STEP, "measured": 1}]}, "measured must be a boolean"),
        ({"steps": [{**STEP, "measured": False}]}, "must identify a passing step"),
        ({"steps": [{**STEP, "p95": 10**400}]}, "invalid p95 measurement"),
        ({"steps": [{**STEP, "rps": -1}]}, "invalid rps measurement"),
        ({"steps": [{**STEP, "error_rate": float("nan")}]}, "invalid error_rate measurement"),
        ({"schema_version": 999}, "unsupported schema_version 999"),
    ],
)
def test_load_results_names_the_bad_field(tmp_path, fields, message):
    with pytest.raises(ValueError, match=message):
        load_results(write_ramp(tmp_path, **fields))


def test_load_results_accepts_a_valid_ramp(tmp_path):
    step = {**STEP, "total_errors": 0, "p95": None, "rps": 1.5, "measured": True}
    failed = {"users": 4, "total_requests": 3, "passed": False}
    data = load_results(write_ramp(tmp_path, steps=[step, failed], interrupted=False, config={}))
    assert data["max_sustainable_users"] == 2
