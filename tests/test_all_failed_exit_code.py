"""A run in which every request fails must not exit 0 (#357).

Before this, only --url-file escalated a 100%-error endpoint to exit 1; a single
URL with no threshold reported "Requests/sec" for failed connection attempts and
exited 0, so ``pywrkr <url> && deploy`` went green against a dead target.
"""

from __future__ import annotations

import asyncio
import io
import socket
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.api import EXIT_THRESHOLD_BREACH, Result, ThresholdVerdict
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, WorkerStats
from pywrkr.distributed import run_master, run_worker_node
from pywrkr.reporting import all_requests_failed, parse_threshold, print_results
from pywrkr.workers import run_benchmark, run_user_simulation


def closed_port_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}/"


def result_with(total: int, errors: int, thresholds=()) -> Result:
    return Result(
        _data={"total_requests": total, "total_errors": errors},
        stats=WorkerStats(),
        thresholds=tuple(thresholds),
    )


class TestHelper(unittest.TestCase):
    def test_all_partial_and_empty(self):
        self.assertTrue(all_requests_failed(WorkerStats(total_requests=5, errors=5)))
        self.assertFalse(all_requests_failed(WorkerStats(total_requests=5, errors=4)))
        self.assertFalse(all_requests_failed(WorkerStats(total_requests=0, errors=0)))


class TestResultApi(unittest.TestCase):
    def test_all_failed_exits_one_but_still_passes_thresholds(self):
        r = result_with(5, 5)
        self.assertTrue(r.all_failed)
        self.assertTrue(r.passed)
        self.assertEqual(r.exit_code, 1)

    def test_partial_errors_exit_zero(self):
        r = result_with(5, 4)
        self.assertFalse(r.all_failed)
        self.assertEqual(r.exit_code, 0)

    def test_no_requests_is_not_all_failed(self):
        r = result_with(0, 0)
        self.assertFalse(r.all_failed)
        self.assertEqual(r.exit_code, 0)

    def test_threshold_breach_outranks_all_failed(self):
        r = result_with(5, 5, [ThresholdVerdict("p95 < 1ms", "p95", 0.5, False)])
        self.assertEqual(r.exit_code, EXIT_THRESHOLD_BREACH)


class TestSingleUrlExitCode(unittest.IsolatedAsyncioTestCase):
    async def test_closed_port_without_threshold_exits_one(self):
        config = BenchmarkConfig(
            url=closed_port_url(), num_requests=5, connections=2, duration=None, _quiet=True
        )
        stats, code = await run_benchmark(config)
        self.assertEqual(stats.errors, stats.total_requests)
        self.assertGreater(stats.total_requests, 0)
        self.assertEqual(code, 1)

    async def test_threshold_breach_keeps_exit_two(self):
        config = BenchmarkConfig(
            url=closed_port_url(),
            num_requests=5,
            connections=2,
            duration=None,
            _quiet=True,
            thresholds=[parse_threshold("error_rate < 1")],
        )
        _, code = await run_benchmark(config)
        self.assertEqual(code, 2)

    async def test_baseline_regression_keeps_exit_three(self):
        config = BenchmarkConfig(
            url=closed_port_url(), num_requests=3, connections=1, duration=None, _quiet=True
        )
        with patch("pywrkr.run_lifecycle.run_baseline_gate", return_value=3):
            _, code = await run_benchmark(config)
        self.assertEqual(code, 3)

    async def test_user_simulation_all_errors_exits_one(self):
        config = BenchmarkConfig(
            url=closed_port_url(), users=2, duration=1, connections=2, _quiet=True
        )
        stats, code = await run_user_simulation(config)
        self.assertEqual(stats.errors, stats.total_requests)
        self.assertGreater(stats.total_requests, 0)
        self.assertEqual(code, 1)

    async def test_partial_errors_exit_zero(self):
        calls = [0]

        async def handler(request):
            calls[0] += 1
            return web.Response(status=500 if calls[0] % 2 else 200)

        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                num_requests=6,
                connections=1,
                duration=None,
                _quiet=True,
            )
            stats, code = await run_benchmark(config)
        self.assertEqual(stats.total_requests, 6)
        self.assertEqual(stats.errors, 3)
        self.assertEqual(code, 0)


