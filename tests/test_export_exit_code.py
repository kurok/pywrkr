"""A failed metrics export has its own exit code, and never hides a verdict (#360)."""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from pywrkr import api
from pywrkr.config import BenchmarkConfig, WebSocketConfig, WorkerStats
from pywrkr.exit_codes import (
    EXIT_EXPORT_FAILED,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_REGRESSION,
    EXIT_THRESHOLD,
    combine_exit_codes,
)
from pywrkr.main import _build_summary_parser, _run_summary
from pywrkr.reporting import parse_threshold
from pywrkr.websockets import run_websocket_benchmark
from pywrkr.workers import run_benchmark
from tests.collector_fixture import CollectorReceiver
from tests.helpers import WsServerCase, closed_port

REPO_ROOT = Path(__file__).resolve().parent.parent
SECRET_QUERY = "?token=hunter2"


def dead_collector() -> str:
    """A Pushgateway URL that refuses connections, carrying a secret in its query."""
    return f"http://127.0.0.1:{closed_port()}/gw{SECRET_QUERY}"


# ---------------------------------------------------------------------------
# combine_exit_codes
# ---------------------------------------------------------------------------

_RANK = [EXIT_THRESHOLD, EXIT_REGRESSION, EXIT_FAILED, EXIT_EXPORT_FAILED, EXIT_OK]


@pytest.mark.parametrize("a,b", list(itertools.product(range(5), repeat=2)))
def test_every_pair_follows_the_precedence(a, b):
    expected = min((a, b), key=_RANK.index)
    assert combine_exit_codes(a, b) == expected
    assert combine_exit_codes(b, a) == expected


@pytest.mark.parametrize(
    "codes,expected",
    [
        ((2, 3, 1, 4), 2),
        ((3, 4), 3),
        ((1, 4), 1),
        ((4,), 4),
        ((), 0),
        ((0, 0), 0),
        ((130,), 130),
        ((130, 2, 3, 1, 4), 130),
        ((2, 130), 130),
        ((130, 137), 137),
    ],
)
def test_combine_exit_codes_cases(codes, expected):
    assert combine_exit_codes(*codes) == expected


def test_old_names_still_resolve():
    from pywrkr.compare import EXIT_REGRESSION as c_reg
    from pywrkr.compare import EXIT_USAGE

    assert (c_reg, EXIT_USAGE, api.EXIT_THRESHOLD_BREACH) == (3, 64, 2)


# ---------------------------------------------------------------------------
# HTTP finalisation
# ---------------------------------------------------------------------------


