"""Metrics endpoint credentials stay out of errors and reports (#496)."""

from __future__ import annotations

import base64
import http.client
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from unittest.mock import patch

import pytest

from pywrkr import reporting
from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.main import _build_parser, _parse_and_validate_args, main
from pywrkr.reporting import (
    _redact_error,
    export_to_prometheus,
    otel_metrics_endpoint,
    run_observability_exports,
)
from pywrkr.streaming import PushFailureLog

PASSWORD_ERROR = http.client.InvalidURL("nonnumeric port: 'PASSW0RD@127.0.0.1'")


class _Recorder(BaseHTTPRequestHandler):
    seen: list[dict[str, str]]

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).seen.append({k.lower(): v for k, v in self.headers.items()})
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def recorder():
    handler = type("H", (_Recorder,), {"seen": []})
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], handler.seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_prometheus_error_does_not_leak_the_password(caplog):
    sink: list[str] = []
    with (
        patch("pywrkr.reporting._open_push_request", side_effect=PASSWORD_ERROR),
        caplog.at_level(logging.ERROR),
    ):
        ok = export_to_prometheus({}, "http://ci:PASSW0RD@127.0.0.1", {}, sink)
    assert ok is False
    assert sink
    assert "PASSW0RD" not in caplog.text
    assert "PASSW0RD" not in " ".join(sink)


def test_prometheus_sends_userinfo_as_basic_auth(recorder):
    port, seen = recorder
    assert export_to_prometheus({}, f"http://ci:p%40ss@127.0.0.1:{port}", {}) is True
    assert len(seen) == 1
    header = seen[0]["authorization"]
    assert header.startswith("Basic ")
    assert base64.b64decode(header[6:]).decode() == "ci:p@ss"


def test_prometheus_without_userinfo_sends_no_authorization(recorder):
    port, seen = recorder
    assert export_to_prometheus({}, f"http://127.0.0.1:{port}", {}) is True
    assert len(seen) == 1
    assert "authorization" not in seen[0]


@pytest.mark.parametrize(
    ("endpoint", "message", "secret"),
    [
        (
            "http://ci:PASSW0RD@127.0.0.1",
            "nonnumeric port: 'PASSW0RD@127.0.0.1'",
            "PASSW0RD",
        ),
        ("http://ci:PASSW0RD@h:9091", "login failed for PASSW0RD", "PASSW0RD"),
        ("http://ci:p%40ssw0rd@h:9091", "bad credential p@ssw0rd here", "p@ssw0rd"),
        ("http://ci:PASSW0RD@h:9091", "no route to PASSW0RD@h", "PASSW0RD"),
        ("http://ci:PASSW0RD@h:9091", "rejected user ci:PASSW0RD", "PASSW0RD"),
        ("http://SEKRETTOKEN@h:9091", "rejected SEKRETTOKEN@h", "SEKRETTOKEN"),
        ("http://h:9091/p?api_key=QUERYSEKRET", "bad api_key QUERYSEKRET", "QUERYSEKRET"),
        ("http://h:9091/p?k=a%20secret%21", "got 'a secret!' from it", "a secret!"),
        ("user:SEKRET@collector:4318", "cannot parse SEKRET@collector", "SEKRET"),
        ("collector:4318/v1/metrics?api_key=SEKRET", "bad value SEKRET", "SEKRET"),
        ("http://[::1:x/?api_key=SEKRET", "bad value SEKRET", "SEKRET"),
    ],
)
def test_redact_error_replaces_credentials_by_value(endpoint, message, secret):
    assert secret not in _redact_error(message, endpoint)


def test_redact_error_leaves_short_values_alone():
    message = "HTTP Error 401: 1 try"
    assert _redact_error(message, "http://h/?a=1") == message


@pytest.mark.parametrize(
    "endpoint",
    ["collector:4318/v1/metrics?api_key=SEKRET", "user:SEKRET@collector:4318"],
)
def test_otel_endpoint_error_is_redacted(endpoint):
    with pytest.raises(ValueError) as exc:
        otel_metrics_endpoint(endpoint)
    assert "SEKRET" not in str(exc.value)
    assert "--otel-endpoint" in str(exc.value)


def test_streaming_failure_log_is_redacted():
    log = PushFailureLog()
    log.record("prometheus", "https://ci:PASSW0RD@h", False, "nonnumeric port: 'PASSW0RD@h'")
    assert "PASSW0RD" not in json.dumps(log.entries())


