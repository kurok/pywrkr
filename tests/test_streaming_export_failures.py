"""Streaming and distributed export failures give exit 4 and ``export_errors`` (#375).

#360 covered the final export of a single-node run. These tests cover the rest:
interval pushes that fail while the closing one succeeds, snapshots that never
arrive, and a distributed run, where the master used to export nothing at the
end and a worker's exit code was never seen.

Timing: the runs are short but real. Assertions are on counts with margin (at
least N pushes happened), never on individual intervals.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import tempfile
import threading
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from pywrkr import reporting
from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.distributed import run_master, run_worker_node
from pywrkr.exit_codes import EXIT_EXPORT_FAILED, EXIT_OK, EXIT_THRESHOLD
from pywrkr.reporting import parse_threshold
from pywrkr.streaming import PushFailureLog, StreamingExporter
from pywrkr.workers import run_benchmark
from tests.collector_fixture import CollectorReceiver

SECRET = "hunter2"
PUSH_FAILURES = re.compile(r"^\d+ of \d+ streaming pushes failed \(last: .+\)$")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def dead_collector() -> str:
    """A Pushgateway URL that refuses connections, with a secret in its query."""
    return f"http://127.0.0.1:{free_port()}/gw?token={SECRET}"


def phases(errors: list[dict]) -> list[str]:
    return sorted(e["phase"] for e in errors)


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.target = CollectorReceiver().start()
        self.addCleanup(self.target.stop)

    def single_node(self, **kw) -> BenchmarkConfig:
        return BenchmarkConfig(
            url=f"{self.target.url}/",
            connections=1,
            duration=kw.pop("duration", 3.5),
            threads=1,
            timeout_sec=5,
            export_interval=1.0,
            _quiet=True,
            **kw,
        )

    async def cluster(self, config: BenchmarkConfig, workers: int = 1):
        """A master and *workers* in-process worker nodes; returns what the master returned."""
        port = free_port()
        ready = asyncio.Event()
        master = asyncio.create_task(
            run_master(config, "127.0.0.1", port, expect_workers=workers, ready=ready)
        )
        await ready.wait()
        nodes = [asyncio.create_task(run_worker_node("127.0.0.1", port)) for _ in range(workers)]
        try:
            return await asyncio.wait_for(master, timeout=60)
        finally:
            for node in nodes:
                node.cancel()
            await asyncio.wait_for(asyncio.gather(*nodes, return_exceptions=True), timeout=20)

    def master_config(self, **kw) -> BenchmarkConfig:
        return BenchmarkConfig(
            url=f"{self.target.url}/",
            connections=1,
            duration=kw.pop("duration", 3.0),
            threads=1,
            timeout_sec=5,
            _quiet=True,
            **kw,
        )


# ---------------------------------------------------------------------------
# Single node
# ---------------------------------------------------------------------------


class TestSingleNodeStreaming(_Base):
    async def test_flaky_collector_that_accepts_the_final_push_still_exits_4(self):
        with CollectorReceiver(fail_first=2) as collector:
            cfg = self.single_node(prom_remote_write=collector.url, duration=4.5)
            _, code = await run_benchmark(cfg)
            accepted = collector.received("/metrics/job/", status=200)
            refused = collector.received("/metrics/job/", status=503)
        self.assertEqual(code, EXIT_EXPORT_FAILED)
        # The collector did take the closing push: the failure is only in the
        # earlier ones, which is exactly what used to exit 0.
        self.assertGreaterEqual(len(accepted), 1)
        self.assertEqual(len(refused), 2)
        self.assertTrue(any(b'export="final"' in r.body for r in accepted))
        errors = cfg._export_errors
        self.assertEqual(phases(errors), ["streaming"])
        self.assertEqual(errors[0]["exporter"], "prometheus")
        self.assertRegex(errors[0]["error"], PUSH_FAILURES)
        self.assertTrue(errors[0]["error"].startswith("2 of "))

    async def test_dead_collector_gives_one_entry_per_phase_and_no_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "r.json")
            cfg = self.single_node(prom_remote_write=dead_collector(), json_output=out)
            cfg._quiet = False
            stdout = StringIO()
            with patch("sys.stdout", stdout), patch("sys.stderr", new_callable=StringIO):
                _, code = await run_benchmark(cfg)
            raw = Path(out).read_text()
        self.assertEqual(code, EXIT_EXPORT_FAILED)
        errors = json.loads(raw)["export_errors"]
        # Several failed interval pushes aggregate into one streaming entry.
        self.assertEqual(phases(errors), ["final", "streaming"])
        self.assertTrue(all(e["exporter"] == "prometheus" for e in errors))
        self.assertNotIn(SECRET, raw)
        self.assertNotIn(SECRET, stdout.getvalue())
        self.assertIn("WARNING: metrics export failed (prometheus ", stdout.getvalue())

    async def test_unavailable_collector_503_is_recorded(self):
        with CollectorReceiver(unavailable=True) as collector:
            cfg = self.single_node(prom_remote_write=collector.url, duration=2.5)
            _, code = await run_benchmark(cfg)
        self.assertEqual(code, EXIT_EXPORT_FAILED)
        self.assertEqual(phases(cfg._export_errors), ["final", "streaming"])
        self.assertIn("503", cfg._export_errors[0]["error"])

    async def test_working_collector_exits_zero_with_no_errors(self):
        with CollectorReceiver() as collector:
            cfg = self.single_node(prom_remote_write=collector.url, duration=2.5)
            _, code = await run_benchmark(cfg)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(cfg._export_errors, [])

    async def test_threshold_breach_beats_a_dead_collector_and_errors_are_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "r.json")
            cfg = self.single_node(
                prom_remote_write=dead_collector(),
                json_output=out,
                thresholds=[parse_threshold("p95 < 1us")],
                duration=2.5,
            )
            cfg._quiet = False
            with (
                patch("sys.stdout", new_callable=StringIO),
                patch("sys.stderr", new_callable=StringIO),
            ):
                _, code = await run_benchmark(cfg)
            data = json.loads(Path(out).read_text())
        self.assertEqual(code, EXIT_THRESHOLD)
        self.assertIn("streaming", phases(data["export_errors"]))

    async def test_snapshots_that_never_arrive_exit_4(self):
        """A collector that hangs is a failed export, not a quiet success."""
        real_aclose = StreamingExporter.aclose

        async def aclose_leaving_two_in_flight(self):
            await real_aclose(self)
            self.queued += 2  # two snapshots queued, neither sent nor failed

        with CollectorReceiver() as collector:
            cfg = self.single_node(prom_remote_write=collector.url, duration=2.5)
            with patch.object(StreamingExporter, "aclose", aclose_leaving_two_in_flight):
                _, code = await run_benchmark(cfg)
        self.assertEqual(code, EXIT_EXPORT_FAILED)
        (entry,) = cfg._export_errors
        self.assertEqual(entry["phase"], "streaming")
        self.assertEqual(entry["exporter"], "streaming")
        self.assertIn("2 never delivered", entry["error"])


# ---------------------------------------------------------------------------
# Aggregation and redaction, without a run
# ---------------------------------------------------------------------------


class TestPushFailureLog(unittest.TestCase):
    def test_many_failures_make_one_entry_per_exporter_and_endpoint(self):
        log = PushFailureLog()
        for _ in range(5):
            log.record("prometheus", "http://gw:9091", False, "boom")
        log.record("prometheus", "http://gw:9091", True)
        log.record("otel", "http://otel:4318", True)
        (entry,) = log.entries()
        self.assertEqual(entry["exporter"], "prometheus")
        self.assertEqual(entry["phase"], "streaming")
        self.assertEqual(entry["error"], "5 of 6 streaming pushes failed (last: boom)")

    def test_endpoint_and_error_are_redacted(self):
        log = PushFailureLog()
        endpoint = f"http://user:{SECRET}@gw:9091/p?token={SECRET}"
        log.record("prometheus", endpoint, False, f"cannot reach {endpoint}")
        (entry,) = log.entries()
        self.assertNotIn(SECRET, json.dumps(entry))

    def test_a_clean_log_has_no_entries(self):
        log = PushFailureLog()
        log.record("otel", "http://otel:4318", True)
        self.assertEqual(log.entries(), [])

    def test_recording_is_thread_safe(self):
        log = PushFailureLog()

        def hammer():
            for _ in range(200):
                log.record("prometheus", "http://gw", False, "x")

        threads = [threading.Thread(target=hammer) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(log.entries()[0]["error"], "800 of 800 streaming pushes failed (last: x)")


class TestStreamingExporterErrors(unittest.TestCase):
    def exporter(self, **cfg) -> StreamingExporter:
        config = BenchmarkConfig(url="http://x/", prom_remote_write="http://gw:9091", **cfg)
        return StreamingExporter(config, [WorkerStats()], 1.0)

    def test_dropped_and_undelivered_are_one_aggregate_entry(self):
        exporter = self.exporter()
        exporter.dropped = 3
        exporter.queued, exporter.sent = 4, 2
        (entry,) = exporter.export_errors()
        self.assertEqual(entry["phase"], "streaming")
        self.assertIn("3 snapshot(s) dropped", entry["error"])
        self.assertIn("2 never delivered", entry["error"])

    def test_a_failed_snapshot_without_a_recorded_push_is_still_reported(self):
        exporter = self.exporter()
        exporter.queued, exporter.failed = 1, 1
        (entry,) = exporter.export_errors()
        self.assertIn("1 snapshot(s) failed", entry["error"])

    def test_forwarding_to_a_master_is_not_an_export(self):
        """No endpoint, only the sink: nothing to report, whatever the queue did."""
        exporter = StreamingExporter(
            BenchmarkConfig(url="http://x/"), [WorkerStats()], 1.0, sinks=[lambda s: True]
        )
        exporter.dropped, exporter.queued = 2, 3
        self.assertEqual(exporter.export_errors(), [])


class TestRunObservabilityExtraTags(unittest.TestCase):
    def test_extra_tags_reach_the_exporter_but_not_the_results(self):
        config = BenchmarkConfig(url="http://x/", otel_endpoint="http://o/", tags={"env": "t"})
        seen = {}

        def fake(results, endpoint, tags, error_sink=None):
            seen["tags"], seen["result_tags"] = dict(tags), dict(results["tags"])
            return True

        with patch.object(reporting, "export_to_otel", fake):
            errors = reporting.run_observability_exports(
                WorkerStats(), 1.0, 1, config, extra_tags={"role": "master"}
            )
        self.assertEqual(errors, [])
        self.assertEqual(seen["tags"], {"env": "t", "role": "master"})
        self.assertEqual(seen["result_tags"], {"env": "t"})


# ---------------------------------------------------------------------------
# Distributed
# ---------------------------------------------------------------------------


class TestDistributed(_Base):
    async def test_dead_collector_without_an_interval_exits_4(self):
        cfg = self.master_config(prom_remote_write=dead_collector(), duration=1.5)
        result = await self.cluster(cfg)
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, EXIT_EXPORT_FAILED)

    async def test_dead_otel_collector_without_an_interval_is_recorded(self):
        if not reporting.OTEL_AVAILABLE:
            self.skipTest("otel extra not installed")
        endpoint = f"http://127.0.0.1:{free_port()}/v1/metrics?token={SECRET}"
        cfg = self.master_config(otel_endpoint=endpoint, duration=1.5)
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        cfg.json_output = os.path.join(out.name, "r.json")
        # The SDK retries a refused connection until this timeout.
        with (
            patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_METRICS_TIMEOUT": "1"}),
            patch("sys.stdout", new_callable=StringIO),
        ):
            result = await self.cluster(cfg)
        self.assertIsNotNone(result)
        self.assertEqual(result[1], EXIT_EXPORT_FAILED)
        raw = Path(cfg.json_output).read_text()
        errors = json.loads(raw)["export_errors"]
        self.assertEqual(phases(errors), ["final"])
        self.assertEqual(errors[0]["exporter"], "otel")
        self.assertNotIn(SECRET, raw)
        # role=master rides on the export only; the JSON tags are the run's own.
        self.assertNotIn("role", json.loads(raw)["tags"])

    async def test_streaming_failures_exit_4_even_when_the_final_push_succeeds(self):
        with CollectorReceiver(fail_first=1) as collector:
            cfg = self.master_config(
                prom_remote_write=collector.url, export_interval=1.0, duration=4.0
            )
            result = await self.cluster(cfg)
            accepted = collector.received("/metrics/job/", status=200)
        self.assertIsNotNone(result)
        self.assertEqual(result[1], EXIT_EXPORT_FAILED)
        self.assertGreaterEqual(len(accepted), 1)

    async def test_streaming_failure_entry_is_in_the_json_and_the_footer(self):
        with CollectorReceiver(fail_first=1) as collector, tempfile.TemporaryDirectory() as tmp:
            cfg = self.master_config(
                prom_remote_write=collector.url,
                export_interval=1.0,
                duration=4.0,
                json_output=os.path.join(tmp, "r.json"),
            )
            cfg._quiet = False
            stdout = StringIO()
            with patch("sys.stdout", stdout):
                result = await self.cluster(cfg)
            errors = json.loads(Path(cfg.json_output).read_text())["export_errors"]
        self.assertIsNotNone(result)
        self.assertEqual(phases(errors), ["streaming"])
        self.assertRegex(errors[0]["error"], PUSH_FAILURES)
        self.assertIn("WARNING: metrics export failed (prometheus ", stdout.getvalue())

    async def test_only_the_master_posts_to_the_collector(self):
        """Workers used to push their partial, untagged stats to the same collector."""
        with CollectorReceiver() as collector:
            cfg = self.master_config(
                prom_remote_write=collector.url, export_interval=1.0, duration=3.0
            )
            result = await self.cluster(cfg, workers=2)
            posts = collector.received("/metrics/job/")
        self.assertIsNotNone(result)
        self.assertEqual(result[1], EXIT_OK)
        # Interval snapshots plus the merged final export.
        self.assertGreaterEqual(len(posts), 2)
        for post in posts:
            self.assertIn(b'role="master"', post.body)
        merged = [p for p in posts if b"export=" not in p.body]
        self.assertEqual(len(merged), 1)
        self.assertIn(b'workers_reported="2"', merged[0].body)

    async def test_the_merged_export_happens_without_an_interval(self):
        with CollectorReceiver() as collector:
            cfg = self.master_config(prom_remote_write=collector.url, duration=1.5)
            result = await self.cluster(cfg)
            posts = collector.received("/metrics/job/")
        self.assertIsNotNone(result)
        self.assertEqual(len(posts), 1)
        self.assertIn(b'role="master"', posts[0].body)

    async def test_threshold_breach_beats_a_dead_collector_and_errors_are_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self.master_config(
                prom_remote_write=dead_collector(),
                duration=1.5,
                thresholds=[parse_threshold("p95 < 1us")],
                json_output=os.path.join(tmp, "r.json"),
            )
            cfg._quiet = False
            with patch("sys.stdout", new_callable=StringIO):
                result = await self.cluster(cfg)
            data = json.loads(Path(cfg.json_output).read_text())
        self.assertIsNotNone(result)
        self.assertEqual(result[1], EXIT_THRESHOLD)
        self.assertEqual(phases(data["export_errors"]), ["final"])

    async def test_workers_clear_their_endpoints_but_keep_the_interval(self):
        """The worker still has to sample: its interval feeds the master."""
        seen = {}
        real = run_benchmark

        async def spy(config, **kw):
            seen["otel"], seen["prom"] = config.otel_endpoint, config.prom_remote_write
            seen["interval"] = config.export_interval
            seen["sink"] = kw.get("on_snapshot") is not None
            return await real(config, **kw)

        cfg = self.master_config(
            prom_remote_write="http://127.0.0.1:1/", export_interval=1.0, duration=1.5
        )
        with (
            patch("pywrkr.distributed.run_benchmark", spy),
            patch("pywrkr.reporting.export_to_prometheus", return_value=True),
        ):
            result = await self.cluster(cfg)
        self.assertIsNotNone(result)
        self.assertEqual(seen, {"otel": None, "prom": None, "interval": 1.0, "sink": True})
