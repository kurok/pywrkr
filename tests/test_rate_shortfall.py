"""A --rate run must say whether it carried the load it was asked for (#451).

`--rate` promises a controlled rate. When the target cannot be sustained the run
used to exit 0 with `Target RPS` and `Requests/sec` printed as two unrelated
lines and no verdict, so 41 rps against a target of 200 read like a normal run.
"""

from __future__ import annotations

import io
import json
import unittest
import unittest.mock

from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.reporting import (
    RATE_WARN_RATIO,
    build_results_dict,
    print_results,
    rate_shortfall,
    rate_verdict,
)


def _stats(total: int = 100) -> WorkerStats:
    stats = WorkerStats()
    stats.total_requests = total
    stats.errors = 0
    stats.latencies = [0.05] * total
    stats.rps_per_second = [total // 2] * 2
    stats.rps_timeline = [[0.0, total]]
    return stats


class TestShortfallHelper(unittest.TestCase):
    def test_percentage_of_the_target(self):
        self.assertAlmostEqual(rate_shortfall(200.0, 41.5), 79.25, places=2)

    def test_exact_value_at_ninety_percent(self):
        # 10 % short of 200 is exactly the tolerance boundary.
        self.assertAlmostEqual(rate_shortfall(200.0, 180.0), 10.0, places=4)

    def test_meeting_or_beating_the_target_is_zero(self):
        self.assertEqual(rate_shortfall(100.0, 100.0), 0.0)
        self.assertEqual(rate_shortfall(100.0, 150.0), 0.0)

    def test_zero_target_is_not_a_division_by_zero(self):
        self.assertEqual(rate_shortfall(0.0, 50.0), 0.0)

    def test_tolerance_constant(self):
        self.assertEqual(RATE_WARN_RATIO, 0.9)


class TestVerdictWindow(unittest.TestCase):
    """The window is the send window, not the wall clock (#451 review)."""

    def _verdict(self, total, duration, actual, **kw):
        config = BenchmarkConfig(url="http://h/", connections=40, duration=duration, **kw)
        return rate_verdict(config, total, actual)

    def test_draining_in_flight_requests_is_not_a_shortfall(self):
        # 100 requests on schedule in -d 1, wall clock 1.29 s because of drain.
        verdict = self._verdict(100, 1.0, 1.29, rate=100.0)
        self.assertAlmostEqual(verdict.achieved_rps, 100.0)
        self.assertEqual(verdict.shortfall_pct, 0.0)
        self.assertTrue(verdict.passed)

    def test_request_count_run_is_measured_over_the_send_span(self):
        config = BenchmarkConfig(
            url="http://h/", connections=1, num_requests=50, duration=None, rate=50.0
        )
        # The wall clock (2.0 s) includes the wait for the last responses.
        verdict = rate_verdict(config, 50, 2.0, send_span=1.0)
        self.assertAlmostEqual(verdict.achieved_rps, 50.0)
        self.assertTrue(verdict.passed)
        verdict = rate_verdict(config, 50, 2.0, send_span=2.0)
        self.assertAlmostEqual(verdict.achieved_rps, 25.0)
        self.assertFalse(verdict.passed)

    def test_request_count_run_without_a_span_gets_no_verdict(self):
        config = BenchmarkConfig(
            url="http://h/", connections=1, num_requests=50, duration=None, rate=50.0
        )
        self.assertIsNone(rate_verdict(config, 50, 2.0))

    def test_interrupted_run_is_not_assessed(self):
        config = BenchmarkConfig(url="http://h/", connections=1, duration=10.0, rate=100.0)
        self.assertIsNone(rate_verdict(config, 5, 0.4, interrupted=True))

    def test_no_rate_means_no_verdict(self):
        config = BenchmarkConfig(url="http://h/", connections=1, duration=1.0)
        self.assertIsNone(rate_verdict(config, 100, 1.0))


class TestVerdictBoundaries(unittest.TestCase):
    def _verdict(self, achieved, *, rate=100.0, floor=None):
        config = BenchmarkConfig(
            url="http://h/", connections=1, duration=1.0, rate=rate, fail_on_rate=floor
        )
        return rate_verdict(config, int(achieved), 1.0)

    def test_just_below_ninety_percent_warns(self):
        verdict = self._verdict(89)
        self.assertFalse(verdict.passed)
        self.assertAlmostEqual(verdict.shortfall_pct, 11.0)

    def test_exactly_ninety_percent_passes(self):
        self.assertTrue(self._verdict(90).passed)

    def test_just_above_ninety_percent_passes(self):
        self.assertTrue(self._verdict(91).passed)

    def test_floor_below_ninety_tightens_the_warning(self):
        # floor 95: 92 is inside the 10 % tolerance but below the floor.
        verdict = self._verdict(92, floor=95.0)
        self.assertFalse(verdict.passed)
        self.assertTrue(verdict.floor_failed)
        self.assertAlmostEqual(verdict.tolerance_pct, 5.0)

    def test_floor_above_the_tolerance_does_not_relax_it(self):
        # floor 50: a run at 80 % warns (10 % rule) without failing the floor.
        verdict = self._verdict(80, floor=50.0)
        self.assertFalse(verdict.passed)
        self.assertFalse(verdict.floor_failed)
        self.assertAlmostEqual(verdict.tolerance_pct, 10.0)

    def test_a_rounding_error_in_the_span_does_not_fail_a_floor_of_100(self):
        config = BenchmarkConfig(
            url="http://h/",
            connections=1,
            duration=None,
            num_requests=100,
            rate=100.0,
            fail_on_rate=100.0,
        )
        verdict = rate_verdict(config, 100, 9.9, send_span=1.0 + 5e-8)
        self.assertTrue(verdict.passed)
        self.assertFalse(verdict.floor_failed)
        verdict = rate_verdict(config, 100, 9.9, send_span=1.001)
        self.assertFalse(verdict.passed)
        self.assertTrue(verdict.floor_failed)

    def test_exactly_at_the_floor_passes(self):
        verdict = self._verdict(95, floor=95.0)
        self.assertTrue(verdict.passed)
        self.assertFalse(verdict.floor_failed)


class TestTargetWhenShaped(unittest.TestCase):
    """A ramp or profile is compared with its average target (#451 review)."""

    def test_ramp_uses_the_midpoint(self):
        config = BenchmarkConfig(
            url="http://h/", connections=2, duration=4.0, rate=200.0, rate_ramp=10.0
        )
        verdict = rate_verdict(config, 600, 4.0)
        self.assertAlmostEqual(verdict.target_rps, 105.0)

    def test_traffic_profile_is_integrated(self):
        from pywrkr.traffic_profiles import parse_traffic_profile

        config = BenchmarkConfig(
            url="http://h/",
            connections=2,
            duration=4.0,
            rate=100.0,
            traffic_profile=parse_traffic_profile("sine:cycles=2,min=0.2"),
        )
        verdict = rate_verdict(config, 400, 4.0)
        # The sine's mean sits between min and peak, not at the peak.
        self.assertGreater(verdict.target_rps, 20.0)
        self.assertLess(verdict.target_rps, 100.0)

    def test_ramp_run_on_target_is_not_a_shortfall(self):
        config = BenchmarkConfig(
            url="http://h/", connections=2, duration=4.0, rate=200.0, rate_ramp=10.0
        )
        # 36.3 rps observed for a ramp 200 -> 10 over 4 s, average 105? No: the
        # limiter ramps *down*, so a run that holds 105 average has met it.
        verdict = rate_verdict(config, 420, 4.0)
        self.assertAlmostEqual(verdict.target_rps, 105.0)
        self.assertAlmostEqual(verdict.achieved_rps, 105.0)
        self.assertTrue(verdict.passed)


class TestResultsDict(unittest.TestCase):
    def _results(self, total, duration, **kw):
        config = BenchmarkConfig(url="http://h/", connections=4, duration=duration, **kw)
        return build_results_dict(_stats(total), duration, 4, config)

    def test_records_the_verdict(self):
        results = self._results(50, 1.0, rate=100.0)
        self.assertEqual(results["target_rps"], 100.0)
        self.assertAlmostEqual(results["rate_achieved"], 50.0)
        verdict = results["rate_verdict"]
        self.assertIs(verdict["passed"], False)
        self.assertAlmostEqual(verdict["shortfall_pct"], 50.0)
        self.assertAlmostEqual(verdict["target_rps"], 100.0)
        self.assertAlmostEqual(verdict["achieved_rps"], 50.0)
        self.assertAlmostEqual(verdict["window_sec"], 1.0)

    def test_records_the_floor(self):
        results = self._results(94, 1.0, rate=100.0, fail_on_rate=95.0)
        verdict = results["rate_verdict"]
        self.assertEqual(verdict["fail_on_rate"], 95.0)
        self.assertTrue(verdict["floor_failed"])
        self.assertFalse(verdict["passed"])
        self.assertAlmostEqual(verdict["shortfall_pct"], 6.0)
        self.assertEqual(results["config"]["fail_on_rate"], 95.0)

    def test_no_rate_means_no_rate_fields(self):
        results = self._results(100, 1.0)
        for key in ("target_rps", "rate_achieved", "rate_verdict"):
            self.assertNotIn(key, results)

    def test_serialisable(self):
        json.dumps(self._results(50, 1.0, rate=100.0, fail_on_rate=95.0))


class TestConsole(unittest.TestCase):
    def _print(self, total, **kw):
        config = BenchmarkConfig(url="http://h/", connections=4, duration=2.0, **kw)
        out = io.StringIO()
        print_results(_stats(total), 2.0, 4, 0.0, config, file=out)
        return out.getvalue()

    def test_prints_actual_against_target(self):
        text = self._print(100, rate=50.0)
        self.assertIn("Target RPS:", text)
        self.assertIn("Actual RPS:", text)

    def test_warns_below_the_tolerance_and_names_the_numbers(self):
        text = self._print(20, rate=100.0)  # 10 rps against 100
        self.assertIn("WARNING", text)
        self.assertIn("10.00 rps of the 100.00 target", text)
        self.assertIn("90% of the requested load was not sent", text)

    def test_warns_when_the_floor_is_breached_above_the_tolerance(self):
        """A failed floor must never be silent (#451 review)."""
        text = self._print(93, rate=100.0, fail_on_rate=95.0)
        self.assertIn("WARNING", text)
        self.assertIn("Raise --connections", text)

    def test_no_warning_when_the_target_is_met(self):
        self.assertNotIn("WARNING", self._print(200, rate=100.0))

    def test_users_mode_suggests_users_not_connections(self):
        config = BenchmarkConfig(url="http://h/", users=10, duration=4.0, rate=50.0)
        out = io.StringIO()
        print_results(_stats(40), 4.0, 10, 0.0, config, file=out)
        text = out.getvalue()
        self.assertIn("--users", text)
        self.assertNotIn("Raise --connections", text)

    def test_actual_rps_uses_the_send_window(self):
        """100 requests in -d 1 is on target, even if draining took longer."""
        config = BenchmarkConfig(url="http://h/", connections=40, duration=1.0, rate=100.0)
        out = io.StringIO()
        print_results(_stats(100), 1.29, 40, 0.0, config, file=out)
        text = out.getvalue()
        self.assertIn("Actual RPS:        100.00", text)
        self.assertIn("Rate Window:", text)
        self.assertNotIn("WARNING", text)

    def test_request_count_run_uses_the_send_span(self):
        stats = _stats(100)
        stats.rate_span = 1.0
        config = BenchmarkConfig(
            url="http://h/", connections=40, duration=None, num_requests=100, rate=100.0
        )
        out = io.StringIO()
        print_results(stats, 1.3, 40, 0.0, config, file=out)
        self.assertIn("Actual RPS:        100.00", out.getvalue())
        self.assertNotIn("WARNING: achieved", out.getvalue())

    def test_shaped_run_names_the_average_target(self):
        config = BenchmarkConfig(
            url="http://h/", connections=2, duration=4.0, rate=200.0, rate_ramp=10.0
        )
        out = io.StringIO()
        print_results(_stats(100), 4.0, 2, 0.0, config, file=out)
        self.assertIn("average target", out.getvalue())


class TestHtmlRow(unittest.TestCase):
    def test_actual_rps_row_is_rendered(self):
        from pywrkr.reporting import generate_gatling_html_report

        config = BenchmarkConfig(url="http://h/", connections=2, duration=2.0, rate=100.0)
        html = generate_gatling_html_report(_stats(80), 2.0, 2, config)
        self.assertIn("Actual RPS", html)
        self.assertIn("40.00", html)  # 80 requests over the send window of 2 s


class TestFailOnRateGate(unittest.IsolatedAsyncioTestCase):
    async def _run(self, *, rate, fail_on_rate, slow_s, **config_kw):
        import asyncio

        from aiohttp import web
        from aiohttp.test_utils import TestServer

        from pywrkr.workers import run_benchmark

        async def handler(request):
            if slow_s:
                await asyncio.sleep(slow_s)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                connections=1,
                duration=1.0,
                rate=rate,
                fail_on_rate=fail_on_rate,
                _quiet=True,
                **config_kw,
            )
            return await run_benchmark(config)

    async def test_below_the_floor_fails(self):
        _, code = await self._run(rate=200.0, fail_on_rate=95, slow_s=0.05)
        self.assertEqual(code, 1)

    async def test_meeting_the_floor_passes(self):
        _, code = await self._run(rate=20.0, fail_on_rate=50, slow_s=None)
        self.assertEqual(code, 0)

    async def test_off_by_default(self):
        _, code = await self._run(rate=200.0, fail_on_rate=None, slow_s=0.05)
        self.assertEqual(code, 0)

    async def test_a_threshold_breach_still_outranks_the_floor(self):
        from pywrkr.reporting import parse_threshold

        _, code = await self._run(
            rate=200.0,
            fail_on_rate=95,
            slow_s=0.05,
            thresholds=[parse_threshold("p50 < 1ms")],
        )
        self.assertEqual(code, 2)


