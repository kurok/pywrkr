"""A malformed frame from one worker must not end the master's run (#488).

Every value a worker sends either passes validation or is logged against that
worker and dropped. The honest workers' results are always kept.
"""

import asyncio
import contextlib
import json
import logging
import unittest
from io import StringIO
from unittest.mock import patch

from pywrkr import BenchmarkConfig, streaming
from pywrkr.config import DEFAULT_RESERVOIR_SIZE, LatencyBreakdown, WorkerStats, merge_stats
from pywrkr.distributed import (
    ProgressAggregator,
    _deserialize_progress,
    _deserialize_stats,
    _MasterExporter,
    _recv_msg,
    _serialize_stats,
    run_master,
)
from tests.helpers import _bound_port, _frame

BIG = 10**400


def _reader(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


class TestRecvMsgObjectOnly(unittest.IsolatedAsyncioTestCase):
    async def test_top_level_array_is_a_connection_error(self):
        for body in ([], "x", 1):
            with self.subTest(body=body):
                with self.assertRaises(ConnectionError) as cm:
                    await _recv_msg(_reader(_frame(body)))
                self.assertIn("expected a JSON object", str(cm.exception))

    async def test_a_huge_integer_literal_is_a_connection_error(self):
        payload = b'{"seq": ' + b"9" * 5000 + b"}"
        data = len(payload).to_bytes(4, "big") + payload
        with self.assertRaises(ConnectionError):
            await _recv_msg(_reader(data))

    async def test_an_object_is_returned(self):
        self.assertEqual(await _recv_msg(_reader(_frame({"a": 1}))), {"a": 1})


class TestDeserializeStatsTypes(unittest.TestCase):
    def test_wrong_typed_values_are_named_value_errors(self):
        cases = [
            ({"error_types": {"x": "y"}}, "error_types"),
            ({"status_codes": {"200": "y"}}, "status_codes"),
            ({"http_versions": {"1.1": []}}, "http_versions"),
            ({"step_errors": {"s": "y"}}, "step_errors"),
            ({"step_requests": {"s": -1}}, "step_requests"),
            ({"step_latencies": {"s": 5}}, "step_latencies"),
            ({"step_latencies": {"s": ["x"]}}, "step_latencies"),
            ({"latencies": ["x"]}, "latencies"),
            ({"rps_timeline": [[1]]}, "rps_timeline"),
            ({"rps_timeline": [[1, "x"]]}, "rps_timeline"),
            ({"breakdowns": [{"dns": "x"}]}, "dns"),
            ({"breakdowns": [{"is_reused": "x"}]}, "is_reused"),
            ({"breakdowns": [{"available": ["bogus"]}]}, "available"),
        ]
        for payload, name in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError) as cm:
                    _deserialize_stats(payload)
                self.assertIn(name, str(cm.exception))

    def test_out_of_range_numbers_are_value_errors(self):
        for payload in (
            {"rate_span": BIG},
            {"total_requests": BIG},
            {"latencies": [BIG]},
            {"latencies_total_seen": BIG},
            {"error_types": {"x": BIG}},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    _deserialize_stats(payload)

    def test_seen_must_agree_with_the_samples_sent(self):
        cases = {
            "lat_seen_huge_empty": {"latencies": [], "latencies_total_seen": 2**53},
            "lat_seen_below_len": {"latencies": [0.1, 0.2], "latencies_total_seen": 1},
            "bd_seen_huge_empty": {"breakdowns": [], "breakdowns_total_seen": 2**53},
            "bd_seen_below_len": {"breakdowns": [{}, {}], "breakdowns_total_seen": 1},
            "lat_seen_huge_one_sample": {"latencies": [0.1], "latencies_total_seen": 2**53},
            "bd_seen_huge_one_sample": {"breakdowns": [{}], "breakdowns_total_seen": 2**53},
        }
        for name, payload in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError) as cm:
                    _deserialize_stats(payload)
                self.assertIn("total_seen", str(cm.exception))

    def test_status_code_keys_must_be_codes(self):
        for key in ("9" * 4000, "99", "1000", "abc", "-200", "２００"):
            with self.subTest(key=key[:10]):
                with self.assertRaises(ValueError) as cm:
                    _deserialize_stats({"status_codes": {key: 1}})
                self.assertIn("status_codes", str(cm.exception))
        self.assertEqual(_deserialize_stats({"status_codes": {"404": 2}}).status_codes, {404: 2})

    def test_counters_must_not_be_negative(self):
        for payload in (
            {"total_requests": -5},
            {"latencies_total_seen": -1},
            {"breakdowns_total_seen": -1},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError) as cm:
                    _deserialize_stats(payload)
                self.assertIn("negative", str(cm.exception))

    def test_smoke_duration_and_timeline_cases_stay_rejected(self):
        with self.assertRaises(ValueError):
            _deserialize_stats({"rps_timeline": [[1]]})

    def test_real_worker_payload_round_trips_and_merges(self):
        ws = WorkerStats()
        ws.total_requests = 3
        ws.total_bytes = 300
        ws.errors = 1
        ws.status_codes[200] = 2
        ws.status_codes[500] = 1
        ws.error_types["Timeout"] = 1
        ws.http_versions["1.1"] = 3
        ws.latencies.extend([0.1, 0.2, 0.3])
        ws.step_latencies["s"] = [0.1, 0.2]
        ws.step_errors["s"] = 1
        ws.step_requests["s"] = 3
        ws.rps_timeline = [(1.0, 1), (2.0, 2)]
        ws.breakdowns.extend(
            [
                LatencyBreakdown(0.01, 0.02, 0.03, 0.04, 0.05, True, ("ttfb", "transfer")),
                LatencyBreakdown(),
            ]
        )
        wire = json.loads(json.dumps(_serialize_stats(ws)))
        back = _deserialize_stats(wire)
        merged = merge_stats([back])
        self.assertEqual(merged.total_requests, 3)
        self.assertEqual(merged.total_bytes, 300)
        self.assertEqual(merged.status_codes, {200: 2, 500: 1})
        self.assertEqual(merged.error_types, {"Timeout": 1})
        self.assertEqual(merged.step_requests, {"s": 3})
        self.assertEqual(len(merged.latencies), 3)
        self.assertEqual(len(merged.breakdowns), 2)
        self.assertEqual(merged.breakdowns[0].available, ("ttfb", "transfer"))

    def test_latencies_over_the_reservoir_size_are_not_all_validated(self):
        items = [0.1] * DEFAULT_RESERVOIR_SIZE + ["x"]
        # Only the first DEFAULT_RESERVOIR_SIZE items are kept, so only they count.
        _deserialize_stats({"latencies": items})


