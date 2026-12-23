"""The terminal, ``summary``, ``compare`` and the pytest plugin share their format rules (#746)."""

import io
import json
import math
from fractions import Fraction

import pytest

import pytest_pywrkr
from pywrkr import ci, compare, streaming
from pywrkr.api import ThresholdVerdict
from pywrkr.config import StepResult
from pywrkr.reporting import (
    parse_threshold,
    print_autofind_summary,
    print_threshold_results,
)

STEP = {"count": 40, "errors": 0, "requests_per_sec": 20.0, "error_rate": 0.0, "p95": 0.02}


def _results(**changes) -> dict:
    return {
        "schema_version": 1,
        "duration_sec": 2.0,
        "requests_per_sec": 21851.5,
        "total_requests": 43703,
        "total_errors": 0,
        "total_bytes": 5_000_000,
        "transfer_per_sec_bytes": 43694.0,
        "latency": {"min": 0.0002, "max": 1.234, "mean": 0.01},
        "percentiles": {"p50": 0.0002, "p95": 0.02, "p99": 0.3},
        "step_stats": {"a": dict(STEP)},
        **changes,
    }


VALUES = [
    ("transfer_rate > 1", "42.67KB/s"),
    ("total_bytes > 1", "4.77MB"),
    ("max_latency < 9s", "1.234s"),
    ("p50 < 1s", "200.00us"),
    ("total_requests > 1", "43,703"),
    ("rps > 1", "21,851.50"),
    ("error_rate < 1%", "0.00%"),
    ("step:a rps > 1", "20.00"),
]


@pytest.mark.parametrize(("expression", "shown"), VALUES)
def test_a_threshold_shows_the_same_value_everywhere(expression, shown):
    threshold = parse_threshold(expression)
    outcomes = ci.evaluate_from_results(_results(), [threshold])
    actual = outcomes[0].actual
    out = io.StringIO()
    print_threshold_results([(threshold, actual, True)], file=out)
    assert f" {shown}     PASS" in out.getvalue()
    assert f"actual {shown}\n" in ci.render_markdown(_results(), outcomes)

    endpoints = {"mode": "multi_url", "endpoints": [_results(url="http://h/")]}
    rows = ci.endpoint_outcomes(endpoints, [threshold])
    assert f"| {shown} | ✅ pass |" in ci.render_markdown(endpoints, outcomes, endpoint_rows=rows)

    verdict = ThresholdVerdict(expression, threshold.metric, actual, True)
    assert pytest_pywrkr._format_metric(verdict) == shown


def _comparison(fmt: str, rules: tuple[str, ...] = ()) -> str:
    current = _results(
        transfer_per_sec_bytes=45742.0,
        total_bytes=4_998_976,
        step_stats={"a": {**STEP, "requests_per_sec": 25.0}},
    )
    report = compare.compare_results(
        _results(), current, [compare.parse_fail_on(r) for r in rules], ["base.json"]
    )
    if fmt == "summary":
        return ci.render_markdown(current, comparison=report)
    out = io.StringIO()
    compare.render_report(report, fmt, out)
    return out.getvalue()


def test_a_comparison_shows_bytes_like_the_terminal():
    rate = "| transfer_rate | 42.67KB/s | 44.67KB/s | +2.00KB/s | +4.69% |"
    assert rate in _comparison("markdown")
    assert "| total_bytes | 4.77MB | 4.77MB | -1.00KB | -0.02% |" in _comparison("markdown")
    assert "| transfer_rate | 42.67KB/s | 44.67KB/s | +4.69% |" in _comparison("summary")
    assert "42.67KB/s" in _comparison("table")


def test_the_json_comparison_keeps_exact_numbers():
    payload = json.loads(_comparison("json", ("total_bytes > +10", "step:a.requests_per_sec > +1")))
    metrics = {m["metric"]: m for m in payload["metrics"]}
    assert metrics["transfer_rate"]["unit"] == "bytes"
    assert (metrics["transfer_rate"]["current"], metrics["transfer_rate"]["delta"]) == (45742, 2048)
    assert metrics["step:a.requests_per_sec"]["unit"] == metrics["rps"]["unit"] == "rate"
    assert metrics["step:a.count"]["unit"] == "count"
    assert [r["reason"] for r in payload["rules"]] == [
        "-1,024B within total_bytes > +10",
        "+5.00 exceeded step:a.requests_per_sec > +1",
    ]