class TestFinalizeRun(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.target = CollectorReceiver().start()
        self.addCleanup(self.target.stop)

    def config(self, **kw) -> BenchmarkConfig:
        kw.setdefault("prom_remote_write", dead_collector())
        return BenchmarkConfig(
            url=f"{self.target.url}/",
            connections=1,
            duration=None,
            num_requests=3,
            threads=1,
            timeout_sec=5,
            _quiet=True,
            **kw,
        )

    async def test_clean_run_with_failed_export_exits_4(self):
        _, code = await run_benchmark(self.config())
        self.assertEqual(code, EXIT_EXPORT_FAILED)

    async def test_threshold_breach_beats_export_failure(self):
        cfg = self.config(thresholds=[parse_threshold("p95 < 1us")])
        _, code = await run_benchmark(cfg)
        self.assertEqual(code, EXIT_THRESHOLD)

    async def test_regression_beats_export_failure(self):
        with patch("pywrkr.run_lifecycle.run_baseline_gate", return_value=3):
            _, code = await run_benchmark(self.config())
        self.assertEqual(code, EXIT_REGRESSION)

    async def test_all_failed_beats_export_failure(self):
        cfg = self.config()
        cfg.url = f"http://127.0.0.1:{closed_port()}/"
        _, code = await run_benchmark(cfg)
        self.assertEqual(code, EXIT_FAILED)

    async def test_unwritable_json_beats_export_failure(self):
        cfg = self.config(json_output="/nonexistent-360/x.json")
        cfg._quiet = False
        with patch("sys.stdout", new_callable=StringIO), patch("sys.stderr", new_callable=StringIO):
            _, code = await run_benchmark(cfg)
        self.assertEqual(code, EXIT_FAILED)

    async def test_working_collector_still_exits_zero(self):
        with CollectorReceiver() as collector:
            _, code = await run_benchmark(self.config(prom_remote_write=collector.url))
        self.assertEqual(code, EXIT_OK)

    async def test_json_and_footer_report_the_failure_without_the_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "r.json")
            cfg = self.config(json_output=out)
            cfg._quiet = False
            stdout = StringIO()
            with patch("sys.stdout", stdout), patch("sys.stderr", new_callable=StringIO):
                _, code = await run_benchmark(cfg)
            raw = Path(out).read_text()
        data = json.loads(raw)
        self.assertEqual(code, EXIT_EXPORT_FAILED)
        self.assertEqual(len(data["export_errors"]), 1)
        err = data["export_errors"][0]
        self.assertEqual(err["exporter"], "prometheus")
        # #375: entries say whether the final export or a streaming push failed.
        self.assertEqual(err["phase"], "final")
        self.assertIn("/gw", err["endpoint"])
        self.assertTrue(err["error"])
        self.assertNotIn("hunter2", raw)
        text = stdout.getvalue()
        self.assertNotIn("hunter2", text)
        # The whole report still prints, with the warning in the footer, after it.
        self.assertIn("Requests/sec", text)
        warning = text.index("WARNING: metrics export failed (prometheus ")
        self.assertGreater(warning, text.rindex("=" * 70, 0, warning) - 1)
        self.assertGreater(warning, text.index("Requests/sec"))

    async def test_json_has_an_empty_export_errors_when_nothing_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "r.json")
            cfg = self.config(prom_remote_write=None, json_output=out)
            cfg._quiet = False
            with patch("sys.stdout", new_callable=StringIO):
                _, code = await run_benchmark(cfg)
            data = json.loads(Path(out).read_text())
        self.assertEqual(code, 0)
        self.assertEqual(data["export_errors"], [])

    async def test_library_result_carries_the_export_failure(self):
        result = await api.arun(
            f"{self.target.url}/",
            connections=1,
            duration=None,
            num_requests=3,
            prom_remote_write=dead_collector(),
        )
        self.assertEqual(result.exit_code, EXIT_EXPORT_FAILED)
        self.assertEqual(result.export_errors[0]["exporter"], "prometheus")
        self.assertEqual(result.to_dict()["export_errors"], result.export_errors)
        self.assertNotIn("hunter2", result.to_json())


class TestResultExitCode(unittest.TestCase):
    def result(self, errors=(), total=5, failed=0):
        data = {"total_requests": total, "total_errors": failed, "export_errors": list(errors)}
        return api.Result(_data=data, stats=WorkerStats())

    def test_export_error_alone_is_4(self):
        r = self.result([{"exporter": "otel", "endpoint": "http://c", "error": "x"}])
        self.assertEqual(r.exit_code, 4)

    def test_all_failed_beats_export_error(self):
        err = [{"exporter": "otel", "endpoint": "http://c", "error": "x"}]
        self.assertEqual(self.result(err, total=5, failed=5).exit_code, 1)

    def test_no_key_means_no_errors(self):
        r = api.Result(_data={}, stats=WorkerStats())
        self.assertEqual((r.export_errors, r.exit_code), ([], 0))


# ---------------------------------------------------------------------------
# WebSocket finalisation
# ---------------------------------------------------------------------------


class TestWebSocketFinalize(WsServerCase):
    def ws_config(self, **kw):
        kw.setdefault("prom_remote_write", dead_collector())
        return BenchmarkConfig(
            url=self.ws_url("/echo"),
            connections=1,
            duration=0.5,
            _quiet=True,
            websocket=WebSocketConfig(messages=["x"], message_interval=0.05),
            **kw,
        )

    async def test_clean_run_with_failed_export_exits_4(self):
        _, code = await run_websocket_benchmark(self.ws_config(), install_signal_handlers=False)
        self.assertEqual(code, EXIT_EXPORT_FAILED)

    async def test_threshold_breach_beats_export_failure(self):
        cfg = self.ws_config(thresholds=[parse_threshold("p95 < 1us")])
        _, code = await run_websocket_benchmark(cfg, install_signal_handlers=False)
        self.assertEqual(code, EXIT_THRESHOLD)

    async def test_regression_beats_export_failure(self):
        with patch("pywrkr.run_lifecycle.run_baseline_gate", return_value=3):
            _, code = await run_websocket_benchmark(self.ws_config(), install_signal_handlers=False)
        self.assertEqual(code, EXIT_REGRESSION)

    async def test_unwritable_json_beats_export_failure(self):
        cfg = self.ws_config(json_output="/nonexistent-360/x.json")
        cfg._quiet = False
        with patch("sys.stdout", new_callable=StringIO), patch("sys.stderr", new_callable=StringIO):
            _, code = await run_websocket_benchmark(cfg, install_signal_handlers=False)
        self.assertEqual(code, EXIT_FAILED)

    async def test_every_handshake_failing_beats_export_failure(self):
        cfg = self.ws_config()
        cfg.url = f"ws://127.0.0.1:{closed_port()}/echo"
        _, code = await run_websocket_benchmark(cfg, install_signal_handlers=False)
        self.assertEqual(code, EXIT_FAILED)


