"""Ctrl-C in a test body must stop the session, also after a breached threshold."""

import pytest

pytest_plugins = ["pytester"]

CONFTEST = """
import pytest

@pytest.fixture(autouse=True)
def fake_run(monkeypatch):
    import pywrkr.api
    from pywrkr import Result
    from pywrkr.api import ThresholdVerdict
    from pywrkr.config import WorkerStats

    def run(url, **options):
        data = {"total_requests": 10, "total_errors": 0, "percentiles": {"p95": 0.9}}
        verdict = ThresholdVerdict("p95 < 200ms", "p95", 0.9, PASSED)
        return Result(data, WorkerStats(), (verdict,))

    monkeypatch.setattr(pywrkr.api, "run", run)
"""

TESTS = """
import pytest

@pytest.mark.pywrkr(url="http://127.0.0.1:9/", thresholds=["p95 < 200ms"])
def test_one(pywrkr_result):
    raise EXCEPTION

def test_two():
    pass
"""


@pytest.mark.parametrize(
    "exception, code", [("KeyboardInterrupt", 2), ("pytest.exit.Exception('stop')", 2)]
)
@pytest.mark.parametrize("slo_met", [True, False])
def test_interrupt_ends_the_session(pytester, exception, code, slo_met):
    # slo_met=True is the control: it passes on the audited commit.
    pytester.makeconftest(CONFTEST.replace("PASSED", str(slo_met)))
    pytester.makepyfile(TESTS.replace("EXCEPTION", exception))
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "--pywrkr-run", "-v", timeout=60
    )
    assert result.ret == code
    assert "test_two PASSED" not in result.stdout.str()
