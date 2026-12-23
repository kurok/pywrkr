"""``pywrkr summary`` refuses a malformed ``--autofind`` file before it writes anything (#685)."""

from __future__ import annotations

import json

import pytest

from pywrkr.ci import load_results
from tests.test_usage_exit_code import cli

GOOD_STEP = {"users": 2, "total_requests": 3, "passed": True}
NAN, INFINITY = float("nan"), float("inf")


def _write(tmp_path, steps, maximum, **more):
    path = tmp_path / "ramp.json"
    path.write_text(json.dumps({"steps": steps, "max_sustainable_users": maximum, **more}))
    return str(path)


@pytest.mark.parametrize(
    ("steps", "maximum", "message"),
    [
        ([], -2, "max_sustainable_users must be a whole number >= 1 or null"),
        (1, 5, "steps must be an array"),
        (
            [{**GOOD_STEP, "total_requests": "bad"}],
            2,
            "steps[0].total_requests must be a whole number >= 0",
        ),
    ],
)
def test_the_reported_files_are_usage_errors_without_output(tmp_path, steps, maximum, message):
    outputs, report = tmp_path / "outputs", tmp_path / "report.md"
    ramp = _write(tmp_path, steps, maximum)
    done = cli("summary", ramp, "--github-output", str(outputs), "--output", str(report))
    assert done.returncode == 64, done
    assert done.stdout == ""
    assert done.stderr == f"Error: {ramp}: {message}\n"
    assert not report.exists() and not outputs.exists()


@pytest.mark.parametrize(
    ("steps", "maximum", "field"),
    [
        ({}, None, "steps"),
        (None, None, "steps"),
        ([GOOD_STEP, "x"], 2, "steps[1]"),
        ([GOOD_STEP], True, "max_sustainable_users"),
        ([GOOD_STEP], 0, "max_sustainable_users"),
        ([GOOD_STEP], 2.0, "max_sustainable_users"),
        ([GOOD_STEP], "2", "max_sustainable_users"),
        # A user count that no step supports is not a result.
        ([], 5, "max_sustainable_users"),
        ([GOOD_STEP], 5, "max_sustainable_users"),
        ([{**GOOD_STEP, "passed": False}], 2, "max_sustainable_users"),
        ([{**GOOD_STEP, "interrupted": True}], 2, "max_sustainable_users"),
        ([{**GOOD_STEP, "measured": False}], 2, "max_sustainable_users"),
    ],
)
def test_malformed_results(tmp_path, steps, maximum, field):
    with pytest.raises(ValueError) as exc:
        load_results(_write(tmp_path, steps, maximum))
    assert f"ramp.json: {field} must be " in str(exc.value)


@pytest.mark.parametrize(
    ("key", "values"),
    [
        ("users", [None, 0, -1, 1.5, "2", True]),
        ("total_requests", [None, -1, 1.5, NAN]),
        ("passed", [None, 1, "yes"]),
        ("interrupted", [None, 0, "no"]),
        ("measured", [None, 1]),
        ("p95", ["1", -0.1, NAN, INFINITY, 10**400, True]),
        ("rps", [[], NAN]),
        ("error_rate", [{}, -1]),
    ],
)
def test_malformed_step_values(tmp_path, key, values):
    for value in values:
        path = _write(tmp_path, [GOOD_STEP, {**GOOD_STEP, key: value}], 2)
        with pytest.raises(ValueError) as exc:
            load_results(path)
        assert f"steps[1].{key} must be " in str(exc.value), value


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("config", ["x"]),
        ("interrupted", "yes"),
        ("limit_found", "yes"),
        ("interrupted", True),  # with a result, which an interrupted ramp never has
        ("step_duration", 10**400),
        ("export_errors", ["x"]),
        ("export_errors", {"a": 1}),
    ],
)
def test_malformed_keys_around_the_steps(tmp_path, key, value):
    with pytest.raises(ValueError, match=" must be "):
        load_results(_write(tmp_path, [GOOD_STEP], 2, **{key: value}))


@pytest.mark.parametrize(
    ("steps", "maximum", "more", "code", "text"),
    [
        # The keys that the first version with --autofind wrote.
        (
            [
                {
                    **GOOD_STEP,
                    "rps": 1.5,
                    "p50": 0.1,
                    "p95": 0.2,
                    "p99": 0.2,
                    "error_rate": 0.0,
                    "total_errors": 0,
                }
            ],
            2,
            {},
            0,
            "**Max sustainable users:** at least 2 (no step failed)\n",
        ),
        ([{**GOOD_STEP, "passed": False}], None, {}, 2, "none found"),
        ([], None, {"interrupted": True}, 0, "interrupted"),
        (
            [GOOD_STEP, {**GOOD_STEP, "users": 4, "passed": False, "interrupted": True}],
            None,
            {"interrupted": True},
            0,
            "interrupted",
        ),
        (
            [{**GOOD_STEP, "p95": None}],
            2,
            {"config": None, "export_errors": None},
            0,
            "** at least 2",
        ),
    ],
)
def test_valid_ramps_are_still_reported(tmp_path, steps, maximum, more, code, text):
    done = cli("summary", _write(tmp_path, steps, maximum, **more))
    assert done.returncode == code, done
    assert text in done.stdout


def test_a_real_ramp_is_accepted(tmp_path):
    """The writer and this check must agree."""
    from pywrkr.config import AutofindConfig, StepResult
    from pywrkr.workers import _write_autofind_json

    def step(users, passed, **more):
        return StepResult(users, 1.0, 0.1, 0.2, 0.3, 0.0, 9, 0, passed, **more)

    path = str(tmp_path / "ramp.json")
    config = AutofindConfig(url="http://h/", json_output=path)
    failure = {"exporter": "otel", "endpoint": "e", "phase": "final", "error": "x"}
    for steps, maximum in (
        ([step(1, True), step(2, False, export_errors=[failure], cut_off=1, stalled=True)], 1),
        ([step(1, False, measured=False)], None),
        ([step(1, True), step(2, False, interrupted=True)], None),
        ([], None),
    ):
        _write_autofind_json(config, steps, maximum)
        assert load_results(path)["max_sustainable_users"] == maximum