# ---------------------------------------------------------------------------
# pywrkr summary
# ---------------------------------------------------------------------------

EXPORT_ERR = [{"exporter": "otel", "endpoint": "http://c:4318/v1/metrics", "error": "refused"}]


class TestSummaryVerdict(unittest.TestCase):
    def summarize(self, results, *argv) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r.json")
            Path(path).write_text(json.dumps(results))
            args = _build_summary_parser().parse_args([path, *argv])
            with patch("sys.stdout", new_callable=StringIO) as out:
                with self.assertRaises(SystemExit) as exc:
                    _run_summary(args)
            self.out = out.getvalue()
            return exc.exception.code

    def results(self, **kw):
        base = {
            "total_requests": 100,
            "total_errors": 0,
            "requests_per_sec": 50.0,
            "percentiles": {"p95": 0.01},
            "export_errors": [],
        }
        return {**base, **kw}

    def test_export_failure_on_a_passing_run_exits_4(self):
        code = self.summarize(self.results(export_errors=EXPORT_ERR), "--threshold", "p95 < 1s")
        self.assertEqual(code, 4)
        self.assertIn("metrics export failed", self.out)
        self.assertIn("**Export failed:**", self.out)

    def test_threshold_breach_beats_it(self):
        code = self.summarize(self.results(export_errors=EXPORT_ERR), "--threshold", "p95 < 1us")
        self.assertEqual(code, 2)

    def test_regression_beats_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = os.path.join(tmp, "base.json")
            Path(base).write_text(json.dumps(self.results(percentiles={"p95": 0.001})))
            code = self.summarize(
                self.results(export_errors=EXPORT_ERR),
                "--baseline",
                base,
                "--fail-on",
                "p95 > +10%",
            )
        self.assertEqual(code, 3)

    def test_clean_results_without_the_key_still_pass(self):
        results = self.results()
        del results["export_errors"]
        with patch("pywrkr.main.sys.exit") as ex:
            self.summarize_no_exit(results)
        ex.assert_not_called()

    def summarize_no_exit(self, results):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r.json")
            Path(path).write_text(json.dumps(results))
            with patch("sys.stdout", new_callable=StringIO):
                _run_summary(_build_summary_parser().parse_args([path]))


# ---------------------------------------------------------------------------
# action.yml
# ---------------------------------------------------------------------------


