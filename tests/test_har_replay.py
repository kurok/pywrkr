"""A replay preserves the recorded endpoint and inter-request timing."""

import asyncio
import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig, load_scenario
from pywrkr.har_import import HarEntry, HarImportConfig, har_to_scenario
from pywrkr.workers import run_benchmark


def _entries(base_url):
    return [
        HarEntry(
            f"{base_url}/a;color=red?q=1", time_ms=100, started_datetime="2026-05-01T00:00:00Z"
        ),
        HarEntry(f"{base_url}/b", time_ms=100, started_datetime="2026-05-01T00:00:02Z"),
    ]


def test_generated_paths_and_pauses():
    entries = _entries("http://127.0.0.1")

    for config, after_first in [
        (HarImportConfig(), 1.9),
        (HarImportConfig(think_time_multiplier=0.5), 0.95),
        (HarImportConfig(add_think_time=False), None),
    ]:
        scenario = har_to_scenario(entries, config)
        first, second = scenario["steps"]
        assert first["path"] == "/a;color=red?q=1"
        assert first.get("think_time") == after_first
        assert second["path"] == "/b"
        assert "think_time" not in second


class TestHarReplay(unittest.IsolatedAsyncioTestCase):
    async def test_requests_follow_the_recorded_order_and_offset(self):
        seen = []

        async def handler(request):
            seen.append((request.raw_path, time.monotonic()))
            await asyncio.sleep(0.1)
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/{tail:.*}", handler)
        async with TestServer(app) as server:
            base_url = str(server.make_url("/")).rstrip("/")
            generated = har_to_scenario(_entries(base_url), HarImportConfig())
            with TemporaryDirectory() as tmp:
                path = Path(tmp) / "recording.json"
                path.write_text(json.dumps(generated))
                scenario = load_scenario(str(path))
            config = BenchmarkConfig(
                url=base_url,
                scenario=scenario,
                num_requests=2,
                connections=1,
                think_time_jitter=0,
                _quiet=True,
            )
            stats, _ = await run_benchmark(config)
        assert stats.total_requests == 2
        assert [path for path, _ in seen] == ["/a;color=red?q=1", "/b"]
        assert seen[1][1] - seen[0][1] >= 1.95
