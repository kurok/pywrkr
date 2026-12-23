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


class TestWireBytes(unittest.TestCase):
    def test_merged_across_workers(self):
        a, b = WorkerStats(), WorkerStats()
        a.total_wire_bytes, a.wire_bytes_responses = 54, 1
        b.total_wire_bytes, b.wire_bytes_responses = 108, 2
        merged = merge_stats([a, b])
        self.assertEqual(merged.total_wire_bytes, 162)
        self.assertEqual(merged.wire_bytes_responses, 3)

    def test_formatter_reports_coverage(self):
        from pywrkr.reporting import _format_wire_bytes

        stats = WorkerStats()
        stats.total_requests = 10
        stats.total_wire_bytes = 540
        stats.wire_bytes_responses = 4
        self.assertEqual(_format_wire_bytes(stats), "540.00B (4 of 10 responses, headers excluded)")

    def test_formatter_full_coverage_does_not_say_of(self):
        from pywrkr.reporting import _format_wire_bytes

        stats = WorkerStats()
        stats.total_requests = 4
        stats.total_wire_bytes = 216
        stats.wire_bytes_responses = 4
        self.assertEqual(_format_wire_bytes(stats), "216.00B (4 responses, headers excluded)")

    def test_formatter_says_when_nothing_was_measurable(self):
        from pywrkr.reporting import _format_wire_bytes

        stats = WorkerStats()
        stats.total_requests = 5
        self.assertIn("not measurable", _format_wire_bytes(stats))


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
        results = self._results(WorkerStats())
        self.assertEqual(results["content_encodings"], {})
        self.assertEqual(results["total_wire_bytes"], 0)
        self.assertEqual(results["wire_bytes_responses"], 0)


class TestConsole(unittest.TestCase):
    def _print(self, stats: WorkerStats) -> str:
        out = io.StringIO()
        config = BenchmarkConfig(url="http://127.0.0.1:1/", connections=1, duration=1.0)
        print_results(stats, 1.0, 1, 0.0, config, file=out)
        return out.getvalue()

    def test_says_the_body_was_decoded(self):
        stats = WorkerStats()
        stats.total_requests = 4
        stats.total_bytes = 10_400
        stats.content_encodings["gzip"] += 4
        stats.total_wire_bytes, stats.wire_bytes_responses = 216, 4
        text = self._print(stats)
        self.assertIn("Body Encoding:", text)
        self.assertIn("gzip: 4", text)
        self.assertIn("decoded body", text)
        # The wire figure sits next to it, with its coverage.
        self.assertIn("Wire Body:", text)
        self.assertIn("headers excluded", text)

    def test_uncompressed_run_is_unchanged(self):
        stats = WorkerStats()
        stats.total_requests = 1
        self.assertNotIn("Body Encoding:", self._print(stats))


class TestFindHeader(unittest.TestCase):
    def test_plain_dict_with_lower_case_keys(self):
        """What the httpx backend hands over, and what HTTP/2 mandates."""
        from pywrkr.templating import find_header

        self.assertEqual(find_header({"content-encoding": "gzip"}, "Content-Encoding"), "gzip")
        self.assertEqual(find_header({"Content-Length": "5"}, "content-length"), "5")
        self.assertIsNone(find_header({"x": "1"}, "Content-Length"))

    def test_case_insensitive_mapping(self):
        from multidict import CIMultiDict

        from pywrkr.templating import find_header

        self.assertEqual(find_header(CIMultiDict({"content-length": "7"}), "Content-Length"), "7")

    def test_other_mapping_types(self):
        """Python callers may pass any mapping to apply_extractors()."""
        from types import MappingProxyType

        from pywrkr.templating import find_header

        self.assertEqual(find_header(MappingProxyType({"x-id": "7"}), "X-Id"), "7")


class TestHtmlRows(unittest.TestCase):
    def _rows(self, stats: WorkerStats) -> str:
        from pywrkr.reporting import _run_details_html

        config = BenchmarkConfig(url="http://127.0.0.1:1/", connections=1, duration=1.0)
        results = build_results_dict(stats, 1.0, 1, config)
        return _run_details_html(stats, results, config, 1, False, False)

    def test_rows_present_for_a_compressed_run(self):
        stats = WorkerStats()
        stats.total_requests = 3
        stats.content_encodings["gzip"] += 3
        stats.total_wire_bytes, stats.wire_bytes_responses = 162, 3
        html = self._rows(stats)
        self.assertIn("Content-Encoding", html)
        self.assertIn("gzip: 3", html)
        self.assertIn("Wire Body", html)
        self.assertIn("162.00B", html)

    def test_rows_present_when_only_an_older_worker_reported(self):
        stats = WorkerStats()
        stats.total_requests = stats.encoding_unknown_responses = 3
        stats.total_bytes = 300
        html = self._rows(stats)
        self.assertIn("unknown: 3", html)
        self.assertIn("unknown (a worker that does not report it)", html)

    def test_label_does_not_claim_a_count_when_bodies_were_not_read(self):
        stats = WorkerStats()
        stats.total_requests = 3
        stats.content_encodings["gzip"] += 3
        self.assertIn("gzip: 3 (bodies not read)", self._rows(stats))
        stats.total_bytes = 300
        self.assertIn("gzip: 3 (transfer counts the decoded body)", self._rows(stats))

    def test_rows_absent_for_an_uncompressed_run(self):
        stats = WorkerStats()
        stats.total_requests = 3
        html = self._rows(stats)
        self.assertNotIn("Content-Encoding", html)
        self.assertNotIn("Wire Body", html)


