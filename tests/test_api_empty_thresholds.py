"""An explicit empty thresholds list clears the thresholds of a Config (#993)."""

from __future__ import annotations

import http.server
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


def _config(url):
    return pywrkr.Config(
        url=url,
        num_requests=2,
        connections=1,
        thresholds=["p95 < 0.000001ms"],
    )


def test_run_config_with_empty_thresholds_clears_config_thresholds(ok_url: str) -> None:
    cfg = _config(ok_url)
    res = pywrkr.run(cfg, thresholds=[])
    assert res.thresholds == ()
    assert res.passed is True
    assert res.exit_code == 0
    # The caller's config keeps its own thresholds.
    assert len(cfg.thresholds) == 1


def test_control_run_config_none_keeps_and_nonempty_replaces(ok_url: str) -> None:
    cfg = _config(ok_url)
    kept = pywrkr.run(cfg)
    assert len(kept.thresholds) == 1
    assert kept.passed is False
    assert kept.exit_code == 2

    replaced = pywrkr.run(cfg, thresholds=["p95 < 60s"])
    assert len(replaced.thresholds) == 1
    assert replaced.passed is True
    assert replaced.exit_code == 0

    explicit_none = pywrkr.run(cfg, thresholds=None)
    assert len(explicit_none.thresholds) == 1
    assert explicit_none.passed is False
