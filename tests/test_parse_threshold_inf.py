"""A threshold too large for a float is refused before the run (#991)."""

from __future__ import annotations

import http.server
import subprocess
import sys
import threading

import pytest

from pywrkr.compare import parse_fail_on
from pywrkr.reporting import parse_threshold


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


def test_parse_threshold_rejects_huge_literal_overflowing_to_inf() -> None:
    expr = f"p95 < {'9' * 400}ms"
    with pytest.raises(ValueError):
        parse_threshold(expr)


def test_cli_huge_threshold_exits_64_without_sending_requests(counting_server, tmp_path) -> None:
    server, url = counting_server
    out = tmp_path / "results.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pywrkr",
            url,
            "-n",
            "2",
            "-c",
            "1",
            "--threshold",
            f"p95 < {'9' * 400}ms",
            "--json",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert server.hits == 0, f"expected 0 requests sent, got {server.hits}"


def test_control_parse_fail_on_and_inf_literal_rejected(counting_server, tmp_path) -> None:
    server, url = counting_server
    with pytest.raises(ValueError):
        parse_fail_on(f"p95 > {'9' * 400}ms")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pywrkr",
            url,
            "-n",
            "2",
            "-c",
            "1",
            "--threshold",
            "p95 < infms",
            "--json",
            str(tmp_path / "ctrl.json"),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 64
    assert server.hits == 0


@pytest.mark.parametrize("prefix", ["rps > ", "step:login p95 < "])
def test_every_form_refuses_a_value_that_is_too_large(prefix: str) -> None:
    with pytest.raises(ValueError, match="finite value"):
        parse_threshold(prefix + "9" * 400)


def test_a_literal_that_is_finite_in_seconds_is_kept() -> None:
    assert parse_threshold(f"p95 < 1{'0' * 310}ms").value == 1e307