class TestResponsesWithoutBody(unittest.IsolatedAsyncioTestCase):
    async def _run(self, handler, method="GET", **kwargs):
        app = web.Application()
        app.router.add_route("*", "/", handler)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                method=method,
                num_requests=3,
                connections=1,
                duration=None,
                _quiet=True,
                **kwargs,
            )
            stats, _ = await run_benchmark(config)
        return stats

    async def test_head_counts_no_wire_bytes_or_encoding(self):
        async def handler(request):
            return web.Response(
                status=200,
                headers={"Content-Encoding": "gzip", "Content-Length": "5000"},
            )

        stats = await self._run(handler, method="HEAD")
        self.assertEqual(stats.total_requests, 3)
        self.assertEqual(stats.total_wire_bytes, 0)
        self.assertEqual(stats.wire_bytes_responses, 0)
        self.assertEqual(dict(stats.content_encodings), {})

    async def test_304_counts_no_wire_bytes_or_encoding(self):
        async def handler(request):
            return web.Response(
                status=304,
                headers={"Content-Encoding": "gzip", "Content-Length": "5000"},
            )

        stats = await self._run(handler)
        self.assertEqual(stats.total_requests, 3)
        self.assertEqual(stats.total_wire_bytes, 0)
        self.assertEqual(stats.wire_bytes_responses, 0)
        self.assertEqual(dict(stats.content_encodings), {})

    async def test_204_counts_nothing(self):
        async def handler(request):
            return web.Response(status=204, headers={"Content-Encoding": "gzip"})

        stats = await self._run(handler)
        self.assertEqual(dict(stats.content_encodings), {})
        self.assertEqual(stats.wire_bytes_responses, 0)

    def test_body_predicate(self):
        from pywrkr.workers import _response_has_body

        self.assertTrue(_response_has_body("GET", 200))
        self.assertTrue(_response_has_body("POST", 404))
        self.assertFalse(_response_has_body("head", 200))
        self.assertFalse(_response_has_body("GET", 100))
        self.assertFalse(_response_has_body("GET", 204))
        self.assertFalse(_response_has_body("GET", 304))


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
        # The wire length comes from Content-Length, so it is the compressed size.
        self.assertEqual(stats.wire_bytes_responses, 3)
        self.assertEqual(stats.total_wire_bytes, 3 * len(payload))
        results = build_results_dict(stats, 1.0, 1, None)
        self.assertIn("gzip", results["content_encodings"])
        # Serialisable, so --json can write it.
        json.dumps(results)

    async def _serve(self, handler, num_requests=4, **kwargs):
        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                num_requests=num_requests,
                connections=1,
                duration=None,
                _quiet=True,
                **kwargs,
            )
            stats, _ = await run_benchmark(config)
        return stats

    async def test_encoding_name_is_normalised(self):
        import gzip as _gzip

        payload = _gzip.compress(b"q" * 100)

        async def handler(request):
            return web.Response(body=payload, headers={"Content-Encoding": " GZip "})

        stats = await self._serve(handler, num_requests=2)
        self.assertEqual(dict(stats.content_encodings), {"gzip": 2})

    async def test_identity_is_no_encoding(self):
        async def handler(request):
            return web.Response(body=b"x" * 50, headers={"Content-Encoding": "identity"})

        stats = await self._serve(handler, num_requests=2)
        self.assertEqual(dict(stats.content_encodings), {})
        self.assertNotIn("Body Encoding:", self._text(stats))

    def _text(self, stats: WorkerStats) -> str:
        out = io.StringIO()
        config = BenchmarkConfig(url="http://127.0.0.1:1/", connections=1, duration=1.0)
        print_results(stats, 1.0, 1, 0.0, config, file=out)
        return out.getvalue()

    async def test_chunked_gzip_has_no_wire_length(self):
        import gzip as _gzip

        payload = _gzip.compress(b"c" * 4000)

        async def handler(request):
            resp = web.StreamResponse(headers={"Content-Encoding": "gzip"})
            resp.enable_chunked_encoding()
            await resp.prepare(request)
            await resp.write(payload)
            await resp.write_eof()
            return resp

        stats = await self._serve(handler, num_requests=3)
        self.assertEqual(dict(stats.content_encodings), {"gzip": 3})
        self.assertEqual(stats.total_bytes, 3 * 4000)
        self.assertEqual(stats.wire_bytes_responses, 0)
        self.assertEqual(stats.total_wire_bytes, 0)
        self.assertIn("not measurable", self._text(stats))

    async def test_mixed_gzip_and_plain_run(self):
        import gzip as _gzip

        payload = _gzip.compress(b"m" * 3000)
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            if calls["n"] % 2:
                return web.Response(body=payload, headers={"Content-Encoding": "gzip"})
            return web.Response(body=b"p" * 100)

        stats = await self._serve(handler, num_requests=4)
        self.assertEqual(stats.total_requests, 4)
        self.assertEqual(dict(stats.content_encodings), {"gzip": 2})
        self.assertEqual(stats.total_bytes, 2 * 3000 + 2 * 100)
        # Plain responses declare a Content-Length too, so they are wire bytes.
        self.assertEqual(stats.wire_bytes_responses, 4)
        self.assertEqual(stats.total_wire_bytes, 2 * len(payload) + 2 * 100)
        text = self._text(stats)
        self.assertIn("gzip: 2", text)