class TestDeserializeProgressBounds(unittest.TestCase):
    def test_non_finite_and_huge_values_never_raise(self):
        p = _deserialize_progress(
            {
                "seq": float("inf"),
                "total_requests": BIG,
                "window_samples": [BIG, 1.7e308, -1.0, float("nan"), 0.1],
            },
            0.0,
        )
        self.assertEqual(p.seq, 0)
        self.assertEqual(p.total_requests, 0)
        self.assertEqual(p.window_samples, [0.1])

    def test_active_users_out_of_range_is_dropped(self):
        for value in (BIG, -1, True, "3"):
            with self.subTest(value=value):
                self.assertIsNone(_deserialize_progress({"active_users": value}, 0.0).active_users)
        self.assertEqual(_deserialize_progress({"active_users": 4}, 0.0).active_users, 4)

    def test_samples_are_capped(self):
        p = _deserialize_progress({"window_samples": [0.5] * 200_000}, 0.0)
        self.assertEqual(len(p.window_samples), 100_000)


class TestWindowLatency(unittest.TestCase):
    def test_extreme_samples_do_not_raise(self):
        result = streaming._window_latency([1.7e308, -1.7e308])
        self.assertEqual(result, {"min": -1.7e308, "max": 1.7e308, "mean": 0.0})


class TestMasterExporterIsolation(unittest.IsolatedAsyncioTestCase):
    def make(self):
        config = BenchmarkConfig(url="http://x/", otel_endpoint="http://c/")
        agg = ProgressAggregator(1, 0.05)
        return _MasterExporter(config, agg, 0.05, start=0.0)

    async def test_failed_export_does_not_escape_aclose(self):
        exporter = self.make()
        with patch.object(_MasterExporter, "_export", side_effect=OverflowError("boom")):
            await exporter.start()
            with self.assertLogs("pywrkr", level="WARNING") as logs:
                await exporter.aclose(1.0)
        self.assertIn("streaming export interval failed", logs.output[-1])

    async def test_failed_export_does_not_end_the_loop(self):
        exporter = self.make()
        calls = []

        async def failing(now, final):
            calls.append(final)
            raise OverflowError("boom")

        with patch.object(_MasterExporter, "_export", side_effect=failing):
            await exporter.start()
            await asyncio.sleep(0.25)
            with self.assertLogs("pywrkr", level="WARNING"):
                await exporter.aclose(1.0)
        self.assertGreaterEqual(len([c for c in calls if not c]), 2)
        self.assertTrue(calls[-1])


def _good_stats() -> WorkerStats:
    good = WorkerStats()
    good.total_requests = 250
    good.latencies.extend([0.01] * 250)
    return good


