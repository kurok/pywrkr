"""A benchmark that misses its SLO once and meets it on the re-run must pass."""

import textwrap

import pytest

pytest_plugins = ["pytester"]

RERUN_CONFTEST = """
import pytest
from _pytest.runner import runtestprotocol

# What pytest-rerunfailures does: run the same item again until it passes.
@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    for attempt in range(2):
        item._initrequest()
        reports = runtestprotocol(item, nextitem=nextitem, log=False)
        print("ATTEMPT", attempt, [r.outcome for r in reports])
        if not any(r.failed for r in reports):
            break
    for report in reports:
        item.ihook.pytest_runtest_logreport(report=report)
    return True

@pytest.fixture(autouse=True)
def fake_run(monkeypatch):
    import pywrkr.api
    from pywrkr import Result
    from pywrkr.api import ThresholdVerdict
    from pywrkr.config import WorkerStats
    calls = pytest.calls = getattr(pytest, "calls", [])

    def run(url, **options):
        calls.append(url)
        ok = VERDICTS[len(calls) - 1]
        p95 = 0.01 if ok else 0.9
        data = {"total_requests": 10, "total_errors": 0, "requests_per_sec": 10.0,
                "duration_sec": 1.0, "percentiles": {"p95": p95}}
        return Result(data, WorkerStats(), (ThresholdVerdict("p95 < 200ms", "p95", p95, ok),))

    monkeypatch.setattr(pywrkr.api, "run", run)
"""


def outcome(pytester, verdicts):
    pytester.makeconftest(f"VERDICTS = {verdicts}\n" + textwrap.dedent(RERUN_CONFTEST))
    pytester.makepyfile(
        """
        import pytest

        @pytest.mark.pywrkr(url="http://127.0.0.1:9/", thresholds=["p95 < 200ms"])
        def test_slo(pywrkr_result):
            assert pywrkr_result.total_requests == 10
        """
    )
    return pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "--pywrkr-run", "-s", timeout=60
    )


def test_passing_rerun_is_not_failed_by_the_first_breach(pytester):
    result = outcome(pytester, [False, True])
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize("verdicts, expected", [([True], "passed"), ([False, False], "failed")])
def test_control_steady_verdicts(pytester, verdicts, expected):
    outcome(pytester, verdicts).assert_outcomes(**{expected: 1})
