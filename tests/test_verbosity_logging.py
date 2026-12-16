"""`-v 3` / `-v 4` must reach stderr (#452).

Both levels label the per-request detail, but the worker loop emits it at DEBUG
while ``main()`` pins the root logger at WARNING, so the two documented levels
printed nothing at all. Only the ``pywrkr`` logger is raised, so enabling -v does
not also switch on aiohttp's debug log.
"""

from __future__ import annotations

import io
import logging
import unittest
from contextlib import redirect_stderr

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig
from pywrkr.main import _apply_verbosity_logging
from pywrkr.workers import run_benchmark


class TestVerbosityLoggingLevel(unittest.TestCase):
    def tearDown(self):
        logging.getLogger("pywrkr").setLevel(logging.NOTSET)

    def test_level_3_and_4_raise_the_package_logger(self):
        for level in (3, 4):
            logging.getLogger("pywrkr").setLevel(logging.NOTSET)
            _apply_verbosity_logging(level)
            self.assertEqual(logging.getLogger("pywrkr").level, logging.DEBUG)

    def test_quiet_levels_leave_the_logger_alone(self):
        for level in (0, 1, 2):
            logging.getLogger("pywrkr").setLevel(logging.NOTSET)
            _apply_verbosity_logging(level)
            self.assertEqual(logging.getLogger("pywrkr").level, logging.NOTSET)

    def test_third_party_loggers_stay_quiet(self):
        """-v must not turn on every library's debug log."""
        _apply_verbosity_logging(4)
        self.assertEqual(logging.getLogger("aiohttp").getEffectiveLevel(), logging.WARNING)


class TestVerbosityOutput(unittest.IsolatedAsyncioTestCase):
    async def _capture(self, verbosity: int) -> str:
        async def handler(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        stream = io.StringIO()
        handler_obj = logging.StreamHandler(stream)
        handler_obj.setFormatter(logging.Formatter("%(message)s"))
        package_logger = logging.getLogger("pywrkr")
        previous = package_logger.level
        package_logger.addHandler(handler_obj)
        try:
            async with TestServer(app) as server:
                config = BenchmarkConfig(
                    url=f"http://127.0.0.1:{server.port}/",
                    num_requests=4,
                    connections=1,
                    duration=None,
                    verbosity=verbosity,
                    _quiet=True,
                )
                _apply_verbosity_logging(verbosity)
                await run_benchmark(config)
        finally:
            package_logger.removeHandler(handler_obj)
            package_logger.setLevel(previous)
        return stream.getvalue()

    async def test_level_3_prints_one_status_line_per_request(self):
        out = await self._capture(3)
        self.assertIn("[v3]", out)
        self.assertNotIn("[v4]", out)
        self.assertEqual(out.count("[v3]"), 4)

    async def test_level_4_prints_full_detail(self):
        out = await self._capture(4)
        self.assertIn("[v4]", out)
        self.assertEqual(out.count("[v4]"), 4)
        # method, url, status, size, latency
        self.assertIn("GET http://127.0.0.1:", out)
        self.assertIn("-> 200", out)
        self.assertIn("2B", out)

    async def test_level_2_prints_nothing_per_request(self):
        out = await self._capture(2)
        self.assertNotIn("[v3]", out)
        self.assertNotIn("[v4]", out)
