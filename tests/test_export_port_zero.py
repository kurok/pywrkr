"""An export endpoint with port 0 is refused before the run (#997)."""

from __future__ import annotations

import http.server
import subprocess
import sys
import threading

import pytest

from pywrkr.config import BenchmarkConfig
from pywrkr.run_checks import check_export_options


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
    ("field", "endpoint"),
    [
        ("otel_endpoint", "http://127.0.0.1:0/v1/metrics"),
        ("prom_remote_write", "http://127.0.0.1:0/api/v1/write"),
    ],
)
def test_check_export_options_rejects_port_zero(monkeypatch, field: str, endpoint: str) -> None:
    monkeypatch.setattr("pywrkr.reporting.OTEL_AVAILABLE", True)
    cfg = BenchmarkConfig(url="http://127.0.0.1:8000/", duration=1.0, **{field: endpoint})
    with pytest.raises(ValueError, match="port"):
        check_export_options(cfg)


@pytest.mark.parametrize(
    ("flag", "endpoint"),
    [
        ("--otel-endpoint", "http://127.0.0.1:0/v1/metrics"),
        ("--prom-remote-write", "http://127.0.0.1:0/api/v1/write"),
    ],
)
def test_cli_export_endpoint_port_zero_exits_64_without_requests(
    counting_server, flag: str, endpoint: str
) -> None:
    server, url = counting_server
    proc = subprocess.run(
        [sys.executable, "-m", "pywrkr", url, "-n", "1", "-c", "1", flag, endpoint],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 64, f"rc={proc.returncode}, hits={server.hits}\nstderr={proc.stderr}"
    assert server.hits == 0


def test_control_target_url_port_zero_exits_64() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "pywrkr", "http://127.0.0.1:0/", "-n", "1", "-c", "1"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 64
