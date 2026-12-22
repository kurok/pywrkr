import asyncio
import threading
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.streaming import StreamingExporter
from pywrkr.workers import run_benchmark, run_user_simulation


class TestExporterCancellation(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_stops_sampling_and_sending_including_ramp_up(self):
        for mode in ("fixed", "users", "ramp"):
            with self.subTest(mode=mode):
                started = asyncio.Event()
                snapshots = []

                async def reply(request):
                    started.set()
                    return web.Response(text="ok")

                app = web.Application()
                app.router.add_get("/", reply)
                async with TestServer(app) as server:
                    config = BenchmarkConfig(
                        url=str(server.make_url("/")),
                        connections=1,
                        duration=10,
                        export_interval=0.03,
                        rate=1,
                        _quiet=True,
                    )
                    run = run_benchmark
                    if mode != "fixed":
                        config.users = 2 if mode == "ramp" else 1
                        config.ramp_up = 8 if mode == "ramp" else 0
                        run = run_user_simulation
                    with patch("pywrkr.streaming.MIN_EXPORT_INTERVAL", 0.03):
                        task = asyncio.create_task(
                            run(config, on_snapshot=snapshots.append, install_signal_handlers=False)
                        )
                        await asyncio.wait_for(started.wait(), 2)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    after_cancel = len(snapshots)
                    await asyncio.sleep(0.1)
                    live = [
                        task.get_coro().__qualname__
                        for task in asyncio.all_tasks()
                        if task.get_coro().__qualname__.startswith("StreamingExporter.")
                    ]
                    self.assertEqual((len(snapshots) - after_cancel, live), (0, []))

    async def test_cancellation_during_the_final_drain_stops_the_exporter(self):
        # The run is over and the exporter flushes to a slow receiver. The
        # cancellation interrupts that flush, so nothing else would stop it.
        flushing = threading.Event()
        release = threading.Event()

        def slow_sink(snapshot):
            flushing.set()
            release.wait(5)
            return True

        exporter = StreamingExporter(
            BenchmarkConfig(url="http://localhost/"),
            [WorkerStats()],
            interval=60,
            sinks=[slow_sink],
        )
        await exporter.start()
        exporter_tasks = list(exporter._tasks)

        async def parent():
            try:
                await exporter.aclose()
            finally:
                await exporter.abort()

        task = asyncio.create_task(parent())
        try:
            await asyncio.to_thread(flushing.wait, 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(all(t.done() for t in exporter_tasks))
            # A second call has nothing to do.
            await exporter.abort()
        finally:
            release.set()
