import asyncio
import json
import socket
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr import Config
from pywrkr.distributed import run_master, run_worker_node


class TestClusterSlots(IsolatedAsyncioTestCase):
    async def cluster(self, count, delay=0, **kwargs):
        arrivals = []

        async def handle(request):
            arrivals.append(asyncio.get_running_loop().time())
            if delay:
                await asyncio.sleep(delay)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handle)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "cluster.json"
            async with Server(app) as server:
                config = Config(
                    url=str(server.make_url("/")), connections=1, json_output=str(output), **kwargs
                )
                ready = asyncio.Event()
                master = asyncio.create_task(
                    run_master(config, "127.0.0.1", port, count, ready=ready)
                )
                await asyncio.wait_for(ready.wait(), timeout=5)
                workers = [run_worker_node("127.0.0.1", port) for _ in range(count)]
                result, *_ = await asyncio.wait_for(asyncio.gather(master, *workers), timeout=10)
            return arrivals, result[1], json.loads(output.read_text())

    async def test_one_slot_for_four_workers(self):
        arrivals, code, _ = await self.cluster(4, duration=1, rate=1)
        self.assertEqual(len(arrivals), 1)
        self.assertEqual(code, 0)

    async def test_uneven_budget_uses_five_cluster_intervals(self):
        arrivals, code, report = await self.cluster(
            2, duration=None, num_requests=5, rate=10, fail_on_rate=95
        )
        self.assertEqual(len(arrivals), 5)
        self.assertEqual(report["rate_verdict"]["window_sec"], 0.5)
        self.assertEqual(report["rate_achieved"], 10)
        self.assertEqual(code, 0)
