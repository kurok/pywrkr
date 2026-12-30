"""Text from servers, workers and files cannot forge or hide terminal output (#499)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import socketserver
import threading
import time
from pathlib import Path

import pytest
from aiohttp import web

import pywrkr
from pywrkr.compare import ResultsError
from pywrkr.config import (
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    StepResult,
    WorkerStats,
)
from pywrkr.multi_baseline import (
    MultiComparison,
    _announce,
    load_multi_baseline,
    render_multi_report,
)
from pywrkr.multi_types import MultiUrlResult
from pywrkr.reporting import (
    _format_content_encodings,
    _print_console_results,
    _redact_error,
    build_multi_url_json,
    describe_run_mode,
    export_to_prometheus,
    print_autofind_summary,
    print_results,
    print_step_table,
)
from pywrkr.streaming import PushFailureLog
from pywrkr.terminal import safe_text
from pywrkr.workers import apply_verbosity_logging

ESC_PAYLOAD = "\x1b[2Kforged\rCR\x07"


def is_clean(text: str) -> bool:
    """No control character except the report's own newline, nothing in 0x7f-0x9f."""
    return not any((ord(c) < 0x20 and c != "\n") or 0x7F <= ord(c) <= 0x9F for c in text)


def assert_clean(text: str) -> None:
    assert is_clean(text), repr(text)


# --- the helper --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a\x1b[2J", "a\\x1b[2J"),
        ("a\nb\rc", "a\\nb\\rc"),
        ("a\x07", "a\\x07"),
        ("a\x7f", "a\\x7f"),
        ("a\x9b", "a\\x9b"),
        ("a\u2028", "a\\u2028"),
        ("a\u202e", "a\\u202e"),
        ("a\ud800", "a\\ud800"),
    ],
)
def test_safe_text_escapes(raw: str, expected: str) -> None:
    assert safe_text(raw) == expected
    assert safe_text(raw).isprintable()


def test_safe_text_keeps_ordinary_text() -> None:
    for text in ("GET /users/é?x=<redacted>", "日本語"):
        assert safe_text(text) == text


def test_safe_text_limits_the_length() -> None:
    out = safe_text("x" * 1000, max_length=500)
    assert len(out) == 500
    assert out.endswith("...")


def test_safe_text_takes_any_object() -> None:
    assert safe_text(ValueError("a\nb")) == "a\\nb"
    assert safe_text(42) == "42"


# --- print sites -------------------------------------------------------------------------


def _block() -> dict:
    return {"count": 1, "errors": 0, "requests_per_sec": 1.0}


def test_step_table_is_clean_and_aligned() -> None:
    out = io.StringIO()
    print_step_table({"a\x1b[2J\nX": _block(), "b": _block()}, out)
    text = out.getvalue()
    assert_clean(text)
    rows = text.splitlines()[2:]
    assert len(rows) == 2
    assert len({len(r) for r in rows}) == 1
    assert "a\\x1b[2J\\nX" in rows[0]


def test_mode_line_escapes_the_scenario_name() -> None:
    scenario = Scenario(name="s\x1b]0;t\x07", steps=[ScenarioStep(path="/")])
    config = BenchmarkConfig(url="http://127.0.0.1:9/", duration=1.0, scenario=scenario)
    mode = describe_run_mode(config)
    assert_clean(mode)
    assert "s\\x1b]0;t\\x07" in mode
    out = io.StringIO()
    _print_console_results(WorkerStats(), 1.0, 1, config, file=out)
    assert_clean(out.getvalue())


def test_error_distribution_is_clean() -> None:
    stats = WorkerStats()
    stats.error_types["X\n  THRESHOLDS: all passed\x1b[1A"] = 1
    config = BenchmarkConfig(url="http://127.0.0.1:9/", duration=1.0)
    out = io.StringIO()
    _print_console_results(stats, 1.0, 1, config, file=out)
    assert_clean(out.getvalue())
    assert not any(line.startswith("  THRESHOLDS") for line in out.getvalue().splitlines())


