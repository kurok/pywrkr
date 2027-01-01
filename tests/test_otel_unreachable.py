"""An unreachable OpenTelemetry collector does not hold the end of a run (#853)."""

from __future__ import annotations

import http.server
import socket
import threading
import time

import pytest

from pywrkr import reporting
from tests.helpers import closed_port, free_port

RESULTS = {"total_requests": 1, "duration_sec": 1.0}
COLLECTOR = "http://u:PWSECRET@127.0.0.1:{port}?token=SEKRET"


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setattr("urllib.request.getproxies", dict)


@pytest.fixture
def collector():
    """A collector that answers each POST with ``status`` and counts them."""

    class Handler(http.server.BaseHTTPRequestHandler):
        status = 200
        posts = 0

        def do_POST(self):  # noqa: N802
            type(self).posts += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(self.status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Handler.url = f"http://127.0.0.1:{server.server_port}"
    yield Handler
    server.shutdown()
    server.server_close()


@pytest.mark.skipif(not reporting.OTEL_AVAILABLE, reason="needs the otel extra")
class TestExport:
    def test_a_closed_port_fails_soon_with_the_reason(self, caplog):
        errors: list[str] = []
        started = time.monotonic()
        ok = reporting.export_to_otel(RESULTS, COLLECTOR.format(port=closed_port()), {}, errors)
        assert ok is False
        # Before: 20 seconds, for two pushes of 10 seconds each.
        assert time.monotonic() - started < 8
        assert errors == ["cannot connect to the collector: Connection refused"]
        assert "PWSECRET" not in caplog.text and "SEKRET" not in caplog.text

    def test_a_refused_push_is_not_sent_again(self, collector):
        collector.status = 400
        errors: list[str] = []
        assert reporting.export_to_otel(RESULTS, collector.url, {}, errors) is False
        assert collector.posts == 1
        assert len(errors) == 1

    def test_a_working_collector_gets_the_results(self, collector):
        assert reporting.export_to_otel(RESULTS, collector.url, {}) is True
        assert collector.posts >= 1


def test_a_collector_that_is_just_starting_is_found():
    port = free_port()
    servers = []

    def start():
        # Not HTTPServer: it looks up the host name before it listens, which takes
        # longer than the limit on some macOS machines.
        servers.append(socket.create_server(("127.0.0.1", port)))

    timer = threading.Timer(0.6, start)
    timer.start()
    try:
        assert reporting._otel_unreachable(f"http://127.0.0.1:{port}/v1/metrics") is None
    finally:
        timer.join()
        servers[0].close()


def test_a_proxied_collector_is_not_checked(monkeypatch):
    monkeypatch.setattr("urllib.request.getproxies", lambda: {"http": "http://proxy:3128"})
    monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: False)
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: pytest.fail("connected"))
    assert reporting._otel_unreachable("http://collector:4318/v1/metrics") is None


def test_a_url_without_a_host_is_left_to_the_exporter():
    assert reporting._otel_unreachable("http:///v1/metrics") is None


def test_a_closed_port_is_reported_when_the_time_is_over(monkeypatch):
    monkeypatch.setattr(reporting, "_OTEL_CONNECT_SECONDS", 0.5)
    reason = reporting._otel_unreachable(f"http://127.0.0.1:{closed_port()}/v1/metrics")
    assert reason == "cannot connect to the collector: Connection refused"