class TestFlagValidation(unittest.TestCase):
    def _parse(self, argv):
        from pywrkr.main import _build_parser, _parse_and_validate_args

        parser = _build_parser()
        args = parser.parse_args(argv)
        return _parse_and_validate_args(parser, args)

    def test_requires_rate(self):
        with self.assertRaises(SystemExit) as ctx:
            self._parse(["http://h/", "--fail-on-rate", "95"])
        self.assertEqual(ctx.exception.code, 64)

    def test_rejects_out_of_range(self):
        for value in ("0", "-1", "101"):
            with self.assertRaises(SystemExit) as ctx:
                self._parse(["http://h/", "--rate", "10", "--fail-on-rate", value])
            self.assertEqual(ctx.exception.code, 64, value)

    def test_accepts_a_percentage_with_rate(self):
        config, _ = self._parse(["http://h/", "--rate", "10", "--fail-on-rate", "90"])
        self.assertEqual(config.fail_on_rate, 90.0)


class TestDistributedRoundTrip(unittest.TestCase):
    """The floor must survive the wire, or a worker silently drops it."""

    def test_serialize_deserialize_keeps_the_floor(self):
        from pywrkr.distributed import _deserialize_config, _serialize_config

        config = BenchmarkConfig(
            url="http://h/", connections=1, duration=1.0, rate=100.0, fail_on_rate=95.0
        )
        payload = json.loads(json.dumps(_serialize_config(config)))
        self.assertEqual(payload["fail_on_rate"], 95.0)
        self.assertEqual(_deserialize_config(payload).fail_on_rate, 95.0)