class TestScenarioAccounting(unittest.IsolatedAsyncioTestCase):
    """errors <= total_requests, and all-failed means nothing succeeded."""

    async def _run(self, steps, status=200):
        calls = [0]

        async def handler(request):
            calls[0] += 1
            return web.Response(status=status(calls[0]) if callable(status) else status)

        app = web.Application()
        app.router.add_get("/ok", handler)
        async with TestServer(app) as server:
            base = f"http://127.0.0.1:{server.port}"
            config = BenchmarkConfig(
                url=base + "/",
                users=1,
                duration=0.6,
                connections=1,
                _quiet=True,
                scenario=Scenario(base_url=base, steps=steps),
            )
            stats, code = await run_user_simulation(config, install_signal_handlers=False)
            return base, stats, code

    async def test_http_ok_with_failed_ws_step_is_not_all_failed(self):
        steps = [
            ScenarioStep(path="/ok", name="login"),
        ]

        # The ws step needs the live port, so build it after the server is up.
        async def handler(request):
            return web.Response(status=200)

        app = web.Application()
        app.router.add_get("/ok", handler)
        async with TestServer(app) as server:
            base = f"http://127.0.0.1:{server.port}"
            ws = f"ws://127.0.0.1:{server.port}/nope"
            steps.append(ScenarioStep(path=ws, ws=ws, name="feed"))
            config = BenchmarkConfig(
                url=base + "/",
                users=1,
                duration=0.6,
                connections=1,
                _quiet=True,
                scenario=Scenario(base_url=base, steps=steps),
            )
            stats, code = await run_user_simulation(config, install_signal_handlers=False)
        self.assertGreater(stats.errors, 0)
        self.assertLessEqual(stats.errors, stats.total_requests)
        self.assertFalse(all_requests_failed(stats))
        self.assertEqual(code, 0)

    async def test_every_iteration_aborting_before_a_request_exits_one(self):
        _, stats, code = await self._run([ScenarioStep(path="/${missing}", name="t")])
        self.assertGreater(stats.total_requests, 0)
        self.assertEqual(stats.errors, stats.total_requests)
        self.assertEqual(code, 1)

    async def test_5xx_then_abort_is_all_failed(self):
        # Step "a" answers 500, step "b" aborts on an unbound variable: neither
        # attempt succeeded, so errors == total_requests and the run exits 1.
        steps = [ScenarioStep(path="/ok", name="a"), ScenarioStep(path="/${missing}", name="b")]
        _, stats, code = await self._run(steps, status=500)
        self.assertGreater(stats.errors, 0)
        self.assertEqual(stats.errors, stats.total_requests)
        self.assertEqual(code, 1)
        buf = io.StringIO()
        print_results(stats, 1.0, 1, 0.0, BenchmarkConfig(url="http://x/", users=1), file=buf)
        self.assertNotIn("Success Rate:      -", buf.getvalue())

    def test_predicate_is_robust_to_errors_above_total(self):
        self.assertTrue(all_requests_failed(WorkerStats(total_requests=3, errors=4)))

    def test_success_rate_is_clamped_at_zero(self):
        buf = io.StringIO()
        config = BenchmarkConfig(url="http://x/", num_requests=3, connections=1)
        print_results(WorkerStats(total_requests=3, errors=4), 1.0, 1, 0.0, config, file=buf)
        self.assertIn("Success Rate:      0.00% (0/3)", buf.getvalue())

    async def test_ws_handshake_failure_is_charged_once(self):
        async def handler(request):
            return web.Response(status=200)

        app = web.Application()
        app.router.add_get("/ok", handler)
        async with TestServer(app) as server:
            base = f"http://127.0.0.1:{server.port}"
            ws = f"ws://127.0.0.1:{server.port}/nope"
            config = BenchmarkConfig(
                url=base + "/",
                users=1,
                duration=0.6,
                connections=1,
                _quiet=True,
                scenario=Scenario(base_url=base, steps=[ScenarioStep(path=ws, ws=ws, name="f")]),
            )
            stats, code = await run_user_simulation(config, install_signal_handlers=False)
        self.assertGreater(stats.total_requests, 0)
        self.assertEqual(stats.errors, stats.total_requests)
        self.assertEqual(code, 1)

    async def test_timeline_agrees_with_total_requests(self):
        steps = [ScenarioStep(path="/ok", name="a"), ScenarioStep(path="/${missing}", name="b")]
        _, stats, _ = await self._run(steps)
        self.assertEqual(sum(c for _, c in stats.rps_timeline), stats.total_requests)


class TestDistributedExitCode(unittest.IsolatedAsyncioTestCase):
    async def test_master_exits_one_when_every_request_failed(self):
        url = closed_port_url()
        config = BenchmarkConfig(url=url, num_requests=4, connections=1, duration=None)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        ready = asyncio.Event()
        master = asyncio.create_task(run_master(config, "127.0.0.1", port, 1, ready=ready))
        await asyncio.wait_for(ready.wait(), timeout=10)
        worker = asyncio.create_task(run_worker_node("127.0.0.1", port))
        outcome = await asyncio.wait_for(master, timeout=30)
        await asyncio.wait_for(worker, timeout=10)
        self.assertIsNotNone(outcome)
        stats, code = outcome
        self.assertGreater(stats.total_requests, 0)
        self.assertEqual(stats.errors, stats.total_requests)
        self.assertEqual(code, 1)


class TestSuccessRateLine(unittest.TestCase):
    def _report(self, stats: WorkerStats) -> str:
        buf = io.StringIO()
        config = BenchmarkConfig(url="http://x/", num_requests=5, connections=1)
        print_results(stats, 1.0, 1, 0.0, config, file=buf)
        return buf.getvalue()

    def test_all_failed(self):
        self.assertIn(
            "Success Rate:      0.00% (0/5)", self._report(WorkerStats(total_requests=5, errors=5))
        )

    def test_partial(self):
        self.assertIn(
            "Success Rate:      80.00% (4/5)", self._report(WorkerStats(total_requests=5, errors=1))
        )


if __name__ == "__main__":
    unittest.main()
