"""A number of the wrong type is refused before the run (#998)."""

from __future__ import annotations

import http.server
import threading

import pytest

import pywrkr
from pywrkr.config import BenchmarkConfig
from pywrkr.run_checks import check_export_options, check_load_options, check_rate_options


class _CountingHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.hits += 1  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def counting_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CountingHandler)
    server.hits = 0  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"connections": 1.5, "num_requests": 1},
        {"users": 1.5, "duration": 0.1},
        {"num_requests": 1.5, "connections": 1},
        {"connections": True, "num_requests": 1},
        {"connections": 1, "duration": "10"},
        {"connections": 1, "duration": True},
        {"connections": 1, "duration": 1.0, "rate": True},
    ],
)
def test_check_load_and_rate_options_reject_wrong_numeric_types(kwargs: dict) -> None:
    cfg = BenchmarkConfig(url="http://127.0.0.1:8000/", **kwargs)
    with pytest.raises(ValueError):
        check_load_options(cfg)
        check_rate_options(cfg)


def test_api_run_float_connections_and_num_requests_raise_value_error(counting_server) -> None:
    server, url = counting_server
    with pytest.raises(ValueError):
        pywrkr.run(url, connections=1.5, num_requests=1)
    with pytest.raises(ValueError):
        pywrkr.run(url, num_requests=1.5, connections=1)
    assert server.hits == 0


def test_control_invalid_numeric_ranges_raise_value_error() -> None:
    for kwargs in (
        {"connections": 0, "num_requests": 1},
        {"connections": 1, "duration": -1.0},
        {"connections": 1, "num_requests": 0},
        {"connections": 1, "duration": float("nan")},
    ):
        cfg = BenchmarkConfig(url="http://127.0.0.1:8000/", **kwargs)
        with pytest.raises(ValueError):
            check_load_options(cfg)


_NUMBERS = {
    "connections": {},
    "threads": {},
    "users": {"duration": 1},
    "num_requests": {"duration": None},
    "duration": {},
    "timeout_sec": {},
    "ramp_up": {},
    "think_time": {},
    "think_time_jitter": {},
    "rate": {},
    "rate_ramp": {"rate": 1},
    "fail_on_rate": {"rate": 1},
}


@pytest.mark.parametrize("value", ["1", True, [1]], ids=repr)
@pytest.mark.parametrize("field", _NUMBERS)
def test_the_message_names_the_option_and_the_value(field: str, value: object) -> None:
    cfg = BenchmarkConfig(
        url="http://127.0.0.1:8000/", **{"duration": 1, **_NUMBERS[field], field: value}
    )
    with pytest.raises(ValueError, match=rf"^{field} must be a (whole )?number, got "):
        check_load_options(cfg)


def test_export_interval_is_checked_too() -> None:
    cfg = BenchmarkConfig(
        url="http://127.0.0.1/", prom_remote_write="http://127.0.0.1:9/w", export_interval="5"
    )
    with pytest.raises(ValueError, match="export_interval must be a number"):
        check_export_options(cfg)


def test_whole_numbers_are_fine_where_a_fraction_is_allowed() -> None:
    check_load_options(
        BenchmarkConfig(
            url="http://127.0.0.1/", connections=2, duration=3, rate=5, think_time=0, ramp_up=1
        )
    )
