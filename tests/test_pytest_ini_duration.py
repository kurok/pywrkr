"""``pywrkr_duration`` does not limit a benchmark that counts requests (#994)."""

from __future__ import annotations

import http.server
import threading
import time

import pytest

pytest_plugins = ["pytester"]


class _SlowCountingHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.hits += 1  # type: ignore[attr-defined]
        time.sleep(0.06)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def slow_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowCountingHandler)
    server.hits = 0  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


def test_pytest_ini_duration_does_not_cap_count_only_run(
    pytester: pytest.Pytester, slow_server
) -> None:
    server, url = slow_server
    pytester.makeini("[pytest]\npywrkr_duration = 0.08\n")
    pytester.makepyfile(
        f"""
        def test_count_only(pywrkr_bench):
            res = pywrkr_bench({url!r}, num_requests=5, connections=1)
            assert res.total_requests == 5, f"expected 5 requests, got {{res.total_requests}}"
        """
    )
    outcome = pytester.runpytest("--pywrkr-run", "-q")
    outcome.assert_outcomes(passed=1)
    assert server.hits == 5


def test_control_count_only_without_ini_duration_and_duration_with_ini(
    pytester: pytest.Pytester, slow_server
) -> None:
    server, url = slow_server
    pytester.makepyfile(
        f"""
        def test_count_only(pywrkr_bench):
            res = pywrkr_bench({url!r}, num_requests=4, connections=1)
            assert res.total_requests == 4
        """
    )
    outcome = pytester.runpytest("--pywrkr-run", "-q")
    outcome.assert_outcomes(passed=1)
    assert server.hits == 4


@pytest.mark.parametrize("options", ["num_requests=50, duration=0.15", "num_requests=None", ""])
def test_a_duration_still_limits_the_other_runs(
    pytester: pytest.Pytester, slow_server, options: str
) -> None:
    server, url = slow_server
    pytester.makeini("[pytest]\npywrkr_duration = 0.15\n")
    pytester.makepyfile(
        f"""
        def test_limited(pywrkr_bench):
            res = pywrkr_bench({url!r}, connections=1, {options})
            assert 0 < res.total_requests < 20
        """
    )
    pytester.runpytest("--pywrkr-run", "-q").assert_outcomes(passed=1)