def test_both_markdown_reports_have_the_same_comparison():
    rules = ("p95 > +10%", "rps < +1%", "step:gone.p95 > +1%")
    full = _comparison("markdown", rules).splitlines()
    short = _comparison("summary", rules).splitlines()
    start = full.index("Baseline: `base.json`")
    end = max(i for i, line in enumerate(full) if line.startswith("- "))
    expected = [
        "| " + " | ".join(cells[:3] + cells[4:]) + " |"
        if len(cells := line.strip("| ").split(" | ")) == 5
        else line
        for line in full[start : end + 1]
    ]
    first = short.index("Baseline: `base.json`")
    assert short[first : first + len(expected)] == expected
    assert {line[2] for line in expected if line.startswith("- ")} == {"✅", "❌", "⚠"}


def test_summary_explains_an_unmeasured_step_percentile_per_endpoint():
    note = "Note: p99.9 is recorded only for runs with at least 1,000 latency samples."
    with_step, without = _results(url="http://h/1"), _results(url="http://h/2", step_stats={})
    for expression, endpoints, count in (
        ("step:a p99.9 < 1s", [without, with_step, with_step], 1),
        ("step:a p99.9 < 1s", [without], 0),  # the step never ran: samples are not the reason
        ("step:a p95 < 1s", [without, with_step], 0),
        ("p99.9 < 1s", [without, with_step], 1),
    ):
        results = {"mode": "multi_url", "endpoints": endpoints}
        rows = ci.endpoint_outcomes(results, [parse_threshold(expression)])
        text = ci.render_markdown(results, [o for _, b in rows for o in b], endpoint_rows=rows)
        assert text.count(note) == count, expression


def _step(**changes) -> StepResult:
    values = {
        "users": 10,
        "rps": 100.0,
        "p50": 0.0002,
        "p95": 0.00031,
        "p99": 1.234,
        "error_rate": 0.0,
        "total_requests": 100,
        "total_errors": 0,
        "passed": True,
    }
    return StepResult(**{**values, **changes})


def test_the_autofind_table_shows_latencies_below_a_millisecond(capsys):
    print_autofind_summary([_step(), _step(users=20, passed=False, measured=False)], 10)
    lines = capsys.readouterr().out.splitlines()
    header = next(line for line in lines if "Users |" in line)
    fast, unmeasured = (next(x for x in lines if x.startswith(f"  {n:>5} |")) for n in (10, 20))
    assert [c.strip() for c in fast.split("|")[2:5]] == ["200.00us", "310.00us", "1.234s"]
    assert [c.strip() for c in unmeasured.split("|")[2:5]] == ["-"] * 3
    bars = [[i for i, c in enumerate(line) if c == "|"] for line in (header, fast, unmeasured)]
    assert bars[0] == bars[1] == bars[2]


def test_window_percentiles_use_the_exact_rank(monkeypatch):
    """The floating-point rank of p99.9 is one too high for some counts, 1000 among them."""
    monkeypatch.setattr(streaming, "_WINDOW_PERCENTILES", (50, 95, 99, 99.9))
    for n in (1, 2, 999, 1000, 3000, 9000):
        got = streaming.window_percentiles([float(i) for i in range(1, n + 1)])
        for name, value in got.items():
            assert value == math.ceil(Fraction(name[1:]) * n / 100), (n, name)


def test_higher_is_better_is_the_same_for_a_step_and_the_run():
    report = compare.compare_results(_results(), _results())
    better = {d.metric: d.higher_is_better for d in report.metrics}
    for field, metric in (
        ("requests_per_sec", "rps"),
        ("count", "total_requests"),
        ("errors", "total_errors"),
        ("error_rate", "error_rate"),
        ("p95", "p95"),
    ):
        assert better[f"step:a.{field}"] is better[metric], field
    assert better["rps"] and not better["p95"]


def test_a_baseline_average_covers_only_comparable_metrics():
    runs = [{**_results(), "template_errors": n, "total_errors": n} for n in (1, 3)]
    merged = compare.average_results(runs)
    assert merged["total_errors"] == 2
    assert merged["template_errors"] == 1  # the first run's, like every other key