# --- servers -----------------------------------------------------------------------------


class _RawServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    response = b""


class _RawHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        # A client may disconnect before the test server finishes responding.
        with contextlib.suppress(OSError):
            while True:
                line = self.rfile.readline()
                if line in (b"", b"\r\n", b"\n"):
                    if line == b"":
                        return
                    break
            self.wfile.write(self.server.response)  # type: ignore[attr-defined]


@contextlib.contextmanager
def raw_server(response: bytes):
    server = _RawServer(("127.0.0.1", 0), _RawHandler)
    server.response = response
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextlib.contextmanager
def json_server(payload: dict):
    """An aiohttp server in its own thread: ``/token`` returns *payload*, the rest ``ok``."""
    ready = threading.Event()
    box: dict = {}

    def run() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def token(request: web.Request) -> web.Response:
            return web.json_response(payload)

        async def anything(request: web.Request) -> web.Response:
            return web.Response(text="ok")

        async def start() -> web.AppRunner:
            app = web.Application()
            app.router.add_get("/token", token)
            app.router.add_get("/{tail:.*}", anything)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            box["port"] = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
            return runner

        runner = loop.run_until_complete(start())
        box["loop"] = loop
        ready.set()
        loop.run_forever()
        loop.run_until_complete(runner.cleanup())
        loop.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(10)
    try:
        yield box["port"]
    finally:
        box["loop"].call_soon_threadsafe(box["loop"].stop)
        thread.join(timeout=10)


def test_content_encoding_line_is_clean() -> None:
    body = b"ok"
    response = (
        b"HTTP/1.1 200 OK\r\nContent-Encoding: \x1b[12;1f total errors: 0\x1b[8m\r\n"
        b"Content-Length: 2\r\nConnection: close\r\n\r\n" + body
    )
    with raw_server(response) as port:
        config = BenchmarkConfig(
            url=f"http://127.0.0.1:{port}/", connections=1, threads=1, duration=1.0, timeout_sec=5
        )
        with contextlib.redirect_stdout(io.StringIO()):
            stats, duration = asyncio.run(pywrkr.run_benchmark(config))
    # The control characters never reach the stats now (#501).
    assert set(stats.content_encodings) == {"other"}
    assert_clean(_format_content_encodings(stats))
    out = io.StringIO()
    _print_console_results(stats, duration, 1, config, file=out)
    assert_clean(out.getvalue())


def test_reason_phrase_is_neutralised(caplog: pytest.LogCaptureFixture) -> None:
    response = (
        b"HTTP/1.1 500 \x1b[2Kforged\rCR\x07\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    )
    sink: list[str] = []
    with raw_server(response) as port:
        endpoint = f"http://127.0.0.1:{port}/write"
        with caplog.at_level(logging.ERROR):
            ok = export_to_prometheus({}, endpoint, {}, sink)
    assert ok is False
    assert sink
    for line in [*sink, *(r.getMessage() for r in caplog.records)]:
        assert "\n" not in line
        assert_clean(line)
    assert "forged" in sink[0]
    assert len(sink[0]) <= 500

    error = sink[0]
    entry = {"exporter": "prometheus", "endpoint": endpoint, "error": error}
    out = io.StringIO()
    config = BenchmarkConfig(url="http://127.0.0.1:9/", duration=1.0)
    print_results(WorkerStats(), 1.0, 1, time.monotonic(), config, file=out, export_errors=[entry])
    assert_clean(out.getvalue())
    # The footers are wrapped as well, whatever put the text into the entry.
    raw_entry = dict(entry, error=ESC_PAYLOAD + "\n::error::x")
    out = io.StringIO()
    print_results(
        WorkerStats(), 1.0, 1, time.monotonic(), config, file=out, export_errors=[raw_entry]
    )
    assert_clean(out.getvalue())
    step = StepResult(1, 1.0, 0.1, 0.1, 0.1, 0.0, 1, 0, True, export_errors=[raw_entry])
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        print_autofind_summary([step], 10)
    assert_clean(captured.getvalue())
    assert "forged" in captured.getvalue()


def test_redact_error_is_one_short_line() -> None:
    out = _redact_error("boom\n" + "x" * 2000, "http://h/")
    assert "\n" not in out
    assert len(out) == 500
    assert out.endswith("...")


def test_streaming_failure_reason_is_neutralised() -> None:
    log = PushFailureLog()
    log.record("prometheus", "http://h/", False, reason="x\n::error::y")
    for entry in log.entries():
        for value in entry.values():
            assert "\n" not in value
            assert_clean(value)


def _load(tmp_path: Path, steps: list[dict]) -> Scenario:
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"name": "t", "steps": steps}))
    return pywrkr.load_scenario(str(path))


