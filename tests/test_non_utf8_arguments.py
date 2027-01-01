"""A -b value that is not UTF-8 is sent as it is, or refused with exit 64; never a traceback."""

import base64
import http.server
import os
import subprocess
import sys
import threading

import pytest

from pywrkr.config import BenchmarkConfig
from pywrkr.main import main
from pywrkr.request_headers import build_request_headers


@pytest.mark.skipif(sys.platform == "win32", reason="arguments are not bytes on Windows")
@pytest.mark.parametrize("body", [b"caf\xc3\xa9", b"caf\xe9"], ids=["control-utf8", "latin1"])
def test_body_bytes(body):
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        done = subprocess.run(
            [
                os.fsencode(sys.executable),
                b"-m",
                b"pywrkr",
                b"-n",
                b"1",
                b"-c",
                b"1",
                b"-m",
                b"POST",
                b"-b",
                body,
                b"http://127.0.0.1:%d/" % server.server_port,
            ],
            capture_output=True,
            timeout=30,
        )
        server.shutdown()
    assert b"Traceback" not in done.stderr, done.stderr.decode(errors="replace")
    if body == b"caf\xc3\xa9" or done.returncode == 0:
        assert (done.returncode, received) == (0, [body])
    else:
        assert (done.returncode, received) == (64, [])


def test_basic_auth_bytes():
    config = BenchmarkConfig(url="http://h.test/", basic_auth=os.fsdecode(b"u:caf\xe9"))
    value = build_request_headers(config)["Authorization"].removeprefix("Basic ")
    assert base64.b64decode(value) == b"u:caf\xe9"


@pytest.mark.parametrize("option", ["-b", "-A"])
def test_a_character_without_bytes_is_refused(option, capsys, monkeypatch):
    # Half of a surrogate pair, which Windows allows in an argument.
    monkeypatch.setattr(sys, "argv", ["pywrkr", option, "a:\ud800", "http://127.0.0.1:9/"])
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 64
    assert "cannot be sent" in capsys.readouterr().err
