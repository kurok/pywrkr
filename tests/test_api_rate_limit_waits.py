"""The result of a run with a rate holds ``rate_limit_waits`` in every form (#992)."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading

import pytest

import pywrkr


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def ok_url():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


def test_api_run_rate_limited_includes_rate_limit_waits_matching_cli(ok_url: str, tmp_path) -> None:
    json_path = tmp_path / "cli.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pywrkr",
            ok_url,
            "-n",
            "5",
            "-c",
            "1",
            "--rate",
            "20",
            "--json",
            str(json_path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    cli_data = json.loads(json_path.read_text())
    api_data = pywrkr.run(ok_url, num_requests=5, connections=1, rate=20).to_dict()
    assert "rate_limit_waits" in cli_data
    assert "rate_limit_waits" in api_data, (
        f"missing rate_limit_waits in Result.to_dict(); CLI has {cli_data['rate_limit_waits']!r}"
    )


def test_control_non_rate_limited_omits_rate_limit_waits(ok_url: str, tmp_path) -> None:
    json_path = tmp_path / "cli.json"
    proc = subprocess.run(
        [sys.executable, "-m", "pywrkr", ok_url, "-n", "3", "-c", "1", "--json", str(json_path)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    cli_data = json.loads(json_path.read_text())
    api_data = pywrkr.run(ok_url, num_requests=3, connections=1).to_dict()
    assert "rate_limit_waits" not in cli_data
    assert "rate_limit_waits" not in api_data


def test_every_endpoint_of_a_url_file_has_it(ok_url: str, tmp_path) -> None:
    url_file, out = tmp_path / "urls.txt", tmp_path / "out.json"
    url_file.write_text(f"{ok_url}a\n{ok_url}b\n")
    args = ["--url-file", str(url_file), "-n", "4", "-c", "1", "--rate", "20", "--json", str(out)]
    proc = subprocess.run(
        [sys.executable, "-m", "pywrkr", *args], capture_output=True, text=True, timeout=15
    )
    assert proc.returncode == 0, proc.stderr
    waits = [e["rate_limit_waits"] for e in json.loads(out.read_text())["endpoints"]]
    assert len(waits) == 2 and all(isinstance(n, int) and n > 0 for n in waits)


def test_virtual_users_have_it(ok_url: str) -> None:
    data = pywrkr.run(ok_url, users=5, duration=0.5, rate=10, think_time=0).to_dict()
    assert data["rate_limit_waits"] > 0
