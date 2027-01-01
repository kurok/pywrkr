"""A test marked with an SLO must not pass without the benchmark having run."""

import pytest

pytest_plugins = ["pytester"]

TESTS = """
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

hits = []

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        hits.append(self.path)
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass

server = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()

@pytest.mark.pywrkr(url=f"http://127.0.0.1:{server.server_port}/", connections=1, num_requests=3,
                    thresholds=["error_rate < 1%"])
def test_slo(FIXTURE):
    print("HITS", len(hits))
"""


@pytest.mark.parametrize("fixture", ["pywrkr_result", ""])
def test_marked_test_against_a_failing_target_is_not_green(pytester, fixture):
    # fixture="pywrkr_result" is the control: it passes on the audited commit.
    pytester.makepyfile(TESTS.replace("FIXTURE", fixture))
    result = pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "--pywrkr-run", "-s", timeout=60
    )
    assert result.ret != 0, "a marked test passed although no benchmark ran"


BASE = TESTS.split("@pytest.mark.pywrkr")[0].replace("send_response(500)", "send_response(200)")


def _run(pytester, code):
    pytester.makepyfile(BASE + code + "\n\ndef test_zz_hits():\n    print('TOTAL', len(hits))\n")
    return pytester.runpytest_subprocess(
        "-p", "no:cacheprovider", "-p", "no:xdist", "--pywrkr-run", "-s", timeout=60
    )


def test_the_benchmark_of_the_marker_runs_once(pytester):
    result = _run(
        pytester,
        """
import unittest

URL = f"http://127.0.0.1:{server.server_port}/"
MARK = pytest.mark.pywrkr(url=URL, connections=1, num_requests=3)

@pytest.mark.parametrize("marked", [pytest.param(1, marks=MARK), 0])
def test_only_the_marked_variant_runs_it(marked):
    assert len(hits) == (0 if marked else 3)

class TestInAClass:
    @MARK
    def test_method(self):
        assert len(hits) == 3

class TestUnittest(unittest.TestCase):
    @MARK
    def test_method(self):
        assert len(hits) == 6

    @MARK
    def test_skipped(self):
        self.skipTest("no load")

@MARK
def test_with_the_result(pywrkr_result):
    assert len(hits) == 12

@MARK
def test_dynamic_result(request):
    assert request.getfixturevalue("pywrkr_result").total_requests == 3

@MARK
def test_skipped():
    pytest.skip("no load")

@MARK
@pytest.mark.xfail(strict=True)
def test_failed():
    assert False, "no load"

@MARK
def test_requested_but_not_called(pywrkr_bench):
    pass
""",
    )
    result.assert_outcomes(passed=8, skipped=2, xfailed=1)
    result.stdout.fnmatch_lines(["*TOTAL 18*"])


def test_a_test_that_starts_its_own_benchmark_runs_no_other(pytester):
    result = _run(
        pytester,
        """
URL = f"http://127.0.0.1:{server.server_port}/"
MARK = pytest.mark.pywrkr(url=URL, connections=1, num_requests=3)

@MARK
def test_bench(pywrkr_bench):
    pywrkr_bench(URL, connections=1, num_requests=2)

@MARK
def test_dynamic_bench(request):
    request.getfixturevalue("pywrkr_bench")(URL, connections=1, num_requests=2)

@pytest.mark.pywrkr
def test_only_a_label():
    pass
""",
    )
    result.assert_outcomes(passed=4)
    result.stdout.fnmatch_lines(["*TOTAL 4*"])


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        ("ValueError('boom')", {"failed": 1, "passed": 1}),
        ("pytest.fail.Exception('boom')", {"failed": 1, "passed": 1}),
        ("pytest.skip.Exception('boom')", {"skipped": 1, "passed": 1}),
        ("KeyboardInterrupt()", {}),
    ],
)
def test_what_ends_the_benchmark_after_the_body_is_reported(pytester, error, outcome):
    result = _run(
        pytester,
        f"""
@pytest.fixture(autouse=True)
def broken(monkeypatch):
    def run(url, **options):
        raise {error}
    import pywrkr.api
    monkeypatch.setattr(pywrkr.api, "run", run)

@pytest.mark.pywrkr(url="http://127.0.0.1:9/")
def test_marked():
    pass
""",
    )
    if outcome:
        result.assert_outcomes(**outcome)
    else:
        assert result.ret == pytest.ExitCode.INTERRUPTED
        result.stdout.no_fnmatch_line("*TOTAL*")
