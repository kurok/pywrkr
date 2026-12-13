"""rps_per_second: completed requests per whole second from the run start (#372).

``rps_timeline`` holds one entry per worker interval stamped at the interval's
start, so it is not a per-second series. These tests pin the per-second one.
"""

from __future__ import annotations

import asyncio
import io
import json
import unittest
from io import StringIO
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

import pywrkr
from pywrkr.api import Result
from pywrkr.config import (
    BenchmarkConfig,
    WorkerStats,
    fit_rps_per_second,
    merge_rps_per_second,
    merge_stats,
    rps_slot_duration,
)
from pywrkr.distributed import _deserialize_stats, _serialize_stats, run_master
from pywrkr.reporting import (
    _bucket_per_second,
    build_multi_url_json,
    build_results_dict,
    print_rps_timeline,
)
from pywrkr.workers import _count_second, run_benchmark, run_user_simulation
from tests.test_audit_distributed import _bound_port, _frame


async def _ok(request: web.Request) -> web.Response:
    return web.Response(text="ok")


def _app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", _ok)
    return app


class TestCountSecond(unittest.TestCase):
    def test_counts_by_whole_second_and_grows(self):
        counts: list[int] = []
        for t in (100.0, 100.4, 102.9, 102.0):
            _count_second(counts, t, 100.0)
        self.assertEqual(counts, [2, 0, 2])

    def test_before_run_start_lands_in_slot_zero(self):
        counts: list[int] = []
        _count_second(counts, 99.5, 100.0)
        self.assertEqual(counts, [1])


class TestMergeAndFit(unittest.TestCase):
    def test_merge_stats_sums_element_wise_with_different_lengths(self):
        a, b, c = WorkerStats(), WorkerStats(), WorkerStats()
        a.rps_per_second = [1, 2, 3]
        b.rps_per_second = [10]
        c.rps_per_second = [0, 0, 0, 7]
        self.assertEqual(merge_stats([a, b, c]).rps_per_second, [11, 2, 3, 7])

    def test_merge_of_nothing_is_empty(self):
        self.assertEqual(merge_rps_per_second([]), [])
        self.assertEqual(merge_stats([WorkerStats()]).rps_per_second, [])

    def test_fit_pads_with_zeros_to_ceil_duration(self):
        self.assertEqual(fit_rps_per_second([5, 5], 4.2), [5, 5, 0, 0, 0])

    def test_fit_folds_past_the_end_into_last_slot(self):
        self.assertEqual(fit_rps_per_second([1, 2, 3, 4, 5], 3.0), [1, 2, 12])

    def test_fit_is_at_least_one_slot(self):
        self.assertEqual(fit_rps_per_second([], 0.0), [0])
        self.assertEqual(fit_rps_per_second([2, 3], 0.2), [5])

    def test_fit_does_not_mutate_input(self):
        src = [1, 2, 3]
        fit_rps_per_second(src, 1.0)
        self.assertEqual(src, [1, 2, 3])


class TestSlotDuration(unittest.TestCase):
    def test_configured_duration_wins_over_a_longer_actual_run(self):
        self.assertEqual(rps_slot_duration(3, 3.4), 3)

    def test_early_stop_uses_the_actual_duration(self):
        self.assertEqual(rps_slot_duration(10, 2.5), 2.5)

    def test_request_count_mode_uses_the_actual_duration(self):
        self.assertEqual(rps_slot_duration(None, 4.2), 4.2)

    def test_drain_completions_fold_into_the_last_slot(self):
        # -d 3 whose last in-flight requests finished at t=3.2.
        slots = fit_rps_per_second([250, 250, 250, 40], rps_slot_duration(3, 3.2))
        self.assertEqual(slots, [250, 250, 290])


async def _slow(request: web.Request) -> web.Response:
    await asyncio.sleep(0.2)
    return web.Response(text="ok")


class TestSlotCountAgainstConfiguredDuration(unittest.IsolatedAsyncioTestCase):
    async def test_slow_endpoint_has_no_spike_in_a_partial_last_slot(self):
        app = web.Application()
        app.router.add_get("/", _slow)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/", connections=50, duration=3, _quiet=True
            )
            stats, _ = await run_benchmark(config, install_signal_handlers=False)
        ps = stats.rps_per_second
        self.assertEqual(len(ps), 3)
        self.assertEqual(sum(ps), stats.total_requests)
        buf = io.StringIO()
        print_rps_timeline(stats.rps_timeline, 0.0, 3.2, file=buf, rps_per_second=ps)
        rates = [
            float(ln.rsplit("|", 1)[1].split()[0])
            for ln in buf.getvalue().splitlines()
            if "req/s" in ln
        ]
        self.assertEqual(len(rates), 3)
        self.assertLess(max(rates), 2 * 250 * 1.2)

    async def test_ramp_up_run_has_no_empty_trailing_bar(self):
        async with TestServer(_app()) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                users=4,
                ramp_up=1.5,
                think_time=1.0,
                think_time_jitter=0.0,
                duration=3,
                _quiet=True,
            )
            stats, _ = await run_user_simulation(config, install_signal_handlers=False)
        ps = stats.rps_per_second
        self.assertEqual(len(ps), 3)
        self.assertEqual(sum(ps), stats.total_requests)
        self.assertGreater(ps[-1], 0)

    async def test_request_count_mode_uses_the_actual_duration(self):
        async with TestServer(_app()) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                connections=2,
                num_requests=20,
                duration=None,
                _quiet=True,
            )
            stats, _ = await run_benchmark(config, install_signal_handlers=False)
        self.assertEqual(stats.total_requests, 20)
        self.assertEqual(sum(stats.rps_per_second), 20)
        self.assertEqual(len(stats.rps_per_second), 1)


