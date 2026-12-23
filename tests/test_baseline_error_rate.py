"""The error rate of an averaged baseline is pooled over its runs (#673)."""

from __future__ import annotations

import itertools
import json

import pytest

from pywrkr.compare import average_results, compare_results, metric_value, parse_fail_on
from tests.test_usage_exit_code import cli


def results(total, errors):
    return {
        "total_requests": total,
        "total_errors": errors,
        "step_stats": {"only": {"count": total, "errors": errors}},
    }


METRICS = pytest.mark.parametrize("metric", ["error_rate", "step:only.error_rate"])


@METRICS
@pytest.mark.parametrize("idle", [0, 3], ids=["all busy", "with idle runs"])
def test_every_request_has_the_same_weight(metric, idle):
    runs = [(1, 1), (99, 0), *[(0, 0)] * idle]
    for order in set(itertools.permutations(runs)):
        baseline = average_results([results(*run) for run in order])
        assert metric_value(baseline, metric) == 1.0


@METRICS
def test_a_glob_equals_one_file_with_all_its_requests(metric):
    parts = [(100, 3), (250, 0), (50, 7)]
    pooled = results(sum(total for total, _ in parts), sum(errors for _, errors in parts))
    baseline = average_results([results(*part) for part in parts])
    assert metric_value(baseline, metric) == metric_value(pooled, metric) == 2.5


@METRICS
def test_runs_without_requests_have_no_rate(metric):
    baseline = average_results([results(0, 0), results(0, 0)])
    assert metric_value(baseline, metric) is None
    report = compare_results(baseline, results(100, 0), [parse_fail_on(f"{metric} > +1")])
    assert report.regressed  # not evaluated, which never passes


@METRICS
def test_a_change_at_the_limit_is_no_regression(metric):
    rules = [parse_fail_on(f"{metric} > +1")]
    for totals in itertools.product((100, 200, 300, 700), repeat=3):
        baseline = average_results([results(total, total // 100) for total in totals])
        assert not compare_results(baseline, results(100, 2), rules).regressed, totals
        assert compare_results(baseline, results(10000, 201), rules).regressed, totals
    # The same for two single files: 2/3 % and 5/3 %.
    assert not compare_results(results(300, 2), results(300, 5), rules).regressed


@pytest.mark.parametrize(("errors", "code"), [(2, 0), (10, 3)])
def test_the_command_line_uses_the_pooled_rate(tmp_path, errors, code):
    files = {"s-a": (1, 1), "s-b": (99, 0), "current": (100, errors)}
    for name, run in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(results(*run)))
    paths = [str(tmp_path / "s-*.json"), str(tmp_path / "current.json")]
    done = cli("compare", *paths, "--fail-on", "error_rate > +1", "--format", "json")
    assert done.returncode == code, done
    metric = next(m for m in json.loads(done.stdout)["metrics"] if m["metric"] == "error_rate")
    assert (metric["baseline"], metric["current"]) == (1.0, float(errors))