class TestActionVerdict(unittest.TestCase):
    """There is no action harness beyond the structural checks in test_ci.py, so
    run the action's own Verdict script under bash."""

    @classmethod
    def setUpClass(cls):
        action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
        steps = {s["name"]: s for s in action["runs"]["steps"]}
        cls.verdict = steps["Verdict"]["run"]
        cls.summary = steps["Render summary"]["run"]

    def run_verdict(self, verdict: str, soft_fail: str = "false", run_rc: str = "0"):
        env = {
            "PATH": os.environ["PATH"],
            "SOFT_FAIL": soft_fail,
            "VERDICT": verdict,
            "RUN_RC": run_rc,
            "SUMMARY_RC": "4",
        }
        return subprocess.run(
            ["bash", "-c", self.verdict], env=env, capture_output=True, text=True, check=False
        )

    def test_summary_step_maps_exit_4_to_export_failed(self):
        self.assertIn("4) VERDICT=export-failed", self.summary)

    def test_export_failed_fails_the_step_with_a_clear_message(self):
        proc = self.run_verdict("export-failed", run_rc="4")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("could not export its metrics", proc.stdout)

    def test_soft_fail_reports_without_failing(self):
        proc = self.run_verdict("export-failed", soft_fail="true", run_rc="4")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("could not export its metrics", proc.stdout)

    def test_other_verdicts_are_unchanged(self):
        self.assertEqual(self.run_verdict("pass").returncode, 0)
        self.assertEqual(self.run_verdict("threshold").returncode, 1)
        self.assertEqual(self.run_verdict("regression").returncode, 1)
        self.assertIn("exited 1", self.run_verdict("pass", run_rc="1").stdout)

    # Exit 64 (a rejected command line) is its own verdict, never "threshold".

    def test_summary_step_maps_exit_64_to_usage_error(self):
        self.assertIn("64) VERDICT=usage-error", self.summary)

    def test_usage_error_fails_the_step_with_a_clear_message(self):
        proc = self.run_verdict("usage-error", run_rc="0")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("exit 64", proc.stdout)
        self.assertNotIn("was breached", proc.stdout)

    def test_soft_fail_reports_a_usage_error_without_failing(self):
        proc = self.run_verdict("usage-error", soft_fail="true")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("exit 64", proc.stdout)

    def test_a_run_that_exited_64_is_explained(self):
        proc = self.run_verdict("pass", run_rc="64")
        self.assertEqual(proc.returncode, 64)
        self.assertIn("rejected its command line", proc.stdout)

    def test_run_step_explains_exit_64_when_no_results_were_written(self):
        action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
        run_step = next(s for s in action["runs"]["steps"] if s.get("id") == "run")
        self.assertIn('"$RC" = "64"', run_step["run"])
        self.assertIn("rejected its command line", run_step["run"])


# ---------------------------------------------------------------------------
# --url-file: the combined exit code uses the same precedence
# ---------------------------------------------------------------------------


def _mu(code: int):
    from pywrkr.multi_url import MultiUrlResult

    return MultiUrlResult(
        url="http://x/", method="GET", stats=WorkerStats(), duration=1.0, exit_code=code
    )


@pytest.mark.parametrize(
    "codes,expected",
    [((2, 4), 2), ((4, 2), 2), ((3, 4), 3), ((1, 4), 1), ((4, 0), 4), ((0, 0), 0), ((4, 4), 4)],
)
def test_url_file_combines_endpoint_codes_by_precedence(codes, expected):
    from types import SimpleNamespace

    from pywrkr.main import _run_mode

    args = SimpleNamespace(url_file="f", url_entries=[object()])
    config = BenchmarkConfig(url="http://x/")
    results = [_mu(c) for c in codes]

    async def fake(entries, cfg):
        return results

    with patch("pywrkr.main.run_multi_url", fake), pytest.raises(SystemExit) as exc:
        _run_mode(config, args)
    assert exc.value.code == expected


def test_url_file_write_failure_keeps_precedence():
    from types import SimpleNamespace

    from pywrkr.main import _exit_code_of

    args = SimpleNamespace(autofind=False)
    assert _exit_code_of([_mu(2), _mu(4)], args) == 2
    assert _exit_code_of([_mu(4)], args) == 4


class TestUrlFileEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def test_threshold_breach_and_dead_collector_exit_2_and_are_recorded(self):
        from pywrkr.multi_url import UrlEntry, run_multi_url
        from pywrkr.reporting import build_multi_url_json

        with CollectorReceiver() as target:
            config = BenchmarkConfig(
                url=f"{target.url}/",
                connections=1,
                duration=None,
                num_requests=2,
                threads=1,
                timeout_sec=5,
                _quiet=True,
                thresholds=[parse_threshold("p95 < 1us")],
                prom_remote_write=dead_collector(),
            )
            entries = [UrlEntry(f"{target.url}/a"), UrlEntry(f"{target.url}/b")]
            with patch("sys.stdout", new_callable=StringIO):
                results = await run_multi_url(entries, config)
        self.assertEqual([r.exit_code for r in results], [2, 2])
        data = build_multi_url_json(results)
        self.assertEqual(len(data["export_errors"]), 2)
        self.assertEqual([e["index"] for e in data["export_errors"]], [1, 2])
        for entry in data["endpoints"]:
            self.assertEqual(entry["export_errors"][0]["exporter"], "prometheus")
        self.assertNotIn("hunter2", json.dumps(data))

    def test_json_without_failures_has_empty_lists(self):
        from pywrkr.reporting import build_multi_url_json

        data = build_multi_url_json([_mu(0)])
        self.assertEqual(data["export_errors"], [])
        self.assertEqual(data["endpoints"][0]["export_errors"], [])


