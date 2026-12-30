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
        task = asyncio.create_task(
            run(config, on_snapshot=on_snapshot, install_signal_handlers=False)
        )
        # The runner may wait for a separate cleanup task during backend close.
        backend.before_run.add(task)
        return task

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

    async def test_caller_cancellation_while_joining_side_tasks_is_not_lost(self):
        for target in ("_relay_interrupt", "_stop_at_deadline", "Event.wait", "_wait_stop"):
            with self.subTest(target=target):
                async with asyncio.timeout(2):
                    backend = _BlockedBackend()
                    # Without streaming, the only Event.wait tasks are the stop/force pair.
                    snapshots = []
                    task = self._start_run(
                        run_benchmark,
                        backend,
                        on_snapshot=None if target == "Event.wait" else snapshots.append,
                    )
                    await backend.in_send.wait()
                    children = asyncio.all_tasks() - backend.before_run
                    child = next(t for t in children if t.get_coro().__qualname__.endswith(target))
                    if target == "_wait_stop":
                        # Cancel one event-loop turn after progress stops, as the
                        # runner joins the interrupt relay.
                        loop = asyncio.get_running_loop()
                        child.add_done_callback(lambda _: loop.call_soon(task.cancel, "lost"))
                    else:
                        child.add_done_callback(lambda _: task.cancel("lost"))
                    for worker in backend.workers:
                        worker.cancel()
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await task
                    self.assertEqual(caught.exception.args, ("lost",))
                    self.assertEqual(backend.pending_at_close, [set()])
                    self.assertEqual(asyncio.all_tasks() - backend.before_run, set())

    async def test_second_cancellation_during_waiter_cleanup_preserves_the_first(self):
        backend = _BlockedBackend()
        task = self._start_run(run_benchmark, backend)
        async with asyncio.timeout(2):
            await backend.in_send.wait()
            children = asyncio.all_tasks() - backend.before_run
            waiter = next(t for t in children if t.get_coro().__qualname__ == "Event.wait")
            waiter.add_done_callback(lambda _: task.cancel("second"))
            task.cancel("first")
            with self.assertRaises(asyncio.CancelledError) as caught:
                await task
        self.assertEqual(caught.exception.args, ("first",))
        self.assertEqual(backend.pending_at_close, [set()])
        self.assertEqual(asyncio.all_tasks() - backend.before_run, set())

    async def test_cancellation_during_backend_close_aborts_exporter(self):
        closing = asyncio.Event()
        release = asyncio.Event()
        calls = []

        class SlowClose(_BlockedBackend):
            async def aclose(self):
                calls.append("started")
                closing.set()
                await release.wait()
                calls.append("finished")

        real_abort = StreamingExporter.abort

        async def abort(exporter):
            calls.append("abort")
            await real_abort(exporter)

        self.enterContext(patch.object(StreamingExporter, "abort", abort))
        backend = SlowClose()
        task = self._start_run(run_benchmark, backend, on_snapshot=lambda snapshot: None)
        async with asyncio.timeout(2):
            await backend.in_send.wait()
            # Let _await_workers finish and reach normal backend teardown.
            for worker in backend.workers:
                worker.cancel()
            await closing.wait()
            task.cancel()
            # Deliver cancellation before allowing close to finish. Shielding
            # without joining the close task would let abort run first.
            asyncio.get_running_loop().call_soon(release.set)
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(calls, ["started", "finished", "abort"])
        self.assertEqual(asyncio.all_tasks() - backend.before_run, set())

    async def test_repeated_cancellation_waits_for_workers_and_aborts_exporter(self):
        exiting = asyncio.Event()
        release = asyncio.Event()
        exited = set()

        class SlowSessions(_BlockedBackend):
            @asynccontextmanager
            async def create_session(self, stats, isolate_cookies=True):
                try:
                    yield self
                finally:
                    exiting.set()
                    await release.wait()
                    exited.add(asyncio.current_task())

        backend = SlowSessions()
        task = self._start_run(run_benchmark, backend, on_snapshot=lambda snapshot: None)
        async with asyncio.timeout(2):
            await backend.in_send.wait()
            task.cancel("first")
            await exiting.wait()
            task.cancel("second")
            release.set()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await task
        self.assertEqual(caught.exception.args, ("first",))
        self.assertEqual(exited, backend.workers)
        self.assertEqual(backend.pending_at_close, [set()])
        self.assertEqual(asyncio.all_tasks() - backend.before_run, set())

    async def test_cleanup_failure_preserves_exporter_start_error_or_cancellation(self):
        class BrokenClose(_BlockedBackend):
            async def aclose(self):
                await super().aclose()
                raise OSError("private connection details")

        for cancel in (False, True):
            with self.subTest(cancel=cancel), self.assertLogs("pywrkr.workers", "WARNING") as logs:
                await self._check_start_failure(run_benchmark, cancel, BrokenClose())
                self.assertIn("OSError", " ".join(logs.output))
                self.assertNotIn("private connection details", " ".join(logs.output))

    async def test_run_benchmark_streaming_start_failure_cleans_up(self):
        for run in (run_benchmark, run_user_simulation):
            for cancel in (False, True):
                with self.subTest(run=run.__name__, cancel=cancel):
                    await self._check_start_failure(run, cancel, _BlockedBackend())

    async def _check_start_failure(self, run, cancel, backend):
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
