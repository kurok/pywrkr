"""An empty file or endpoint option is a usage error (#996)."""

from __future__ import annotations

import http.server
import subprocess
import sys
import threading

import pytest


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
    "flag",
    [
        "--scenario",
        "--post-file",
        "--json",
        "--csv",
        "--html-report",
        "--baseline",
        "--save-baseline",
        "--otel-endpoint",
        "--prom-remote-write",
    ],
)
def test_empty_cli_path_or_endpoint_flag_exits_64_with_zero_requests(
    counting_server, flag: str
) -> None:
    server, url = counting_server
    proc = subprocess.run(
        [sys.executable, "-m", "pywrkr", url, "-n", "1", "-c", "1", flag, ""],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 64, (
        f"flag {flag} '' returned rc={proc.returncode}, hits={server.hits}\nstderr={proc.stderr}"
    )
    assert server.hits == 0, f"flag {flag} '' sent {server.hits} request(s)"


@pytest.mark.parametrize("flag", ["--ca-bundle", "--traffic-profile", "--url-file"])
def test_control_empty_rejected_flags_exit_64_with_zero_requests(
    counting_server, flag: str
) -> None:
    server, url = counting_server
    args = [sys.executable, "-m", "pywrkr"]
    if flag != "--url-file":
        args.append(url)
    args.extend(["-n", "1", "-c", "1", flag, ""])
    proc = subprocess.run(args, capture_output=True, text=True, timeout=15)
    assert proc.returncode == 64, proc.stderr
    assert server.hits == 0


@pytest.mark.parametrize("flag", ["--baseline", "--output", "--github-output"])
def test_summary_refuses_an_empty_file_too(tmp_path, flag: str) -> None:
    results = tmp_path / "r.json"
    results.write_text('{"total_requests": 1, "total_errors": 0}')
    proc = subprocess.run(
        [sys.executable, "-m", "pywrkr", "summary", str(results), flag, ""],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 64, proc.stderr
    assert f"{flag}: must not be empty" in proc.stderr


@pytest.mark.parametrize("command", ["har-import", "openapi-import"])
def test_an_import_refuses_an_empty_output(tmp_path, command: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "pywrkr", command, str(tmp_path / "in.json"), "-o", ""],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 64, proc.stderr
    assert "--output: must not be empty" in proc.stderr
