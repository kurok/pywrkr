"""Run-owned tasks must finish before the shared backend closes."""

import asyncio
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

from pywrkr.config import BenchmarkConfig
from pywrkr.streaming import StreamingExporter
from pywrkr.workers import run_benchmark, run_user_simulation


class _BlockedBackend:
    transport_errors = (OSError,)

    def __init__(self):
        self.in_send = asyncio.Event()
        self.workers = set()
        self.before_run = asyncio.all_tasks()
        self.pending_at_close = []

    @asynccontextmanager
    async def create_session(self, stats, isolate_cookies=True):
        yield self

    async def send(self, *args, **kwargs):
        self.workers.add(asyncio.current_task())
        if len(self.workers) == 2:
            self.in_send.set()
        await asyncio.Event().wait()

    async def aclose(self):
        # Include progress, deadline and interrupt tasks as well as workers.
        pending = asyncio.all_tasks() - self.before_run - {asyncio.current_task()}
        self.pending_at_close.append(pending)


class TestWorkerCancellation(unittest.IsolatedAsyncioTestCase):
    def _start_run(self, run, backend, *, on_snapshot=None):
        config = BenchmarkConfig(
            url="http://localhost/",
            connections=2,
            users=2,
            duration=60,
            _quiet=True,
            export_interval=60,
        )
        self.enterContext(patch("pywrkr.workers.create_backend", return_value=backend))
        return asyncio.create_task(
            run(config, on_snapshot=on_snapshot, install_signal_handlers=False)
        )

    async def test_run_benchmark_cancellation_cancels_in_flight_workers(self):
        for run in (run_benchmark, run_user_simulation):
            with self.subTest(run=run.__name__):
                backend = _BlockedBackend()
                task = self._start_run(run, backend)
                async with asyncio.timeout(2):
                    await backend.in_send.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(backend.pending_at_close, [set()])

    async def test_cancellation_during_backend_close_aborts_exporter(self):
        closing = asyncio.Event()

        class SlowClose(_BlockedBackend):
            async def aclose(self):
                closing.set()
                await asyncio.Event().wait()

        backend = SlowClose()
        task = self._start_run(run_benchmark, backend, on_snapshot=lambda snapshot: None)
        async with asyncio.timeout(2):
            await backend.in_send.wait()
            # Let _await_workers finish and reach normal backend teardown.
            for worker in backend.workers:
                worker.cancel()
            await closing.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(asyncio.all_tasks() - backend.before_run, set())

    async def test_run_benchmark_streaming_start_failure_cleans_up(self):
        for run in (run_benchmark, run_user_simulation):
            for cancel in (False, True):
                with self.subTest(run=run.__name__, cancel=cancel):
                    await self._check_start_failure(run, cancel)

    async def _check_start_failure(self, run, cancel):
        backend = _BlockedBackend()
        started = asyncio.Event()
        failure = RuntimeError("exporter startup failed")
        real_start = StreamingExporter.start

        async def start(exporter):
            await real_start(exporter)
            if run is run_benchmark:
                await backend.in_send.wait()
            started.set()
            if cancel:
                await asyncio.Event().wait()
            raise failure

        with patch.object(StreamingExporter, "start", start):
            task = self._start_run(run, backend, on_snapshot=lambda snapshot: None)
            async with asyncio.timeout(2):
                await started.wait()
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    with self.assertRaises(RuntimeError) as caught:
                        await task
                    self.assertIs(caught.exception, failure)
        self.assertEqual(backend.pending_at_close, [set()])
        self.assertEqual(asyncio.all_tasks() - backend.before_run, set())
