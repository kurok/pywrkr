"""``--pywrkr-run`` under pytest-xdist: one worker runs, several are refused once (#681)."""

from __future__ import annotations

import json

import pytest

from tests.test_pytest_plugin import SERVER_CONFTEST

pytest.importorskip("xdist")
pytest_plugins = ["pytester"]

BENCH = """
import pytest

def test_noop():
    pass

def test_health(base_url, pywrkr_bench):
    assert pywrkr_bench(base_url + "/", connections=2, num_requests=20, duration=None)
"""


def _run(pytester, *args):
    # The timeout ends the restart loop that this file guards against.
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", *args, timeout=60)


@pytest.mark.parametrize(
    "workers",
    [(), ("-n", "0"), ("-n", "1"), ("-n", "3", "--maxprocesses=1"), ("--dist=load", "--tx=popen")],
    ids=" ".join,
)
def test_one_process_runs_the_benchmarks(pytester, workers):
    pytester.makeconftest(SERVER_CONFTEST)
    pytester.makepyfile(BENCH)
    result = _run(pytester, "--pywrkr-run", "--pywrkr-json=out", *workers)
    result.assert_outcomes(passed=2)
    output = result.stdout.str()
    assert "node down" not in output
    # The summary is printed once, although a worker made the measurements.
    result.stdout.fnmatch_lines(
        ["*= pywrkr benchmarks =*", "Test *Requests*", "test_health * 20 *"]
    )
    assert output.count("pywrkr benchmarks") == 1
    (report,) = (pytester.path / "out").iterdir()
    assert json.loads(report.read_text())["total_requests"] == 20


@pytest.mark.parametrize(
    "workers",
    [("-n", "2"), ("--dist=load", "--tx=2*popen"), ("--dist=each", "--tx=popen", "--tx=popen")],
    ids=" ".join,
)
def test_several_workers_are_refused_before_they_start(pytester, workers):
    pytester.makepyfile("def test_noop(): pass")
    result = _run(pytester, "--pywrkr-run", *workers)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert result.stderr.str().count("cannot be combined with pytest-xdist") == 1
    assert "node down" not in result.stdout.str() + result.stderr.str()


def test_several_workers_are_fine_without_benchmarks(pytester):
    pytester.makepyfile("def test_noop(): pass")
    result = _run(pytester, "-n", "2")
    result.assert_outcomes(passed=1)
    assert "pywrkr benchmarks" not in result.stdout.str()
