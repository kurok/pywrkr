"""Reject malformed single-run documents before emitting a verdict."""

import json

import pytest

from tests.test_usage_exit_code import cli


@pytest.mark.parametrize(
    "field,value",
    [
        ("total_requests", -1),
        ("total_errors", -1),
        ("total_bytes", 1.5),
        ("total_requests", True),
        ("schema_version", 999),
        ("schema_version", False),
        ("schema_version", 0),
    ],
)
def test_invalid_single_run_does_not_write_outputs(tmp_path, field, value):
    report = tmp_path / "run.json"
    outputs = tmp_path / "outputs"
    report.write_text(json.dumps({"total_requests": 1, "total_errors": 0, field: value}))
    proc = cli(
        "summary", str(report), "--threshold", "error_rate < 1%", "--github-output", str(outputs)
    )
    assert proc.returncode == 64, proc
    assert field in proc.stderr
    assert "all checks green" not in proc.stdout
    assert not outputs.exists()


def test_unversioned_legacy_summary_still_works(tmp_path):
    report = tmp_path / "run.json"
    report.write_text('{"total_requests": 1}')
    assert cli("summary", str(report)).returncode == 0
