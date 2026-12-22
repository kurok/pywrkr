import asyncio
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig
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