class TestDistributedFloor(unittest.IsolatedAsyncioTestCase):
    """The master must apply the floor to the merged cluster stats (#451 review)."""

    async def _run(self, *, rate, fail_on_rate, slow_s, **config_kw):
        import asyncio
        import socket

        from aiohttp import web
        from aiohttp.test_utils import TestServer

        from pywrkr.distributed import run_master, run_worker_node

        async def handler(request):
            if slow_s:
                await asyncio.sleep(slow_s)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            url = f"http://127.0.0.1:{server.port}/"
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            config = BenchmarkConfig(
                url=url,
                connections=1,
                duration=2.0,
                rate=rate,
                fail_on_rate=fail_on_rate,
                _quiet=True,
                **config_kw,
            )
            ready = asyncio.Event()
            master = asyncio.create_task(run_master(config, "127.0.0.1", port, 1, ready=ready))
            await asyncio.wait_for(ready.wait(), timeout=10)
            worker = asyncio.create_task(run_worker_node("127.0.0.1", port))
            outcome = await asyncio.wait_for(master, timeout=60)
            await asyncio.wait_for(worker, timeout=20)
        self.assertIsNotNone(outcome)
        return outcome

    async def test_below_the_floor_fails_the_master(self):
        # 50 ms per request on one connection caps this at ~20 rps against 100.
        _, code = await self._run(rate=100.0, fail_on_rate=95, slow_s=0.05)
        self.assertEqual(code, 1)

    async def test_meeting_the_floor_passes_the_master(self):
        _, code = await self._run(rate=20.0, fail_on_rate=50, slow_s=None)
        self.assertEqual(code, 0)

    async def test_a_threshold_breach_still_outranks_the_floor(self):
        from pywrkr.reporting import parse_threshold

        # Both gates fail: p50 of a 50 ms endpoint is far over 1 ms, and the
        # rate is far under target. The threshold's 2 wins over the floor's 1.
        _, code = await self._run(
            rate=100.0,
            fail_on_rate=95,
            slow_s=0.05,
            thresholds=[parse_threshold("p50 < 1ms")],
        )
        self.assertEqual(code, 2)


