"""A benchmark with a crashed worker or a missed rate floor fails its test (#989)."""

from __future__ import annotations

import http.server
import threading
import time

import pytest

from pytest_pywrkr import BenchRecord, format_summary
from pywrkr.api import Result, build_result
from pywrkr.config import BenchmarkConfig, WorkerStats

pytest_plugins = ["pytester"]


class _SlowHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        time.sleep(0.05)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def slow_url():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


def test_bench_record_verdict_fails_on_crashed_worker() -> None:
    cfg = BenchmarkConfig(url="http://127.0.0.1/", num_requests=10, connections=1)
    stats = WorkerStats(total_requests=10, errors=0, crashed_workers=1)
    result = build_result(stats, cfg, 1.0)
    assert result.crashed_workers == 1
    assert result.exit_code == 1
    record = BenchRecord(nodeid="test_mod.py::test_crash", url="http://127.0.0.1/", result=result)
    assert record.verdict == "FAIL"
    summary = "\n".join(format_summary([record]))
    assert "FAIL" in summary


def test_bench_record_verdict_fails_on_rate_floor_failure() -> None:
    stats = WorkerStats(total_requests=10, errors=0)
    result = Result(
        _data={
            "total_requests": 10,
            "total_errors": 0,
            "rate_verdict": {"floor_failed": True, "floor_pct": 90.0},
        },
        stats=stats,
        thresholds=(),
    )
    assert result.exit_code == 1
    record = BenchRecord(nodeid="test_mod.py::test_rate", url="http://127.0.0.1/", result=result)
    assert record.verdict == "FAIL"


def test_pywrkr_result_fails_when_fail_on_rate_misses_floor(
    pytester: pytest.Pytester, slow_url: str
) -> None:
    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.pywrkr(
            url={slow_url!r},
            duration=0.4,
            connections=1,
            rate=200,
            fail_on_rate=90,
        )
        def test_missed_rate_floor(pywrkr_result):
            assert pywrkr_result.to_dict()["rate_verdict"]["floor_failed"] is True
            assert pywrkr_result.exit_code == 1
        """
    )
    outcome = pytester.runpytest("--pywrkr-run", "-q")
    outcome.assert_outcomes(failed=1)


def test_control_pywrkr_result_passes_when_rate_floor_met(
    pytester: pytest.Pytester, slow_url: str
) -> None:
    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.pywrkr(
            url={slow_url!r},
            duration=0.4,
            connections=1,
            rate=5,
            fail_on_rate=50,
        )
        def test_met_rate_floor(pywrkr_result):
            assert pywrkr_result.exit_code == 0
        """
    )
    outcome = pytester.runpytest("--pywrkr-run", "-q")
    outcome.assert_outcomes(passed=1)


def _record(**data) -> BenchRecord:
    values = {"total_requests": 10, "total_errors": 0, **data}
    result = Result(_data=values, stats=WorkerStats(total_requests=10), thresholds=())
    return BenchRecord(nodeid="test_mod.py::test_x", url="http://127.0.0.1/", result=result)


def test_a_failed_export_alone_does_not_fail_the_benchmark() -> None:
    record = _record(export_errors=[{"exporter": "otel", "endpoint": "x", "error": "y"}])
    assert record.result.exit_code == 4
    assert record.verdict == "PASS"


def test_the_summary_says_why_the_run_failed() -> None:
    rate = {"floor_failed": True, "achieved_rps": 20.0, "target_rps": 200.0, "fail_on_rate": 90}
    summary = "\n".join(format_summary([_record(crashed_workers=2, rate_verdict=rate)]))
    assert "2 connection(s) or virtual user(s) crashed" in summary
    assert "below the fail_on_rate floor (20 of 200 req/s, floor 90%)" in summary


@pytest.mark.parametrize(
    "threshold, expected",
    [("", "below the fail_on_rate floor"), ("'p95 < 1us'", "threshold(s) breached")],
)
def test_the_failure_says_what_was_missed(
    pytester: pytest.Pytester, slow_url: str, threshold: str, expected: str
) -> None:
    pytester.makepyfile(
        f"""
        import pytest

        @pytest.mark.pywrkr({slow_url!r}, duration=0.4, connections=1, rate=200,
                            fail_on_rate=90, thresholds=[{threshold}])
        def test_rate(pywrkr_result):
            pass
        """
    )
    outcome = pytester.runpytest("--pywrkr-run", "-q")
    outcome.assert_outcomes(failed=1)
    outcome.stdout.fnmatch_lines([f"E*Failed: pywrkr*{expected.replace('(s)', '*')}*"])
