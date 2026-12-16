"""Say what the byte counters measured when the body was compressed (#450).

The HTTP client decodes a gzip/brotli body before the worker counts it, so
``total_bytes`` is the decoded size — but the report labels it "Total Transfer",
which reads as network throughput. Against a compressing origin that overstates
the bytes on the wire by the compression ratio, with nothing in the output to
say so.
"""

from __future__ import annotations

import io
import json
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig, WorkerStats, merge_stats
from pywrkr.reporting import build_results_dict, print_results
from pywrkr.workers import run_benchmark


class TestStatsField(unittest.TestCase):
    def test_encodings_are_merged_across_workers(self):
        a, b = WorkerStats(), WorkerStats()
        a.content_encodings["gzip"] += 2
        b.content_encodings["gzip"] += 3
        b.content_encodings["br"] += 1
        merged = merge_stats([a, b])
        self.assertEqual(dict(merged.content_encodings), {"gzip": 5, "br": 1})


class TestResultsDict(unittest.TestCase):
    def _results(self, stats: WorkerStats) -> dict:
        config = BenchmarkConfig(url="http://127.0.0.1:1/", connections=1, duration=1.0)
        return build_results_dict(stats, 1.0, 1, config)

    def test_encodings_are_recorded(self):
        stats = WorkerStats()
        stats.total_requests = 2
        stats.content_encodings["gzip"] += 2
        self.assertEqual(self._results(stats)["content_encodings"], {"gzip": 2})

    def test_key_is_always_present(self):
        """A consumer can rely on it, like every other counter."""
        self.assertEqual(self._results(WorkerStats())["content_encodings"], {})


class TestConsole(unittest.TestCase):
    def _print(self, stats: WorkerStats) -> str:
        out = io.StringIO()
        config = BenchmarkConfig(url="http://127.0.0.1:1/", connections=1, duration=1.0)
        print_results(stats, 1.0, 1, 0.0, config, file=out)
        return out.getvalue()

    def test_says_the_body_was_decoded(self):
        stats = WorkerStats()
        stats.total_requests = 4
        stats.content_encodings["gzip"] += 4
        text = self._print(stats)
        self.assertIn("Body Encoding:", text)
        self.assertIn("gzip (4)", text)
        self.assertIn("decoded body", text)

    def test_uncompressed_run_is_unchanged(self):
        stats = WorkerStats()
        stats.total_requests = 1
        self.assertNotIn("Body Encoding:", self._print(stats))


class TestLiveRun(unittest.IsolatedAsyncioTestCase):
    async def test_gzip_response_is_flagged_and_counted_decoded(self):
        """End to end: aiohttp decodes, so the count is the decoded length."""
        import gzip as _gzip

        payload = _gzip.compress(b"z" * 5000)

        async def handler(request):
            # A real gzip body: aiohttp's client decodes it, so the worker counts
            # the decoded length while the wire carried the compressed one.
            return web.Response(
                body=payload,
                headers={"Content-Encoding": "gzip"},
                content_type="application/octet-stream",
            )

        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                num_requests=3,
                connections=1,
                duration=None,
                _quiet=True,
            )
            stats, _ = await run_benchmark(config)
        self.assertEqual(stats.total_requests, 3)
        self.assertEqual(dict(stats.content_encodings), {"gzip": 3})
        # Decoded length, not the compressed one: exactly the ambiguity in #450.
        self.assertEqual(stats.total_bytes, 3 * 5000)
        results = build_results_dict(stats, 1.0, 1, None)
        self.assertIn("gzip", results["content_encodings"])
        # Serialisable, so --json can write it.
        json.dumps(results)