def _profile(spec):
    from pywrkr.traffic_profiles import parse_traffic_profile

    return parse_traffic_profile(spec)


class TestAverageTargetIsExact(unittest.TestCase):
    """The intended average is exact enough to judge a run against (#451 review).

    64 samples lined up with the period of a spike or square profile, so the
    default spike at --rate 100 (really 116 on average) gave 140 at -d 80 and
    20 at -d 320.
    """

    def _target(self, spec, duration, rate=100.0, **kw):
        config = BenchmarkConfig(
            url="http://h/",
            connections=1,
            duration=duration,
            rate=rate,
            traffic_profile=_profile(spec) if spec else None,
            **kw,
        )
        return rate_verdict(config, 1, duration).target_rps

    def test_default_spike_is_116_whatever_the_duration(self):
        # 2 s at 5x and 8 s at 0.2x in every 10 s: (2*500 + 8*20) / 10.
        for duration in (80.0, 320.0, 10.0, 33.0):
            with self.subTest(duration=duration):
                expected = (
                    # whole periods, then the part of the last one
                    (int(duration // 10) * 1160 + _spike_part(duration % 10)) / duration
                )
                self.assertAlmostEqual(self._target("spike", duration), expected, places=6)
        self.assertAlmostEqual(self._target("spike", 80.0), 116.0, places=6)
        self.assertAlmostEqual(self._target("spike", 320.0), 116.0, places=6)

    def test_spike_with_a_short_interval(self):
        self.assertAlmostEqual(self._target("spike:interval=1,spike_dur=0.2", 8.0), 116.0, places=6)

    def test_square(self):
        # Half the time at 100, half at 20 (default low=0.2).
        self.assertAlmostEqual(self._target("square", 40.0), 60.0, places=6)
        self.assertAlmostEqual(self._target("square:cycles=2.5,low=0", 40.0), 60.0, places=6)

    def test_sawtooth(self):
        # min 10 %: mean factor 0.55 over whole cycles.
        self.assertAlmostEqual(self._target("sawtooth", 30.0), 55.0, places=2)

    def test_sine(self):
        # min 20 % over whole cycles: the mean is the midpoint, 60 %.
        self.assertAlmostEqual(self._target("sine:cycles=2,min=0.2", 8.0), 60.0, places=2)

    def test_step(self):
        self.assertAlmostEqual(self._target("step:10,20,60", 9.0), 30.0, places=2)

    def test_csv(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.csv")
            with open(path, "w") as f:
                f.write("time,rate\n0,100\n10,300\n")
            # Linear from 100 to 300 over the run, then held: mean 200.
            self.assertAlmostEqual(self._target(f"csv:{path}", 10.0), 200.0, places=2)

    def test_ramp(self):
        self.assertAlmostEqual(self._target(None, 10.0, rate_ramp=300.0), 200.0, places=6)

    def test_flat(self):
        self.assertAlmostEqual(self._target(None, 10.0), 100.0, places=6)


def _spike_part(rem):
    """Mean-rate numerator for the last, partial 10 s period of the default spike."""
    return min(rem, 2.0) * 500 + (rem - min(rem, 2.0)) * 20


class TestAbsoluteProfilesInACluster(unittest.TestCase):
    """Every node runs an absolute profile's full levels (#451 review)."""

    def _target(self, spec, nodes, tmp=None):
        config = BenchmarkConfig(
            url="http://h/",
            connections=1,
            duration=4.0,
            rate=100.0,
            traffic_profile=_profile(spec),
            rate_nodes=nodes,
        )
        return rate_verdict(config, 1, 4.0).target_rps

    def test_step_levels_add_up_over_the_nodes(self):
        self.assertAlmostEqual(self._target("step:40,40", 1), 40.0, places=6)
        self.assertAlmostEqual(self._target("step:40,40", 2), 80.0, places=6)

    def test_a_multiplier_profile_is_not_multiplied(self):
        # The base rate is already split between the nodes.
        self.assertAlmostEqual(self._target("square", 1), 60.0, places=6)
        self.assertAlmostEqual(self._target("square", 2), 60.0, places=6)

    def test_csv_of_absolute_rates_is_multiplied_a_multiplier_csv_is_not(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            absolute = os.path.join(tmp, "abs.csv")
            with open(absolute, "w") as f:
                f.write("time,rate\n0,50\n4,50\n")
            factor = os.path.join(tmp, "mul.csv")
            with open(factor, "w") as f:
                f.write("time,multiplier\n0,0.5\n4,0.5\n")
            self.assertAlmostEqual(self._target(f"csv:{absolute}", 3), 150.0, places=6)
            self.assertAlmostEqual(self._target(f"csv:{factor}", 3), 50.0, places=6)

    def test_absolute_flag(self):
        self.assertTrue(_profile("step:1,2").absolute)
        for spec in ("sine", "sawtooth", "square", "spike", "business-hours"):
            self.assertFalse(_profile(spec).absolute, spec)


class TestInterruptedRunIsNotJudged(unittest.TestCase):
    """A run a signal cut short carries a partial load (#451 review)."""

    def _config(self):
        return BenchmarkConfig(
            url="http://h/", connections=10, duration=20.0, rate=100.0, fail_on_rate=95.0
        )

    def test_console_has_no_warning(self):
        out = io.StringIO()
        print_results(_stats(40), 3.0, 10, 0.0, self._config(), file=out, interrupted=True)
        text = out.getvalue()
        self.assertIn("Interrupted:", text)
        self.assertNotIn("WARNING", text)
        self.assertNotIn("not sent", text)

    def test_the_same_run_not_interrupted_does_warn(self):
        out = io.StringIO()
        print_results(_stats(40), 3.0, 10, 0.0, self._config(), file=out)
        self.assertIn("WARNING", out.getvalue())

    def test_json_has_no_verdict(self):
        results = build_results_dict(_stats(40), 3.0, 10, self._config(), interrupted=True)
        self.assertTrue(results["interrupted"])
        self.assertNotIn("rate_verdict", results)
        self.assertNotIn("rate_shortfall_pct", results)
        self.assertNotIn("rate_achieved", results)


class TestInterruptedRunDoesNotFail(unittest.IsolatedAsyncioTestCase):
    """Neither the single-node gate nor the master logs a floor breach on an interrupt."""

    async def test_single_node_logs_no_floor_breach(self):
        import asyncio

        from aiohttp import web
        from aiohttp.test_utils import TestServer

        from pywrkr.config import Interrupt
        from pywrkr.workers import run_benchmark

        async def handler(request):
            await asyncio.sleep(0.05)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                connections=1,
                duration=30.0,
                rate=100.0,
                fail_on_rate=95.0,
                _quiet=True,
            )
            interrupt = Interrupt()
            task = asyncio.create_task(run_benchmark(config, interrupt=interrupt))
            await asyncio.sleep(1.0)
            interrupt.interrupted.set()
            with self.assertNoLogs("pywrkr.workers", level="ERROR"):
                _, code = await asyncio.wait_for(task, timeout=30)
        self.assertEqual(code, 130)

    async def test_master_logs_no_floor_breach(self):
        import asyncio
        import tempfile

        from pywrkr.distributed import run_master
        from tests.test_distributed import _free_port, _recv_msg, _result_msg, _send_msg

        with tempfile.TemporaryDirectory() as tmp:
            out_json = f"{tmp}/m.json"
            port = _free_port()
            ready = asyncio.Event()
            config = BenchmarkConfig(
                url="http://127.0.0.1:9/",
                duration=30,
                rate=100.0,
                fail_on_rate=95.0,
                json_output=out_json,
            )
            task = asyncio.create_task(run_master(config, "127.0.0.1", port, 1, ready=ready))
            await asyncio.wait_for(ready.wait(), timeout=10)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            await _recv_msg(reader)
            await _send_msg(writer, _result_msg(40, interrupted=True))
            with (
                unittest.mock.patch("sys.stdout", new_callable=io.StringIO),
                self.assertNoLogs("pywrkr.distributed", level="ERROR"),
            ):
                _, code = await asyncio.wait_for(task, timeout=15)
            writer.close()
            with open(out_json) as f:
                data = json.load(f)
        self.assertEqual(code, 130)
        self.assertTrue(data["interrupted"])
        self.assertNotIn("rate_verdict", data)


class TestSendSpan(unittest.IsolatedAsyncioTestCase):
    """A -n run is measured over the limiter's send span (#451 review)."""

    async def test_span_is_n_over_rate(self):
        import asyncio

        from pywrkr.traffic_profiles import RateLimiter

        limiter = RateLimiter(rate=200.0)
        self.assertIsNone(limiter.send_span())
        # Booked together, so a busy machine cannot stretch the schedule.
        await asyncio.gather(*(limiter.acquire() for _ in range(21)))
        # 21 slots 5 ms apart: the last starts at 100 ms, the span ends one
        # interval after it.
        self.assertAlmostEqual(limiter.send_span(), 0.105, delta=0.003)

    async def test_a_single_slot_spans_one_interval(self):
        from pywrkr.traffic_profiles import RateLimiter

        limiter = RateLimiter(rate=100.0)
        await limiter.acquire()
        self.assertAlmostEqual(limiter.send_span(), 0.01)

    async def _run(self, url_query, *, connections, rate, n, floor=90):
        import asyncio

        from aiohttp import web
        from aiohttp.test_utils import TestServer

        from pywrkr.workers import run_benchmark

        async def handler(request):
            await asyncio.sleep(int(request.query.get("ms", "0")) / 1000)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/{url_query}",
                connections=connections,
                duration=None,
                num_requests=n,
                rate=rate,
                fail_on_rate=floor,
                _quiet=True,
            )
            return await run_benchmark(config)

    async def test_a_drain_after_the_last_send_is_not_a_shortfall(self):
        # 300 ms per request: every request is sent on schedule but the last
        # response lands 0.3 s after the last send. One connection per request
        # books every slot at the start, so a busy machine cannot cause a miss.
        stats, code = await self._run("?ms=300", connections=60, rate=100.0, n=60)
        self.assertEqual(stats.total_requests, 60)
        self.assertEqual(code, 0)
        self.assertIsNotNone(stats.rate_span)
        self.assertAlmostEqual(stats.rate_span, 0.6, delta=0.2)

    async def test_a_run_on_target_meets_a_floor_of_100(self):
        # The real span of a limiter whose slots were all booked at the start; a
        # live run could miss a floor of 100 on a busy machine.
        import asyncio

        from pywrkr.traffic_profiles import RateLimiter

        limiter = RateLimiter(rate=100.0)
        await asyncio.gather(*(limiter.acquire() for _ in range(20)))
        config = BenchmarkConfig(
            url="http://h/",
            connections=20,
            duration=None,
            num_requests=20,
            rate=100.0,
            fail_on_rate=100.0,
        )
        verdict = rate_verdict(config, 20, 1.0, send_span=limiter.send_span())
        self.assertFalse(verdict.floor_failed, verdict)

    async def test_a_real_miss_is_still_reported(self):
        # One connection and 50 ms per request cannot reach 100 rps.
        stats, code = await self._run("?ms=50", connections=1, rate=100.0, n=20)
        self.assertEqual(stats.total_requests, 20)
        self.assertEqual(code, 1)


class TestRateSpanOnTheWire(unittest.TestCase):
    def test_round_trip(self):
        from pywrkr.distributed import _deserialize_stats, _serialize_stats

        stats = WorkerStats()
        stats.rate_span = 1.25
        payload = json.loads(json.dumps(_serialize_stats(stats)))
        self.assertEqual(_deserialize_stats(payload).rate_span, 1.25)

    def test_absent_means_unknown(self):
        from pywrkr.distributed import _deserialize_stats, _serialize_stats

        payload = json.loads(json.dumps(_serialize_stats(WorkerStats())))
        payload.pop("rate_span")
        self.assertIsNone(_deserialize_stats(payload).rate_span)

    def test_validated_like_the_other_numbers(self):
        from pywrkr.distributed import _deserialize_stats, _serialize_stats

        for bad in ("1.0", True, float("inf"), -1.0, 0, [1.0]):
            with self.subTest(bad=bad):
                payload = json.loads(json.dumps(_serialize_stats(WorkerStats())))
                payload["rate_span"] = bad
                with self.assertRaises(ValueError):
                    _deserialize_stats(payload)

    def test_merge_takes_the_longest_and_needs_every_node(self):
        from pywrkr.config import merge_stats

        def with_span(span):
            ws = WorkerStats()
            ws.total_requests = 5
            ws.rate_span = span
            return ws

        self.assertEqual(merge_stats([with_span(1.0), with_span(1.5)]).rate_span, 1.5)
        # An older worker sends none: the cluster's span is unknown, so the
        # master gives no -n verdict rather than a wrong one.
        self.assertIsNone(merge_stats([with_span(1.0), with_span(None)]).rate_span)

    def test_an_empty_shard_contributes_no_time(self):
        from pywrkr.config import merge_stats

        busy = WorkerStats()
        busy.total_requests = 1
        busy.rate_span = 0.02
        self.assertEqual(merge_stats([busy, WorkerStats()]).rate_span, 0.02)

    def test_no_verdict_for_n_when_a_node_is_too_old(self):
        from pywrkr.config import merge_stats

        old = WorkerStats()
        new = WorkerStats()
        old.total_requests = new.total_requests = 5
        new.rate_span = 1.0
        merged = merge_stats([new, old])
        config = BenchmarkConfig(
            url="http://h/", connections=1, duration=None, num_requests=10, rate=100.0
        )
        self.assertIsNone(rate_verdict(config, 10, 5.0, send_span=merged.rate_span))


class TestShapedAdvice(unittest.TestCase):
    def _text(self, **kw):
        config = BenchmarkConfig(url="http://h/", connections=4, duration=4.0, rate=100.0, **kw)
        out = io.StringIO()
        print_results(_stats(100), 4.0, 4, 0.0, config, file=out)
        return out.getvalue()

    def test_ramp_gets_the_flat_advice(self):
        text = self._text(rate_ramp=400.0)
        self.assertIn("Raise --connections (or lower --rate)", text)
        self.assertNotIn("fewer --connections", text)

    def test_profile_gets_the_flat_advice(self):
        text = self._text(traffic_profile=_profile("step:200,200"))
        self.assertIn("Raise --connections (or lower --rate)", text)
        self.assertNotIn("fewer --connections", text)

    def test_flat_rate_still_suggests_more_connections(self):
        config = BenchmarkConfig(url="http://h/", connections=4, duration=4.0, rate=400.0)
        out = io.StringIO()
        print_results(_stats(100), 4.0, 4, 0.0, config, file=out)
        self.assertIn("Raise --connections", out.getvalue())


class TestClusterShapedTargets(unittest.IsolatedAsyncioTestCase):
    """Two real workers: the master judges the cluster against the shaped target."""

    async def _cluster(self, *, slow_s=0.0, **config_kw):
        import asyncio
        import tempfile

        from aiohttp import web
        from aiohttp.test_utils import TestServer

        from pywrkr.distributed import run_master, run_worker_node

        async def handler(request):
            if slow_s:
                await asyncio.sleep(slow_s)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        with tempfile.TemporaryDirectory() as tmp:
            out_json = f"{tmp}/m.json"
            async with TestServer(app) as server:
                port = _free_port()
                config = BenchmarkConfig(
                    url=f"http://127.0.0.1:{server.port}/",
                    json_output=out_json,
                    _quiet=True,
                    **config_kw,
                )
                ready = asyncio.Event()
                master = asyncio.create_task(run_master(config, "127.0.0.1", port, 2, ready=ready))
                await asyncio.wait_for(ready.wait(), timeout=10)
                workers = [
                    asyncio.create_task(run_worker_node("127.0.0.1", port)) for _ in range(2)
                ]
                with unittest.mock.patch("sys.stdout", new_callable=io.StringIO):
                    _, code = await asyncio.wait_for(master, timeout=60)
                await asyncio.wait_for(asyncio.gather(*workers), timeout=20)
            with open(out_json) as f:
                return code, json.load(f)

    async def test_a_sine_profile_on_target_passes(self):
        # Two workers at a sine averaging 60 rps each side of 100: on target.
        code, data = await self._cluster(
            connections=4,
            duration=4.0,
            rate=100.0,
            traffic_profile=_profile("sine:cycles=2,min=0.2"),
            fail_on_rate=70.0,
        )
        verdict = data["rate_verdict"]
        self.assertAlmostEqual(verdict["target_rps"], 60.0, delta=0.5)
        self.assertFalse(verdict["floor_failed"], verdict)
        self.assertEqual(code, 0)
        self.assertEqual(data["traffic_profile"], _profile("sine:cycles=2,min=0.2").describe())

    async def test_a_step_profile_is_scaled_by_the_workers_that_ran(self):
        # step:40,40 runs 40 rps on each worker: 80 for the cluster.
        code, data = await self._cluster(
            connections=8,
            duration=4.0,
            rate=100.0,
            traffic_profile=_profile("step:40,40"),
            fail_on_rate=70.0,
        )
        self.assertAlmostEqual(data["rate_verdict"]["target_rps"], 80.0, delta=0.01)
        self.assertEqual(code, 0, data["rate_verdict"])

    async def test_a_step_profile_that_falls_short_of_the_scaled_target_fails(self):
        # Four connections per worker at 200 ms cap each at 20 rps: 40 for the
        # cluster. That is on target for an unscaled 40 (exit 0, the bug) but
        # half of the real 80.
        code, data = await self._cluster(
            connections=4,
            duration=4.0,
            slow_s=0.2,
            rate=100.0,
            traffic_profile=_profile("step:40,40"),
            fail_on_rate=90.0,
        )
        self.assertAlmostEqual(data["rate_verdict"]["target_rps"], 80.0, delta=0.01)
        self.assertEqual(code, 1)

    async def test_a_ramp_is_judged_against_its_midpoint(self):
        # 100 -> 20 over the run: 60 on average. Dropping rate_ramp from the
        # master's report would judge 100 and fail the 70 % floor.
        code, data = await self._cluster(
            connections=4,
            duration=4.0,
            rate=100.0,
            rate_ramp=20.0,
            fail_on_rate=70.0,
        )
        self.assertAlmostEqual(data["rate_verdict"]["target_rps"], 60.0, delta=0.01)
        self.assertEqual(code, 0, data["rate_verdict"])

    async def test_singleton_shard_keeps_the_rate_floor(self):
        for delay, expected in [(0.2, 1), (0, 0)]:
            with self.subTest(delay=delay):
                code, data = await self._cluster(
                    connections=1,
                    duration=None,
                    num_requests=3,
                    rate=100,
                    fail_on_rate=95,
                    slow_s=delay,
                )
                self.assertIn("rate_verdict", data)
                self.assertEqual(data["rate_verdict"]["floor_failed"], bool(expected))
                self.assertEqual(code, expected)

    async def test_a_request_count_run_uses_the_merged_send_span(self):
        code, data = await self._cluster(
            connections=20,
            duration=None,
            num_requests=40,
            slow_s=0.2,
            rate=100.0,
            fail_on_rate=90.0,
        )
        verdict = data["rate_verdict"]
        self.assertAlmostEqual(verdict["window_sec"], 0.4, delta=0.2)
        self.assertEqual(code, 0, verdict)


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
