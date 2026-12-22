"""Averaging a glob must not change an exact rule boundary."""

import pytest

from pywrkr.compare import average_results, compare_results, parse_fail_on


def results(value):
    return {
        "total_requests": 100,
        "percentiles": {"p95": value},
        "step_stats": {"fetch": {"count": 100, "p95": value}},
    }


@pytest.mark.parametrize("values", [(0.1, 0.7), (0.7, 0.1)])
@pytest.mark.parametrize("metric", ["p95", "step:fetch.p95"])
@pytest.mark.parametrize("change", ["+50ms", "+12.5%"])
def test_mean_at_and_just_above_boundary(values, metric, change):
    baseline = average_results([results(v) for v in values])
    rules = [parse_fail_on(f"{metric} > {change}")]
    assert not compare_results(baseline, results(0.45), rules).regressed
    assert compare_results(baseline, results(0.450001), rules).regressed