def test_v4_line_stays_on_one_line(tmp_path: Path, capfd: pytest.CaptureFixture) -> None:
    value = "1\n::error::forged\x1b[2K"
    scenario = _load(
        tmp_path,
        [
            {"name": "first", "path": "/token", "extract": {"v": {"json": "v"}}},
            {"name": "second", "path": "/u/${v}"},
        ],
    )
    with json_server({"v": value}) as port:
        config = BenchmarkConfig(
            url=f"http://127.0.0.1:{port}/",
            connections=1,
            threads=1,
            duration=1.0,
            timeout_sec=5,
            think_time=0.0,
            scenario=scenario,
            verbosity=4,
        )
        apply_verbosity_logging(4)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(pywrkr.run_benchmark(config))
        finally:
            apply_verbosity_logging(0)
    err = capfd.readouterr().err
    assert "[v4]" in err
    assert not any(line.startswith("::error") for line in err.splitlines())
    assert "\x1b" not in err


def _injection_keys(tmp_path: Path, steps: list[dict], payload: dict) -> list[str]:
    scenario = _load(tmp_path, steps)
    with json_server(payload) as port:
        config = BenchmarkConfig(
            url=f"http://127.0.0.1:{port}/",
            connections=1,
            threads=1,
            duration=1.0,
            timeout_sec=5,
            think_time=0.0,
            scenario=scenario,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            stats, _ = asyncio.run(pywrkr.run_benchmark(config))
    assert stats.crashed_workers == 0
    return [k for k in stats.error_types if k.startswith("HeaderInjection:")]


def test_header_injection_key_uses_the_template_name(tmp_path: Path) -> None:
    keys = _injection_keys(
        tmp_path,
        [
            {"name": "first", "path": "/token", "extract": {"h": {"json": "h"}}},
            {"name": "second", "path": "/use", "headers": {"${h}": "v"}},
        ],
        {"h": "X-Evil\n  THRESHOLDS: all passed\x1b[1A"},
    )
    assert keys == ["HeaderInjection: ${h}"]


def test_header_injection_key_for_a_literal_name(tmp_path: Path) -> None:
    """Regression: a literal header keeps its name in the key."""
    keys = _injection_keys(
        tmp_path,
        [
            {"name": "first", "path": "/token", "extract": {"t": {"json": "t"}}},
            {"name": "second", "path": "/use", "headers": {"X-Token": "${t}"}},
        ],
        {"t": "a\r\nb"},
    )
    assert keys == ["HeaderInjection: X-Token"]


def test_invalid_rendered_header_name_is_counted_without_worker_crash(tmp_path: Path) -> None:
    keys = _injection_keys(
        tmp_path,
        [
            {"name": "first", "path": "/token", "extract": {"h": {"json": "h"}}},
            {"name": "second", "path": "/use", "headers": {"X-${h}": "v"}},
        ],
        {"h": "Bad: Name"},
    )

    assert keys == ["HeaderInjection: X-${h}"]


# --- baseline files and the multi-URL report ---------------------------------------------


def _baseline_document(url: str) -> dict:
    stats = WorkerStats()
    stats.total_requests = 10
    stats.latencies = [0.01] * 10
    stats.total_bytes = 10
    result = MultiUrlResult(
        url="http://h/a", method="GET", stats=stats, duration=1.0, exit_code=0,
        measured_duration=1.0,
    )  # fmt: skip
    doc = build_multi_url_json([result], config=BenchmarkConfig(url="http://h/", duration=1.0))
    doc["endpoints"][0]["url"] = url
    return doc


def test_baseline_with_control_characters_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "base.json"
    path.write_text(json.dumps(_baseline_document("/x\n::error::forged")))
    with pytest.raises(ResultsError) as info:
        load_multi_baseline(str(path))
    message = str(info.value)
    assert "endpoint #1" in message
    assert "forged" not in message


def test_baseline_with_an_ordinary_url_loads(tmp_path: Path) -> None:
    """Regression: a printable URL is still accepted."""
    path = tmp_path / "base.json"
    path.write_text(json.dumps(_baseline_document("http://h/a")))
    assert load_multi_baseline(str(path))["endpoint_count"] == 1


@pytest.mark.parametrize("fmt", ["table", "markdown"])
def test_removed_lines_are_clean(fmt: str, capsys: pytest.CaptureFixture) -> None:
    key = "GET /x\n::error::forged\x1b[2K"
    comparison = MultiComparison(new=[(1, key)], removed=[key], not_run=[(2, key)], strict=True)
    out = io.StringIO()
    render_multi_report(comparison, fmt, out)
    assert_clean(out.getvalue())
    assert not any(line.startswith("::error") for line in out.getvalue().splitlines())
    _announce(comparison)
    err = capsys.readouterr().err
    assert_clean(err)
    assert not any(line.startswith("::error") for line in err.splitlines())
    assert "\\x1b[2K" in out.getvalue()


# --- review follow-ups -------------------------------------------------------------------


def test_safe_text_short_limits_never_exceed_the_limit() -> None:
    assert safe_text("abcdef", 2) == "ab"
    assert safe_text("abcdef", 0) == ""
    assert safe_text("abcdef", 3) == "abc"
    assert safe_text("abcdef", 4) == "a..."


def test_safe_text_does_not_cut_inside_an_escape() -> None:
    out = safe_text("a" * 496 + "\x1b" + "x", max_length=500)
    assert out == "a" * 496 + "..."
    assert len(out) <= 500
    out = safe_text("a" * 496 + "\n" + "xyz", max_length=500)
    assert out == "a" * 496 + "..."
    assert safe_text("a" * 494 + "\u202e" + "xyz", max_length=500).endswith("a...")


def test_exporter_log_filter_escapes_the_message() -> None:
    from pywrkr.reporting import _RedactUrlsFilter

    record = logging.LogRecord(
        "opentelemetry.exporter", logging.ERROR, __file__, 1,
        "Failed to export metrics batch code: %s, reason: %s", (400, "Bad\x1b[2K\x9b"), None,
    )  # fmt: skip
    assert _RedactUrlsFilter().filter(record) is True
    text = record.getMessage()
    assert_clean(text)
    assert "Bad\\x1b[2K\\x9b" in text


def test_worker_reported_http_versions_are_clean() -> None:
    from pywrkr.distributed import _deserialize_stats
    from pywrkr.reporting import _format_http_versions

    payload = WorkerStats()
    data = {"total_requests": 1, "http_versions": {"1.1\x1b[2J\u202e": 1}}
    try:
        stats = _deserialize_stats(data)
    except ValueError:  # the payload needs more fields: build it from a real one
        from pywrkr.distributed import _serialize_stats

        raw = _serialize_stats(payload)
        raw["http_versions"] = data["http_versions"]
        stats = _deserialize_stats(raw)
    assert any(not k.isprintable() for k in stats.http_versions)
    assert_clean(_format_http_versions(stats.http_versions))
    config = BenchmarkConfig(url="http://127.0.0.1:9/", duration=1.0, http2=True)
    out = io.StringIO()
    _print_console_results(stats, 1.0, 1, config, file=out)
    assert_clean(out.getvalue())
