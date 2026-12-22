"""Averaging a baseline glob must not move the exact limit of a rule (#671)."""

import itertools
import json

import pytest

from pywrkr.compare import average_results, compare_results, parse_fail_on
from tests.test_usage_exit_code import cli


def results(value):
    return {
        "total_requests": 100,
        "percentiles": {"p95": value},
        "step_stats": {"fetch": {"count": 100, "p95": value}},
    }


@pytest.mark.parametrize("metric", ["p95", "step:fetch.p95"])
@pytest.mark.parametrize(
    ("values", "change", "limit", "above"),
    [
        ((0.1, 0.7), "+50ms", 0.45, 0.450001),
        ((0.1, 0.7), "+12.5%", 0.45, 0.450001),
        # The mean is 4/3 ms. No decimal number of any length is equal to it.
        ((0.001, 0.001, 0.002), "+50%", 0.002, 0.00200001),
        ((0.1, 0.1, 0.2), "+200%", 0.4, 0.400001),
    ],
)
def test_mean_at_and_just_above_the_limit(metric, values, change, limit, above):
    rules = [parse_fail_on(f"{metric} > {change}")]
    for order in set(itertools.permutations(values)):
        baseline = average_results([results(v) for v in order])
        assert not compare_results(baseline, results(limit), rules).regressed
        assert compare_results(baseline, results(above), rules).regressed


def test_an_average_of_averages_stays_exact():
    once = average_results([results(v) for v in (0.001, 0.001, 0.002)])
    twice = average_results([once, once])
    rules = [parse_fail_on("p95 > +50%")]
    assert not compare_results(twice, results(0.002), rules).regressed


def test_a_mean_is_written_as_a_plain_number():
    baseline = average_results([results(0.1), results(0.7)])
    assert json.loads(json.dumps(baseline))["percentiles"] == {"p95": 0.4}


def test_a_change_too_large_for_a_float_is_a_regression():
    rules = [parse_fail_on("p95 > +10%")]
    report = compare_results(results(1e-300), results(1e300), rules)
    assert report.regressed
    assert "+inf%" in report.verdicts[0].reason


@pytest.mark.parametrize(("current", "code"), [(0.45, 0), (0.450001, 3)])
def test_the_command_line_on_a_glob(tmp_path, current, code):
    for name, value in (("s-a", 0.1), ("s-b", 0.7), ("current", current)):
        (tmp_path / f"{name}.json").write_text(json.dumps(results(value)))
    done = cli(
        "compare",
        str(tmp_path / "s-*.json"),
        str(tmp_path / "current.json"),
        "--fail-on",
        "p95 > +50ms",
    )
    assert done.returncode == code, done
