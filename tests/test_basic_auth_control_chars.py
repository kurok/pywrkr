"""Basic auth credentials may not hold CR, LF or NUL (#999)."""

from __future__ import annotations

import http.server
import os
import subprocess
import sys
import threading

import pytest

from pywrkr.config import BenchmarkConfig, check_basic_auth
from pywrkr.run_lifecycle import log_run_settings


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


def test_check_basic_auth_rejects_control_characters() -> None:
    for bad in ("user\r\n:pass", "user\n:pass", "user\x00:pass", "user:pass\r\n"):
        with pytest.raises(ValueError):
            check_basic_auth(bad)


def test_cli_literal_basic_auth_with_crlf_exits_64_without_requests(counting_server) -> None:
    server, url = counting_server
    proc = subprocess.run(
        [sys.executable, "-m", "pywrkr", url, "-n", "1", "-c", "1", "-A", "alice\r\ninjected:pass"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 64, (
        f"rc={proc.returncode}, hits={server.hits}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert server.hits == 0
    assert "\r" not in proc.stderr and "injected\n" not in proc.stderr


def test_control_header_and_basic_auth_file_reject_control_characters(
    counting_server, tmp_path
) -> None:
    server, url = counting_server
    proc_h = subprocess.run(
        [sys.executable, "-m", "pywrkr", url, "-n", "1", "-c", "1", "-H", "X-Test: a\r\nb"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_h.returncode == 64
    auth_file = tmp_path / "auth.txt"
    auth_file.write_bytes(b"alice:pass\nextra:line\n")
    auth_file.chmod(0o600)
    proc_a = subprocess.run(
        [sys.executable, "-m", "pywrkr", url, "-n", "1", "-c", "1", "-A", f"@{auth_file}"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_a.returncode == 64
    assert server.hits == 0


def test_the_message_does_not_quote_the_credentials() -> None:
    with pytest.raises(ValueError) as error:
        check_basic_auth("alice:s3cret\n")
    assert "alice" not in str(error.value) and "s3cret" not in str(error.value)


@pytest.mark.parametrize("value", ["alice:pa\nss", "alice\n"])
def test_the_variable_is_named_in_its_own_error(counting_server, value: str) -> None:
    server, url = counting_server
    proc = subprocess.run(
        [sys.executable, "-m", "pywrkr", url, "-n", "1", "-c", "1"],
        capture_output=True,
        text=True,
        timeout=15,
        env={**os.environ, "PYWRKR_BASIC_AUTH": value},
    )
    assert proc.returncode == 64
    assert "PYWRKR_BASIC_AUTH: a value may not contain CR, LF or NUL" in proc.stderr
    assert server.hits == 0


def test_the_log_escapes_the_user_name(caplog) -> None:
    config = BenchmarkConfig(url="http://127.0.0.1/", num_requests=1, basic_auth="al\x1b[2Jice:pw")
    with caplog.at_level("INFO", logger="pywrkr"):
        log_run_settings(config, "Run", [])
    assert "Auth: Basic (user=al\\x1b[2Jice)" in caplog.text
    assert "\x1b" not in caplog.text
