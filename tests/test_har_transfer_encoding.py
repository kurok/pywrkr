"""A recorded chunked `Transfer-Encoding` must not end up on an unchunked replay."""

import json
import os
import socket
import subprocess
import sys
import threading

import pytest

from pywrkr.har_import import HarImportConfig, convert_har


def _replay(tmp_path, headers):
    """Import a one-POST recording with --preserve-headers, run it once, return the raw request."""
    raw = []
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(20)

        def serve():
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(1)
                data = b""
                try:
                    while b"hello" not in data:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    data += conn.recv(65536)  # the last chunk, if there is one
                except TimeoutError:
                    pass  # nothing more is coming, so the request is complete
                raw.append(data)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        host = f"127.0.0.1:{listener.getsockname()[1]}"
        har = tmp_path / "r.har"
        har.write_text(
            json.dumps(
                {
                    "log": {
                        "entries": [
                            {
                                "startedDateTime": "2026-01-01T00:00:00Z",
                                "time": 1,
                                "request": {
                                    "method": "POST",
                                    "url": f"http://{host}/upload",
                                    "headers": [
                                        {"name": n, "value": v} for n, v in headers.items()
                                    ],
                                    "postData": {"mimeType": "text/plain", "text": "hello"},
                                },
                                "response": {"status": 200},
                            }
                        ]
                    }
                }
            )
        )
        out = tmp_path / "s.json"
        convert_har(str(har), str(out), config=HarImportConfig(preserve_headers=True))
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYWRKR_")}
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pywrkr",
                "--scenario",
                str(out),
                "-n",
                "1",
                "-c",
                "1",
                "--timeout",
                "5",
            ],
            timeout=30,
            capture_output=True,
            check=False,
            env=env,
        )
        thread.join(20)
    head, _, body = raw[0].partition(b"\r\n\r\n")
    names = [line.partition(b":")[0].strip().lower() for line in head.split(b"\r\n")[1:]]
    return names, body


@pytest.mark.parametrize("name", ["Transfer-Encoding", "transfer-encoding"])
def test_replayed_body_has_valid_framing(tmp_path, name):
    names, body = _replay(tmp_path, {"Content-Type": "text/plain", name: "chunked"})
    # RFC 9112 6.2: no Content-Length in a message with Transfer-Encoding.
    assert not (b"transfer-encoding" in names and b"content-length" in names)
    assert body == (b"5\r\nhello\r\n0\r\n\r\n" if b"transfer-encoding" in names else b"hello")


def test_control_recorded_content_length(tmp_path):
    names, body = _replay(tmp_path, {"Content-Type": "text/plain", "Content-Length": "5"})
    assert names.count(b"content-length") == 1 and b"transfer-encoding" not in names
    assert body == b"hello"
