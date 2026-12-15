"""Regression tests for #433: preserve worker failures across the API boundary."""

import contextlib
import io
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import pywrkr
import pywrkr.workers as workers
from pywrkr.api import build_result


class TestWorkerCrashApi(AioHTTPTestCase):
    async def get_application(self):
        app = web.Application()

        async def ok(request):
            return web.Response(text="ok")

        app.router.add_get("/", ok)
        return app

    def _url(self):
        return f"http://127.0.0.1:{self.server.port}/"

    @staticmethod
    def _crash_requests(count=1):
        execute = workers._execute_request
        remaining = count

        async def crash_once(*args, **kwargs):
            nonlocal remaining
            if remaining:
                remaining -= 1
                raise RuntimeError("injected worker crash")
            return await execute(*args, **kwargs)

        return patch.object(workers, "_execute_request", crash_once)

    async def test_benchmark_worker_crash_is_failure(self):
        config = pywrkr.Config(url=self._url(), connections=4, threads=1, num_requests=200)
        with self._crash_requests(), contextlib.redirect_stdout(io.StringIO()):
            stats, runner_code = await workers.run_benchmark(config)
        with self._crash_requests():
            result = await pywrkr.arun(config)
        self.assertEqual(stats.errors, 0)
        self.assertEqual(result.total_errors, 0)
        self.assertEqual(runner_code, 1)
        self.assertEqual(result.exit_code, runner_code)
        self.assertEqual(result.crashed_workers, 1)

    async def test_user_simulation_worker_crash_is_failure(self):
        config = pywrkr.Config(url=self._url(), users=4, duration=1)
        with self._crash_requests(), contextlib.redirect_stdout(io.StringIO()):
            stats, runner_code = await workers.run_user_simulation(config)
        with self._crash_requests():
            result = await pywrkr.arun(config)
        self.assertEqual(stats.errors, 0)
        self.assertEqual(result.total_errors, 0)
        self.assertEqual(runner_code, 1)
        self.assertEqual(result.exit_code, runner_code)
        self.assertEqual(result.crashed_workers, 1)

    async def test_threshold_breach_beats_worker_crash(self):
        with self._crash_requests():
            result = await pywrkr.arun(
                self._url(),
                connections=4,
                threads=1,
                num_requests=200,
                thresholds=["rps > 1000000000"],
            )
        self.assertEqual(result.exit_code, 2)
        self.assertEqual(result.crashed_workers, 1)

    async def test_clean_run_is_success(self):
        result = await pywrkr.arun(self._url(), connections=4, threads=1, num_requests=200)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.crashed_workers, 0)
        self.assertEqual(result.total_errors, 0)

    async def test_multiple_worker_crashes_counted_separately(self):
        with self._crash_requests(2):
            result = await pywrkr.arun(self._url(), connections=4, threads=1, num_requests=200)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.crashed_workers, 2)
        self.assertEqual(result.total_errors, 0)
        self.assertGreater(result.total_requests, 0)

    async def test_user_simulation_clean_and_threshold_precedence(self):
        clean = await pywrkr.arun(self._url(), users=4, duration=1)
        self.assertEqual(clean.exit_code, 0)
        self.assertEqual(clean.crashed_workers, 0)
        with self._crash_requests():
            failed = await pywrkr.arun(
                self._url(), users=4, duration=1, thresholds=["rps > 1000000000"]
            )
        self.assertEqual(failed.exit_code, 2)
        self.assertEqual(failed.crashed_workers, 1)

    async def test_build_result_without_runner_verdict(self):
        stats = pywrkr.WorkerStats(total_requests=10, crashed_workers=2)
        config = pywrkr.Config(url=self._url(), duration=1)
        result = build_result(stats, config, 1.0)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.crashed_workers, 2)
        self.assertEqual(result.total_errors, 0)
        self.assertEqual(result.to_dict()["crashed_workers"], 2)