class TestMultiUrlSummary(TestSummaryVerdict):
    def test_a_multi_url_file_with_export_errors_exits_4(self):
        from pywrkr.reporting import build_multi_url_json

        res = _mu(4)
        res.export_errors = EXPORT_ERR
        data = build_multi_url_json([res])
        data.setdefault("percentiles", {})
        code = self.summarize(data)
        self.assertEqual(code, 4)


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_redact_error_handles_the_rewritten_otel_endpoint():
    from pywrkr.reporting import _redact_error

    endpoint = "http://u:PWSECRET@c:4318?token=SEKRET"
    rewritten = "HTTPConnectionPool(host='c'): url: /v1/metrics?token=SEKRET (via http://u:PWSECRET@c:4318/v1/metrics?token=SEKRET)"
    out = _redact_error(rewritten, endpoint)
    assert "SEKRET" not in out and "PWSECRET" not in out
    assert "/v1/metrics" in out


def test_redact_error_leaves_plain_text_alone():
    from pywrkr.reporting import _redact_error

    msg = "<urlopen error [Errno 61] Connection refused>"
    assert _redact_error(msg, "http://c/") == msg


def test_otel_export_failure_logs_never_contain_the_secrets(caplog, monkeypatch):
    pytest.importorskip("opentelemetry.sdk.metrics")
    import logging

    # A short exporter timeout keeps the SDK's retries (and its "Transient error"
    # warnings, which this test checks) but brings the test from ~20 s to ~1 s.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_TIMEOUT", "1")
    # Let the SDK meet the closed port itself, although pywrkr would stop before it.
    monkeypatch.setattr("pywrkr.reporting._otel_unreachable", lambda url: None)

    from pywrkr.reporting import export_to_otel

    endpoint = f"http://u:PWSECRET@127.0.0.1:{closed_port()}?token=SEKRET"
    errors: list[str] = []
    with caplog.at_level(logging.DEBUG):
        ok = export_to_otel({"total_requests": 1, "duration_sec": 1.0}, endpoint, {}, errors)
    assert ok is False
    text = caplog.text + "\n".join(errors)
    assert text.strip()
    assert "PWSECRET" not in text
    assert "SEKRET" not in text


