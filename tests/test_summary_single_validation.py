"""A malformed or unsupported results file must not produce a verdict (#672)."""

import json
import math

import pytest

from pywrkr.compare import SCHEMA_VERSION, ResultsError, load_results, malformed_counter
from pywrkr.multi_baseline import load_multi_baseline
from tests.test_usage_exit_code import cli

GOOD = {"total_requests": 5, "total_errors": 0}
GATE = ("--threshold", "error_rate < 1%")

BAD_FIELDS = [
    ("total_requests", -1),
    ("total_requests", 1.5),
    ("total_requests", True),
    ("total_requests", "5"),
    ("total_requests", None),
    ("total_requests", float("nan")),
    ("total_errors", -1),
    ("total_errors", float("inf")),
    ("total_bytes", 1.5),
    ("schema_version", SCHEMA_VERSION + 1),
    ("schema_version", 999),
    ("schema_version", 0),
    ("schema_version", -1),
    ("schema_version", False),
    ("schema_version", 1.0),
    ("schema_version", "1"),
    ("schema_version", None),
]


def write(path, document):
    path.write_text(json.dumps(document))
    return str(path)


def refused(tmp_path, document, *extra):
    outputs, report = tmp_path / "outputs", tmp_path / "report.md"
    proc = cli(
        *("summary", write(tmp_path / "run.json", document), *GATE, *extra),
        *("--github-output", str(outputs), "--output", str(report)),
    )
    assert proc.returncode == 64, proc
    assert "all checks green" not in proc.stdout
    assert not outputs.exists() and not report.exists()
    return proc.stderr


@pytest.mark.parametrize(("field", "value"), BAD_FIELDS)
def test_a_bad_single_run_writes_no_verdict(tmp_path, field, value):
    assert field in refused(tmp_path, {**GOOD, field: value})


@pytest.mark.parametrize(("field", "value"), BAD_FIELDS)
def test_every_reader_applies_the_same_rule(tmp_path, field, value):
    bad = {**GOOD, "method": "GET", "url": "http://localhost/", field: value}
    single = write(tmp_path / "single.json", bad)
    if isinstance(value, float) and not math.isfinite(value):
        # Not measured: a comparison reports it as unknown and fails its rules.
        assert load_results(single)["total_requests"] is not None
        return
    with pytest.raises(ResultsError, match=field):
        load_results(single)
    multi = write(tmp_path / "multi.json", {"mode": "multi_url", "endpoints": [bad]})
    with pytest.raises(ResultsError, match=field):
        load_multi_baseline(multi)


def test_a_bad_endpoint_or_baseline_is_refused_too(tmp_path):
    for field, value in (("total_errors", -1), ("schema_version", 999)):
        document = {"mode": "multi_url", "endpoints": [GOOD, {**GOOD, field: value}]}
        message = refused(tmp_path, document)
        assert "endpoint #2" in message and field in message
        baseline = write(tmp_path / "base.json", {**GOOD, field: value})
        assert field in refused(tmp_path, GOOD, "--baseline", baseline)


def test_an_unsupported_version_applies_to_every_kind_of_file(tmp_path):
    for kind in (
        {"mode": "multi_url", "endpoints": [GOOD]},
        {"max_sustainable_users": 5, "steps": [{"users": 5, "total_requests": 9, "passed": True}]},
    ):
        path = write(tmp_path / "run.json", {**kind, "schema_version": 999})
        proc = cli("summary", path)
        assert proc.returncode == 64, proc
        assert "schema_version 999 is newer" in proc.stderr
        write(tmp_path / "run.json", kind)
        control = cli("summary", path)
        assert control.returncode == 0, control


def test_a_file_without_a_request_count_is_no_result(tmp_path):
    assert "total_requests" in refused(tmp_path, {"hello": 1})


def test_step_counters_feed_a_gate_as_well(tmp_path):
    steps = {"a\n::error::": {"count": 5, "errors": -5}}
    message = refused(
        tmp_path, {**GOOD, "step_stats": steps}, "--threshold", "step:a error_rate < 1%"
    )
    assert "step_stats errors" in message and "::error::" not in message
    old = {**GOOD, "step_stats": {"a": {"error_rate": 0.0}, "b": {"count": None, "errors": 0}}}
    assert malformed_counter(old) is None


@pytest.mark.parametrize(
    "document",
    [
        {"total_requests": 5, "total_errors": 0},
        {"total_requests": 5},
        {"schema_version": 1, "total_requests": 5.0, "total_errors": 0, "total_bytes": 0},
        # A WebSocket run counts more errors than messages; that is not malformed.
        {"total_requests": 4, "total_errors": 6},
    ],
    ids=["unversioned", "only-requests", "versioned", "more-errors-than-requests"],
)
def test_valid_files_are_still_read(tmp_path, document):
    path = write(tmp_path / "run.json", document)
    outputs = tmp_path / "outputs"
    proc = cli("summary", path, "--github-output", str(outputs))
    assert proc.returncode == 0, proc
    assert "total_requests=" in outputs.read_text()


def test_the_unversioned_control_passes_the_gate(tmp_path):
    proc = cli("summary", write(tmp_path / "run.json", GOOD), *GATE)
    assert proc.returncode == 0, proc
    assert "all checks green" in proc.stdout