def test_failed_export_is_clean_in_json_and_html():
    config = BenchmarkConfig(url="http://x/", prom_remote_write="http://ci:PASSW0RD@127.0.0.1")
    stats = WorkerStats()
    with patch("pywrkr.reporting._open_push_request", side_effect=PASSWORD_ERROR):
        errors = run_observability_exports(stats, 1.0, 1, config)
    assert len(errors) == 1
    results = reporting.build_results_dict(stats, 1.0, 1, config, export_errors=errors)
    html = reporting.generate_gatling_html_report(stats, 1.0, 1, config, export_errors=errors)
    assert "PASSW0RD" not in json.dumps(results)
    assert "PASSW0RD" not in html
    assert results["export_errors"]


def _run_cli(*argv: str) -> tuple[int, str]:
    with (
        patch("sys.argv", ["pywrkr", *argv, "-n", "1", "http://example.com"]),
        patch("pywrkr.main._determine_and_run_mode"),
        patch("pywrkr.reporting.OTEL_AVAILABLE", True),
        patch("sys.stderr", new_callable=StringIO) as err,
        pytest.raises(SystemExit) as exc,
    ):
        main()
    return exc.value.code, err.getvalue()


@pytest.mark.parametrize("option", ["--otel-endpoint", "--prom-remote-write"])
def test_cli_rejects_a_bad_export_endpoint(option):
    code, message = _run_cli(option, "collector:4318/x?api_key=SEKRET")
    assert code == 64
    assert option in message
    assert "SEKRET" not in message


@pytest.mark.parametrize("option", ["--otel-endpoint", "--prom-remote-write"])
@pytest.mark.parametrize("value", ["http://", "http://:4318/x", "ftp://h/x", "http://h/a b"])
def test_cli_rejects_a_hostless_or_odd_endpoint(option, value):
    code, message = _run_cli(option, value)
    assert code == 64
    assert option in message


def test_cli_accepts_valid_endpoints():
    parser = _build_parser()
    args = parser.parse_args(
        ["--prom-remote-write", "http://pushgateway:9091", "-n", "1", "http://example.com"]
    )
    with patch("pywrkr.reporting.OTEL_AVAILABLE", True):
        _parse_and_validate_args(parser, args)
    args = parser.parse_args(
        [
            "--otel-endpoint",
            "http://u:p@[::1]:4318",
            "--prom-remote-write",
            "https://ci:pw@gw:9091",
            "-n",
            "1",
            "http://example.com",
        ]
    )
    with patch("pywrkr.reporting.OTEL_AVAILABLE", True):
        _parse_and_validate_args(parser, args)


def test_prometheus_basic_auth_is_not_replayed_to_a_redirect_target(recorder):
    port, _ = recorder
    other = type("O", (_Recorder,), {"seen": []})
    target = HTTPServer(("127.0.0.1", 0), other)
    thread = threading.Thread(target=target.serve_forever, daemon=True)
    thread.start()

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server API
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/x")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    redirector = HTTPServer(("127.0.0.1", 0), Redirect)
    rthread = threading.Thread(target=redirector.serve_forever, daemon=True)
    rthread.start()
    try:
        endpoint = f"http://ci:SEKRET@127.0.0.1:{redirector.server_address[1]}"
        export_to_prometheus({}, endpoint, {})
    finally:
        for srv, th in ((redirector, rthread), (target, thread)):
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)
    assert all("authorization" not in h for h in other.seen)


def test_redact_error_short_password_only_goes_with_its_userinfo():
    message = "mail max@example.com; sent ci:x@h"
    out = _redact_error(message, "http://ci:x@h")
    assert "max@example.com" in out
    assert "ci:x" not in out


@pytest.mark.parametrize(
    ("endpoint", "message", "secret"),
    [
        ("http://h/?token=abc%0Adef", "bad 'abc\\ndef' value", "abc\\ndef"),
        ("http://ci:p%C3%A9ssw@h:9", "bad 'p\\xe9ssw' credential", "p\\xe9ssw"),
    ],
)
def test_redact_error_scrubs_repr_escaped_values(endpoint, message, secret):
    assert secret not in _redact_error(message, endpoint)


def test_prometheus_bad_percent_escape_fails_without_the_value(caplog):
    sink: list[str] = []
    with patch("pywrkr.reporting._open_push_request") as opened:
        assert export_to_prometheus({}, "http://ci:pw%FFx@h:9", {}, sink) is False
    opened.assert_not_called()
    assert sink and "pw" not in " ".join(sink)


@pytest.mark.parametrize("option", ["--otel-endpoint", "--prom-remote-write"])
@pytest.mark.parametrize("value", ["http://h:abc", "http://h:99999", "http://u:SEKRET@h:70000"])
def test_cli_rejects_a_bad_port(option, value):
    code, message = _run_cli(option, value)
    assert code == 64
    assert option in message
    assert "SEKRET" not in message
