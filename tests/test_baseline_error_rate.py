"""Aggregate error rates have one vote per measured run."""

import json

import pytest

from pywrkr.compare import compare_results, load_baseline, metric_value, parse_fail_on


@pytest.mark.parametrize("reverse", [True, False])
def test_glob_averages_run_error_rates_without_weighting_by_traffic(tmp_path, reverse):
    runs = [(1, 1), (99, 0), (0, 0)]
    if reverse:
        runs.reverse()
    for index, (total, errors) in enumerate(runs):
        (tmp_path / f"{index}.json").write_text(
            json.dumps({"total_requests": total, "total_errors": errors})
        )
    baseline, _ = load_baseline(str(tmp_path / "*.json"))
    assert metric_value(baseline, "error_rate") == 50
    rule = parse_fail_on("error_rate > +1")
    for errors, regressed in [(10, False), (51, False), (52, True)]:
        current = {"total_requests": 100, "total_errors": errors}
        assert compare_results(baseline, current, [rule]).regressed is regressed


def test_zero_request_glob_is_unmeasured(tmp_path):
    for name in ["a", "b"]:
        (tmp_path / f"{name}.json").write_text('{"total_requests":0,"total_errors":0}')
    baseline, _ = load_baseline(str(tmp_path / "*.json"))
    assert metric_value(baseline, "error_rate") is None
