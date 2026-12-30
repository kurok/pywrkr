"""The error rate of an averaged baseline is pooled over its runs (#673)."""

from __future__ import annotations

import itertools
import json

import pytest

from pywrkr.compare import average_results, compare_results, metric_value, parse_fail_on
from tests.helpers import cli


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


def test_a_legacy_idle_run_preserves_the_exact_pooled_rate():
    idle = {"total_requests": 0}
    baseline = average_results([results(300, 2), idle])
    assert metric_value(baseline, "total_errors") == 1.0
    assert metric_value(baseline, "error_rate") == 2 / 3
    assert idle == {"total_requests": 0}

    rule = parse_fail_on("error_rate > +1")
    assert not compare_results(baseline, results(300, 5), [rule]).regressed
    assert compare_results(baseline, results(300, 6), [rule]).regressed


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


@pytest.mark.parametrize("reverse", [False, True], ids=["legacy first", "legacy last"])
@pytest.mark.parametrize(
    ("legacy_requests", "baseline_errors", "baseline_rate", "status"),
    [(0, 0.5, 10.0, "fail"), (10, None, None, "unknown")],
    ids=["idle legacy run", "busy legacy run"],
)
def test_a_glob_pools_legacy_error_counters(
    tmp_path, reverse, legacy_requests, baseline_errors, baseline_rate, status
):
    baselines = [{"total_requests": legacy_requests}, results(10, 1)]
    if reverse:
        baselines.reverse()
    for i, baseline in enumerate(baselines):
        (tmp_path / f"s-{i}.json").write_text(json.dumps(baseline))
    current = tmp_path / "current.json"
    current.write_text(json.dumps(results(10, 2)))

    done = cli(
        "compare",
        str(tmp_path / "s-*.json"),
        str(current),
        "--fail-on",
        "error_rate > +1",
        "--fail-on",
        "total_errors > +1",
        "--format",
        "json",
    )

    assert done.returncode == 3, done
    report = json.loads(done.stdout)
    metrics = {m["metric"]: m for m in report["metrics"]}
    assert (metrics["error_rate"]["baseline"], metrics["error_rate"]["current"]) == (
        baseline_rate,
        20.0,
    )
    assert metrics["total_errors"]["baseline"] == baseline_errors
    assert {rule["metric"]: rule["status"] for rule in report["rules"]} == {
        "error_rate": status,
        "total_errors": status,
    }
