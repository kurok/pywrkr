"""`summary` renders an --autofind result as a ramp (#473).

The file holds a ramp of steps, not the metrics of one run. `summary` used to
print an empty metrics table whose header presented the offered pool size
("10 connections") as the load. These tests assert whole table rows and the
whole outputs dict, so a wrong column, a hard-coded value or a verdict shown
as "pass" cannot slip through.
"""

from __future__ import annotations

import json

import pytest

from pywrkr.ci import render_markdown, summary_outputs
from tests.test_usage_exit_code import cli


def _step(users, rps, p50, p95, p99, err, total, *, passed=True, **extra) -> dict:
    step = {
        "users": users,
        "rps": rps,
        "p50": p50,
        "p95": p95,
        "p99": p99,
        "error_rate": err,
        "total_requests": total,
        "total_errors": 0,
        "passed": passed,
        "interrupted": False,
        "measured": True,
    }
    step.update(extra)
    return step


def _doc(steps, max_sustainable, *, interrupted=False, export_errors=()) -> dict:
    return {
        "schema_version": 1,
        "pywrkr_version": "4.0.3",
        "url": "http://h/",
        "step_duration": 1.0,
        "max_error_rate": 1.0,
        "max_p95": 0.5,
        "max_sustainable_users": max_sustainable,
        "interrupted": interrupted,
        "steps": steps,
        "export_errors": list(export_errors),
        "tags": {},
        "config": {
            "mode": "autofind",
            "url": "http://h/",
            "url_host": "h",
            "connections": 10,
            "start_users": 1,
            "max_users": 8,
        },
    }


# Steps in run order, as the ramp refines: it doubles up to the first failure
# (8), then searches between the last pass (4) and that failure, so the order
# is not sorted and the last step is not the one that was found.
REFINED = [
    _step(1, 100.0, 0.001, 0.004, 0.005, 0.0, 100),
    _step(2, 180.0, 0.002, 0.02, 0.03, 0.5, 180),
    _step(4, 300.0, 0.003, 0.2, 0.25, 0.0, 300),
    _step(8, 310.0, 0.4, 1.5, 2.0, 12.5, 310, passed=False),
    _step(6, 330.0, 0.006, 0.3, 0.35, 0.25, 330),
    _step(7, 320.0, 0.05, 0.9, 1.2, 2.0, 320, passed=False),
]


def test_found_renders_every_step_in_run_order():
    lines = render_markdown(_doc(REFINED, 6)).splitlines()
    table = [line for line in lines if line.startswith("|")]
    assert table == [
        "| Users | req/s | p50 | p95 | p99 | Error rate | Step |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        "| 1 | 100.00 | 1.00ms | 4.00ms | 5.00ms | 0.00% | pass |",
        "| 2 | 180.00 | 2.00ms | 20.00ms | 30.00ms | 0.50% | pass |",
        "| 4 | 300.00 | 3.00ms | 200.00ms | 250.00ms | 0.00% | pass |",
        "| 8 | 310.00 | 400.00ms | 1.500s | 2.000s | 12.50% | **fail** |",
        "| 6 | 330.00 | 6.00ms | 300.00ms | 350.00ms | 0.25% | pass |",
        "| 7 | 320.00 | 50.00ms | 900.00ms | 1.200s | 2.00% | **fail** |",
    ]
    assert lines[-1] == "**Max sustainable users:** 6"
    assert "| Metric | Value |" not in lines


def test_header_names_the_ramp_not_the_pool():
    header = next(
        line for line in render_markdown(_doc(REFINED, 6)).splitlines() if line.startswith("`")
    )
    assert header == "`h` · `autofind` · `1-8 users` · `1s per step`"


def test_found_outputs_come_from_the_step_at_the_found_count():
    # Step 6: neither the first, the last, nor the one with the most users.
    assert summary_outputs(_doc(REFINED, 6), ()) == {
        "p50": "0.0060",
        "p95": "0.3000",
        "p99": "0.3500",
        "rps": "330.00",
        "error_rate": "0.2500",
        "total_requests": "1540",
        "max_sustainable_users": "6",
        "passed": "true",
    }