class TestWorkersCountCompletionSecond(unittest.IsolatedAsyncioTestCase):
    async def test_two_connections_three_seconds(self):
        async with TestServer(_app()) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                connections=2,
                duration=3,
                _quiet=True,
            )
            stats, _ = await run_benchmark(config, install_signal_handlers=False)
        # ceil of the configured duration, whatever the teardown time.
        self.assertEqual(len(stats.rps_per_second), 3)
        self.assertEqual(sum(stats.rps_per_second), stats.total_requests)
        self.assertTrue(all(c > 0 for c in stats.rps_per_second[:3]))
        # The old series has one entry per connection per interval.
        self.assertGreaterEqual(len(stats.rps_timeline), 4)

    async def test_think_time_requests_stay_in_their_completion_second(self):
        # Two users, 2s think time: requests complete near t=0, 2 and 4, so
        # seconds 1 and 3 are idle. Interval-start stamping shifted them early.
        async with TestServer(_app()) as server:
            base = f"http://127.0.0.1:{server.port}"
            config = BenchmarkConfig(
                url=base + "/",
                users=2,
                think_time=2.0,
                think_time_jitter=0.0,
                duration=4.5,
                _quiet=True,
            )
            stats, _ = await run_user_simulation(config, install_signal_handlers=False)
        ps = stats.rps_per_second
        self.assertEqual(sum(ps), stats.total_requests)
        self.assertEqual(ps[0], 2)
        self.assertEqual(ps[1], 0)
        self.assertEqual(ps[2], 2)
        self.assertEqual(ps[3], 0)

    async def test_ramp_up_first_request_of_late_user_is_not_in_second_zero(self):
        async with TestServer(_app()) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                users=2,
                ramp_up=4.0,  # user 1 starts at t=2
                think_time=30.0,
                think_time_jitter=0.0,
                duration=3.5,
                _quiet=True,
            )
            stats, _ = await run_user_simulation(config, install_signal_handlers=False)
        ps = stats.rps_per_second
        self.assertEqual(stats.total_requests, 2)
        self.assertEqual(ps[0], 1)
        self.assertEqual(ps[2], 1)
        self.assertEqual(sum(ps), 2)


class TestResultAndJson(unittest.IsolatedAsyncioTestCase):
    async def test_result_matches_to_dict_and_sums_to_total(self):
        async with TestServer(_app()) as server:
            result = await pywrkr.arun(
                f"http://127.0.0.1:{server.port}/", connections=2, duration=2
            )
        self.assertEqual(result.rps_per_second, result.to_dict()["rps_per_second"])
        self.assertEqual(sum(result.rps_per_second), result.total_requests)
        self.assertEqual(json.loads(result.to_json())["schema_version"], 1)

    def test_result_defaults_to_empty_without_the_key(self):
        r = Result(_data={"total_requests": 0}, stats=WorkerStats())
        self.assertEqual(r.rps_per_second, [])

    def test_build_results_dict_always_has_the_key(self):
        self.assertEqual(build_results_dict(WorkerStats(), 1.0, 1)["rps_per_second"], [])
        ws = WorkerStats()
        ws.rps_per_second = [3, 0, 4]
        out = build_results_dict(ws, 3.0, 1)
        self.assertEqual(out["rps_per_second"], [3, 0, 4])
        self.assertEqual(out["schema_version"], 1)

    def test_url_file_endpoint_entries_carry_it(self):
        from pywrkr.multi_url import MultiUrlResult

        ws = WorkerStats()
        ws.rps_per_second = [1, 2]
        data = build_multi_url_json([MultiUrlResult("http://x/", "GET", ws, 2.0, 0)])
        self.assertEqual(data["endpoints"][0]["rps_per_second"], [1, 2])