class TestMasterSurvivesHostileWorker(unittest.IsolatedAsyncioTestCase):
    async def _run(
        self, frames: list[bytes], progress: bool = False, bad_stats=None, *, config=None
    ):
        if config is None:
            config = BenchmarkConfig(url="http://example.com", duration=1, _quiet=True)
        if progress:
            # Any target turns the reports on. The OTel SDK retries a dead one for
            # as long as the timeout below.
            config.prom_remote_write = "http://127.0.0.1:9/"
            config.export_interval = 0.5
        port_holder = [0]

        async def _peer(out: list[bytes]):
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", await _bound_port(port_holder)
            )
            ln = int.from_bytes(await reader.readexactly(4), "big")
            await reader.readexactly(ln)
            for data in out:
                writer.write(data)
            await writer.drain()
            writer.close()
            with contextlib.suppress(OSError, ConnectionError):
                await writer.wait_closed()

        good_frame = _frame(
            {
                "type": "result",
                "stats": _serialize_stats(bad_stats or _good_stats()),
                "duration": 1.0,
            }
        )
        orig_start = asyncio.start_server

        async def _patched_start(cb, host, port):
            server = await orig_start(cb, host, 0)
            port_holder[0] = server.sockets[0].getsockname()[1]
            return server

        with patch("pywrkr.distributed.asyncio.start_server", side_effect=_patched_start):
            with patch("sys.stdout", new_callable=StringIO):
                peers = [
                    asyncio.create_task(_peer([good_frame])),
                    asyncio.create_task(_peer(frames)),
                ]
                with self.assertLogs("pywrkr", level=logging.WARNING) as logs:
                    result = await asyncio.wait_for(
                        run_master(config, "127.0.0.1", 0, expect_workers=2), timeout=20
                    )
                await asyncio.gather(*peers)
        return result, logs

    def _result(self, stats: dict, duration=1.0) -> bytes:
        return _frame({"type": "result", "stats": stats, "duration": duration})

    async def test_master_keeps_good_worker_results(self):
        raw_5000 = b'{"type": "result", "stats": {}, "duration": ' + b"9" * 5000 + b"}"
        cases = {
            "array": _frame([]),
            "error_types": self._result({"error_types": {"x": "y"}}),
            "rate_span": self._result({"rate_span": BIG}),
            # Within the collection timeout, but impossible for a peer replying immediately.
            "forged_span": self._result({"total_requests": 1, "rate_span": 30.0}),
            "duration": self._result({}, duration=BIG),
            "rps_timeline": self._result({"rps_timeline": [[1]]}),
            "step_latencies": self._result({"step_latencies": {"s": 5}}),
            "digits": len(raw_5000).to_bytes(4, "big") + raw_5000,
            "negative_seen": self._result({"latencies_total_seen": -(2**40)}),
        }
        for name, data in cases.items():
            with self.subTest(name):
                result, logs = await self._run([data])
                self.assertIsNotNone(result)
                merged, _ = result
                self.assertEqual(merged.total_requests, 250)
                if name != "duration":
                    self.assertTrue(
                        any(
                            r.levelno == logging.ERROR and "malformed" in r.getMessage().lower()
                            for r in logs.records
                        ),
                        logs.output,
                    )

    async def test_only_one_cluster_interval_can_extend_a_count_run(self):
        # Two shards at 0.05 rps each get a 20s interval, but the cluster's
        # closing slot is only 10s. This peer has replied immediately.
        config = BenchmarkConfig(
            url="http://example.com", duration=None, num_requests=500, rate=0.1, _quiet=True
        )
        result, logs = await self._run(
            [self._result({"total_requests": 1, "rate_span": 15.0})], config=config
        )
        merged, _ = result
        self.assertEqual(merged.total_requests, 250)
        self.assertTrue(any("rate_span" in line for line in logs.output), logs.output)

    async def test_huge_seen_with_no_samples_does_not_erase_good_latencies(self):
        for key in ("latencies_total_seen", "breakdowns_total_seen"):
            with self.subTest(key):
                result, _ = await self._run([self._result({key: 2**53})])
                merged, _ = result
                self.assertEqual(len(merged.latencies), 250)
                self.assertEqual(merged.total_requests, 250)

    async def test_huge_seen_with_one_sample_does_not_take_over(self):
        payload = {"latencies": [9.0], "latencies_total_seen": 2**53}
        result, _ = await self._run([self._result(payload)])
        merged, _ = result
        self.assertEqual(len(merged.latencies), 250)
        self.assertNotIn(9.0, list(merged.latencies))

    async def test_negative_seen_does_not_erase_good_latencies(self):
        result, _ = await self._run([self._result({"latencies_total_seen": -(2**40)})])
        merged, _ = result
        self.assertEqual(len(merged.latencies), 250)

    async def test_hostile_progress_then_valid_result(self):
        progress = b'{"type":"progress","seq":Infinity}'
        data = len(progress).to_bytes(4, "big") + progress + self._result({"total_requests": 7})
        result, logs = await self._run([data], progress=True)
        merged, _ = result
        self.assertEqual(merged.total_requests, 257)