class TestOtelTracebackRedaction:
    """The log filter also covers tracebacks and stack info (#378)."""

    LOGGERS = (
        "opentelemetry.exporter.otlp.proto.http",
        "opentelemetry.sdk.metrics._internal.export",
        "opentelemetry.sdk.metrics._internal",
        "pywrkr.streaming",
    )
    SECRET_URL = "http://u:PWSECRET@h/v1/metrics?token=SEKRET"

    @staticmethod
    def _logged_exception(name, secret_url=None):
        import logging

        try:
            raise RuntimeError(secret_url or "boom")
        except RuntimeError:
            logging.getLogger(name).debug("failed", exc_info=True, stack_info=True)

    def test_raising_exporter_leaks_nothing(self, caplog, monkeypatch):
        pytest.importorskip("opentelemetry.sdk.metrics")
        import io
        import logging

        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        from pywrkr.reporting import export_to_otel

        monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_TIMEOUT", "1")

        def boom(self, *a, **k):
            raise RuntimeError(self_url)

        self_url = self.SECRET_URL
        monkeypatch.setattr(OTLPMetricExporter, "export", boom)
        monkeypatch.setattr("pywrkr.reporting._otel_unreachable", lambda url: None)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            with caplog.at_level(logging.DEBUG):
                export_to_otel({"total_requests": 1, "duration_sec": 1.0}, self.SECRET_URL, {}, [])
        finally:
            root.removeHandler(handler)
        out = stream.getvalue()
        assert "RuntimeError" in out and "Traceback" in out
        texts = [caplog.text, out]
        for r in caplog.records:
            texts += [r.getMessage(), r.exc_text or "", r.stack_info or ""]
        for t in texts:
            assert "PWSECRET" not in t and "SEKRET" not in t

    def test_install_is_idempotent(self):
        import logging

        from pywrkr.reporting import _install_otel_log_redaction, _RedactUrlsFilter

        _install_otel_log_redaction()
        _install_otel_log_redaction()
        for name in self.LOGGERS:
            filters = logging.getLogger(name).filters
            assert sum(isinstance(f, _RedactUrlsFilter) for f in filters) == 1

    def test_clean_exception_keeps_exc_info(self, caplog):
        import logging

        from pywrkr.reporting import _install_otel_log_redaction

        _install_otel_log_redaction()
        with caplog.at_level(logging.DEBUG):
            self._logged_exception("pywrkr.streaming")
        rec = [r for r in caplog.records if r.getMessage() == "failed"][-1]
        assert rec.exc_info is not None

    def test_unrelated_logger_is_untouched(self, caplog):
        import logging

        from pywrkr.reporting import _install_otel_log_redaction

        _install_otel_log_redaction()
        with caplog.at_level(logging.DEBUG):
            self._logged_exception("some.unrelated.logger", self.SECRET_URL)
        rec = [r for r in caplog.records if r.name == "some.unrelated.logger"][-1]
        assert rec.exc_info is not None
        assert "PWSECRET" in caplog.text

    def test_streaming_debug_traceback_is_redacted(self, caplog):
        import asyncio
        import logging

        from pywrkr.config import BenchmarkConfig
        from pywrkr.streaming import StreamingExporter

        async def make():
            return StreamingExporter(BenchmarkConfig(url="http://x/"), [], 1.0)

        asyncio.run(make())
        with caplog.at_level(logging.DEBUG, logger="pywrkr.streaming"):
            self._logged_exception("pywrkr.streaming", self.SECRET_URL)
        assert "RuntimeError" in caplog.text
        assert "PWSECRET" not in caplog.text and "SEKRET" not in caplog.text

    def test_unformattable_exc_info_does_not_raise(self):
        import logging

        from pywrkr.reporting import _RedactUrlsFilter

        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "m", None, None)
        rec.exc_info = ("not", "a", "tuple")  # type: ignore[assignment]
        assert _RedactUrlsFilter().filter(rec) is True

    def test_failing_get_message_is_neutralised(self):
        import logging

        from pywrkr.reporting import _RedactUrlsFilter

        try:
            raise RuntimeError(self.SECRET_URL)
        except RuntimeError:
            import sys

            exc = sys.exc_info()
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "bad %d format", ("a",), exc)
        assert _RedactUrlsFilter().filter(rec) is True
        out = logging.Formatter().format(rec)
        assert "PWSECRET" not in out and "SEKRET" not in out
        assert "could not be redacted" in out

    def test_unformattable_exc_info_is_neutralised(self):
        import logging

        from pywrkr.reporting import _RedactUrlsFilter

        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "m", None, None)
        rec.exc_info = ("not", "a", "tuple")  # type: ignore[assignment]
        assert _RedactUrlsFilter().filter(rec) is True
        assert rec.exc_info is None
        assert rec.exc_text == "<traceback could not be redacted>"

    def test_late_child_logger_is_covered_by_handler_filter(self):
        import io
        import logging

        from pywrkr.reporting import _install_handler_redaction, _RedactUrlsFilter

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        _install_handler_redaction([handler])
        _install_handler_redaction([handler])
        assert sum(isinstance(f, _RedactUrlsFilter) for f in handler.filters) == 1
        child = logging.getLogger("opentelemetry.exporter.otlp.proto.http.newchild378")
        child.propagate = False
        child.addHandler(handler)
        try:
            self._logged_exception(child.name, self.SECRET_URL)
            child.error("see %s", self.SECRET_URL)
        finally:
            child.removeHandler(handler)
        out = stream.getvalue()
        assert out and "PWSECRET" not in out and "SEKRET" not in out

    def test_urllib3_connectionpool_is_redacted(self, caplog):
        import logging

        from pywrkr.reporting import _install_otel_log_redaction

        _install_otel_log_redaction()
        with caplog.at_level(logging.DEBUG, logger="urllib3.connectionpool"):
            logging.getLogger("urllib3.connectionpool").debug(
                '%s "%s %s %s" %s', "http://h", "POST", "/v1/metrics?token=SEKRET", "HTTP/1.1", 200
            )
        assert "/v1/metrics" in caplog.text and "SEKRET" not in caplog.text