class TestReports(unittest.TestCase):
    def test_bucket_per_second_sums_whole_seconds(self):
        self.assertEqual(dict(_bucket_per_second([1, 2, 3, 4, 5], 2)), {0: 3, 1: 7, 2: 5})

    def test_console_bins_are_sums_of_rps_per_second(self):
        # 40s at 10 req/s except a burst in second 5: bucket size is 2s.
        ps = [10] * 40
        ps[5] = 50
        buf = io.StringIO()
        # The timeline argument deliberately disagrees; it must be ignored.
        print_rps_timeline([(0.0, 400)], 0.0, 40.0, file=buf, rps_per_second=ps)
        lines = [ln for ln in buf.getvalue().splitlines() if "req/s" in ln]
        rates = [float(ln.rsplit("|", 1)[1].split()[0]) for ln in lines]
        self.assertEqual(len(rates), 20)
        self.assertEqual(rates[2], (10 + 50) / 2)
        self.assertEqual(rates[0], 10.0)

    def test_console_falls_back_to_timeline_without_per_second(self):
        buf = io.StringIO()
        print_rps_timeline([(0.0, 10), (1.0, 10), (2.0, 10)], 0.0, 3.0, file=buf)
        self.assertIn("req/s", buf.getvalue())

    def test_html_uses_per_second_bins(self):
        from pywrkr import reporting

        ws = WorkerStats()
        ws.total_requests = 10
        ws.latencies.extend([0.01] * 10)
        ws.status_codes[200] = 10
        ws.rps_per_second = [4, 0, 6, 0]
        # A conflicting timeline, which must lose to rps_per_second.
        ws.rps_timeline = [(0.0, 10)]
        seen: list[list[float]] = []
        real = reporting.line_chart

        def spy(labels, values, *args, **kwargs):
            seen.append(list(values))
            return real(labels, values, *args, **kwargs)

        with patch.object(reporting, "line_chart", spy):
            reporting.generate_gatling_html_report(
                ws, 4.0, 1, BenchmarkConfig(url="http://localhost/")
            )
        self.assertIn([4.0, 0.0, 6.0, 0.0], seen)


class TestDistributed(unittest.IsolatedAsyncioTestCase):
    def test_serialisation_round_trip(self):
        ws = WorkerStats()
        ws.rps_per_second = [5, 0, 7]
        payload = json.loads(json.dumps(_serialize_stats(ws)))
        self.assertEqual(_deserialize_stats(payload).rps_per_second, [5, 0, 7])

    def test_payload_without_the_field_deserialises_empty(self):
        payload = _serialize_stats(WorkerStats())
        del payload["rps_per_second"]
        self.assertEqual(_deserialize_stats(payload).rps_per_second, [])

    def test_bad_values_are_rejected(self):
        for bad in ([1, -2], ["a"], [True], "nope"):
            payload = _serialize_stats(WorkerStats())
            payload["rps_per_second"] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _deserialize_stats(payload)

    async def _master_with(self, nodes: list[tuple[list[int], bool]]):
        config = BenchmarkConfig(url="http://example.com", duration=3, _quiet=True)
        port_holder = [0]

        async def _node(per_second: list[int], send_field: bool):
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", await _bound_port(port_holder)
            )
            ln = int.from_bytes(await reader.readexactly(4), "big")
            await reader.readexactly(ln)
            stats = WorkerStats()
            stats.total_requests = sum(per_second)
            stats.latencies.extend([0.01] * stats.total_requests)
            stats.rps_per_second = per_second
            payload = _serialize_stats(stats)
            if not send_field:
                del payload["rps_per_second"]
            writer.write(_frame({"type": "result", "stats": payload, "duration": 3.0}))
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        orig_start = asyncio.start_server

        async def _patched_start(cb, host, port):
            server = await orig_start(cb, host, 0)
            port_holder[0] = server.sockets[0].getsockname()[1]
            return server

        with (
            patch("pywrkr.distributed.asyncio.start_server", side_effect=_patched_start),
            patch("sys.stdout", new_callable=StringIO),
        ):
            tasks = [asyncio.create_task(_node(ps, f)) for ps, f in nodes]
            result = await asyncio.wait_for(
                run_master(config, "127.0.0.1", 0, expect_workers=len(nodes)), timeout=20
            )
            await asyncio.gather(*tasks)
        self.assertIsNotNone(result)
        return result[0]

    async def test_master_sums_nodes_by_index(self):
        merged = await self._master_with([([4, 4, 4], True), ([1, 2], True)])
        self.assertEqual(merged.rps_per_second, [5, 6, 4])
        self.assertEqual(sum(merged.rps_per_second), merged.total_requests)

    async def test_old_node_makes_the_master_fall_back(self):
        merged = await self._master_with([([4, 4, 4], True), ([1, 2], False)])
        self.assertEqual(merged.rps_per_second, [])
        self.assertEqual(merged.total_requests, 15)


if __name__ == "__main__":
    unittest.main()