def test_none_found():
    steps = [_step(1, 50.0, 0.4, 1.5, 2.0, 0.0, 50, passed=False)]
    doc = _doc(steps, None)
    lines = render_markdown(doc).splitlines()
    assert "| 1 | 50.00 | 400.00ms | 1.500s | 2.000s | 0.00% | **fail** |" in lines
    assert lines[-1] == "**Max sustainable users:** none found within the ramp."
    assert summary_outputs(doc, ()) == {
        "p50": "",
        "p95": "",
        "p99": "",
        "rps": "",
        "error_rate": "",
        "total_requests": "50",
        "max_sustainable_users": "",
        "passed": "false",
    }


def test_interrupted_ramp_is_inconclusive_and_reports_no_numbers():
    steps = [
        _step(1, 100.0, 0.001, 0.004, 0.005, 0.0, 100),
        _step(2, 40.0, 0.002, 0.02, 0.03, 0.0, 40, passed=False, interrupted=True),
    ]
    doc = _doc(steps, None, interrupted=True)
    lines = render_markdown(doc).splitlines()
    assert "| 1 | 100.00 | 1.00ms | 4.00ms | 5.00ms | 0.00% | pass |" in lines
    assert "| 2 | 40.00 | 2.00ms | 20.00ms | 30.00ms | 0.00% | interrupted |" in lines
    assert lines[-1] == "**Max sustainable users:** inconclusive — the ramp was interrupted."
    # The last passing step is not a result: nothing was found.
    assert summary_outputs(doc, ()) == {
        "p50": "",
        "p95": "",
        "p99": "",
        "rps": "",
        "error_rate": "",
        "total_requests": "140",
        "max_sustainable_users": "",
        "passed": "false",
    }


def test_step_without_samples_is_not_measured_and_shows_no_latency():
    steps = [_step(1, 0.0, 0.0, 0.0, 0.0, 100.0, 5, passed=False, measured=False)]
    lines = render_markdown(_doc(steps, None)).splitlines()
    assert "| 1 | 0.00 | - | - | - | 100.00% | not measured |" in lines
    assert "us" not in "".join(line for line in lines if line.startswith("| 1 "))


def test_a_step_interrupted_before_any_sample_says_interrupted():
    steps = [_step(1, 0.0, 0.0, 0.0, 0.0, 0.0, 0, passed=False, interrupted=True, measured=False)]
    lines = render_markdown(_doc(steps, None, interrupted=True)).splitlines()
    assert "| 1 | 0.00 | - | - | - | 0.00% | interrupted |" in lines


def test_failed_metrics_export_is_reported():
    errors = [{"exporter": "otlp", "endpoint": "http://c:4318", "error": "refused"}]
    text = render_markdown(_doc(REFINED, 6, export_errors=errors))
    assert (
        "> :warning: metrics export failed (`otlp` `http://c:4318`): `refused`" in text.splitlines()
    )
    assert text.splitlines()[-1].startswith("> :warning:")


@pytest.mark.parametrize(
    ("doc", "code"),
    [
        (_doc(REFINED, 6), 0),
        (_doc([_step(1, 50.0, 0.4, 1.5, 2.0, 0.0, 50, passed=False)], None), 2),
        (_doc([_step(1, 9.0, 0.1, 0.2, 0.3, 0.0, 9, interrupted=True)], None, interrupted=True), 0),
        (
            _doc(
                REFINED,
                6,
                export_errors=[{"exporter": "otlp", "endpoint": "http://c:4318", "error": "x"}],
            ),
            4,
        ),
    ],
    ids=["found", "none-found", "interrupted", "export-failed"],
)
def test_summary_exit_code(doc, code, tmp_path):
    """0 found, 2 none found, 0 interrupted (the run itself exits 130), 4 export failed."""
    path = tmp_path / "af.json"
    path.write_text(json.dumps(doc))
    proc = cli("summary", str(path))
    assert proc.returncode == code, proc.stdout + proc.stderr
    assert "| Users | req/s |" in proc.stdout
