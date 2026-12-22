"""The OTLP export never follows a collector's redirect, and reports it (#541)."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

pytest.importorskip("opentelemetry.exporter.otlp.proto.http.metric_exporter")

import requests  # noqa: E402 - a dependency of the exporter
from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult  # noqa: E402

from pywrkr import reporting  # noqa: E402

RESULTS = {"total_requests": 5, "requests_per_sec": 1.5}
SECRET = "hunter2"


class _Server:
    """A loopback server that records each request and answers *status*."""

    def __init__(self, status: int, location: str = "") -> None:
        seen: list[tuple[str, str, str | None]] = []
        self.seen = seen

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path, self.headers.get("X-Api-Key")))
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = _answer  # noqa: N815 - http.server API

            def log_message(self, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "_Server":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()


class _SessionExporter(MetricExporter):
    """Sends the way exporter releases up to 1.44 do: a session that follows redirects."""

    def __init__(self, endpoint: str) -> None:
        super().__init__()
        self._endpoint = endpoint
        self._session = requests.Session()
        self._session.headers["X-Api-Key"] = SECRET

    def export(self, metrics_data, timeout_millis=10_000, **kwargs):
        response = self._session.post(url=self._endpoint, data=b"metrics", timeout=5)
        return MetricExportResult.SUCCESS if response.ok else MetricExportResult.FAILURE

    def force_flush(self, timeout_millis=10_000):
        return True

    def shutdown(self, timeout_millis=30_000, **kwargs):
        pass


@pytest.fixture(params=["installed", "session-following-redirects"])
def exporter(request, monkeypatch):
    """The installed exporter, and a stand-in for the releases that follow redirects."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", f"x-api-key={SECRET}")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    if request.param == "installed":
        yield
        return
    with patch.object(reporting, "OTLPMetricExporter", _SessionExporter):
        yield


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_is_not_followed_and_is_a_failed_export(exporter, status):
    errors: list[str] = []
    with _Server(200) as other, _Server(status, f"{other.url}/v1/metrics") as collector:
        ok = reporting.export_to_otel(RESULTS, collector.url, {}, error_sink=errors)

    assert other.seen == []
    assert ok is False
    assert collector.seen and all(
        entry == ("POST", "/v1/metrics", SECRET) for entry in collector.seen
    )
    assert errors == [f"the collector answered HTTP {status}; redirects are not followed"]


def test_accepted_export_still_succeeds(exporter):
    with _Server(200) as collector:
        assert reporting.export_to_otel(RESULTS, collector.url, {}) is True
    assert collector.seen


class _UnguardableExporter(_SessionExporter):
    """A layout the guard does not know: no ``_session`` and no ``_client``."""

    def __init__(self, endpoint: str) -> None:
        super().__init__(endpoint)
        self._renamed = self._session
        del self._session

    def export(self, metrics_data, timeout_millis=10_000, **kwargs):
        self._renamed.post(url=self._endpoint, data=b"metrics", timeout=5)
        return MetricExportResult.SUCCESS


def test_unguardable_exporter_fails_closed_with_a_clear_reason(caplog):
    errors: list[str] = []
    with (
        patch.object(reporting, "OTLPMetricExporter", _UnguardableExporter),
        _Server(200) as collector,
    ):
        ok = reporting.export_to_otel(RESULTS, collector.url, {}, error_sink=errors)

    assert ok is False
    assert collector.seen == []
    assert errors == [
        "this opentelemetry-exporter-otlp-proto-http release cannot be guarded against "
        "redirects; install a supported version (not 1.45.0)"
    ]
    assert not any(record.exc_info for record in caplog.records)
