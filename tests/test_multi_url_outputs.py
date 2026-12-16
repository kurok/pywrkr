"""--html-report / -e must not be overwritten once per endpoint (#449).

In ``--url-file`` mode each endpoint runs separately and writes its own
``--html-report`` / ``-e/--csv`` document. They used to share one path, so the
file that survived described only the last endpoint while ``--json`` (written
once, combined) described all of them.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import re
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig
from pywrkr.multi_types import UrlEntry
from pywrkr.multi_url import _per_endpoint_path, run_multi_url


class TestPerEndpointPath(unittest.TestCase):
    def test_suffix_before_extension(self):
        self.assertEqual(_per_endpoint_path("/out/r.html", 1), "/out/r-1.html")
        self.assertEqual(_per_endpoint_path("/out/r.csv", 2), "/out/r-2.csv")

    def test_no_extension(self):
        self.assertEqual(_per_endpoint_path("/out/report", 3), "/out/report-3")

    def test_multi_suffix(self):
        self.assertEqual(_per_endpoint_path("/out/r.tar.gz", 4), "/out/r.tar-4.gz")

    def test_none_stays_none(self):
        self.assertIsNone(_per_endpoint_path(None, 1))


class TestMultiUrlWritesEveryEndpoint(unittest.IsolatedAsyncioTestCase):
    async def _run(self, tmpdir, entries):
        async def handler(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            url_entries = [UrlEntry(url=f"http://127.0.0.1:{server.port}/") for _ in entries]
            config = BenchmarkConfig(
                url=url_entries[0].url,
                connections=1,
                duration=0.4,
                json_output=str(tmpdir / "r.json"),
                html_report=str(tmpdir / "r.html"),
                csv_output=str(tmpdir / "r.csv"),
            )
            # The reporting (and with it every output file) is skipped entirely
            # when _quiet is set, so the run must be allowed to report; its
            # stdout is swallowed instead.
            sink = io.StringIO()
            with contextlib.redirect_stdout(sink):
                await run_multi_url(url_entries, config)
            self.report = sink.getvalue()
            return url_entries

    async def test_two_endpoints_write_two_reports(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            tmpdir = pathlib.Path(d)
            await self._run(tmpdir, [1, 2])
            html = sorted(p.name for p in tmpdir.glob("r*.html"))
            csv = sorted(p.name for p in tmpdir.glob("r*.csv"))
            self.assertEqual(html, ["r-1.html", "r-2.html"])
            self.assertEqual(csv, ["r-1.csv", "r-2.csv"])
            # The combined JSON is still written once, as before.
            self.assertTrue((tmpdir / "r.json").exists())

    async def test_two_endpoints_report_their_own_totals(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            tmpdir = pathlib.Path(d)
            await self._run(tmpdir, [1, 2])
            totals = []
            for name in ("r-1.html", "r-2.html"):
                text = re.sub(r"<[^>]+>", " ", (tmpdir / name).read_text())
                match = re.search(r"Total Requests (\d+)", re.sub(r"\s+", " ", text))
                self.assertIsNotNone(match, f"{name} has no total")
                totals.append(int(match.group(1)))
            self.assertTrue(all(t > 0 for t in totals))
            combined = json.loads((tmpdir / "r.json").read_text())
            self.assertEqual(sum(totals), combined["total_requests"])

    async def test_single_endpoint_keeps_the_given_path(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            tmpdir = pathlib.Path(d)
            await self._run(tmpdir, [1])
            self.assertTrue((tmpdir / "r.html").exists())
            self.assertTrue((tmpdir / "r.csv").exists())
            self.assertEqual(list(tmpdir.glob("r-*.html")), [])
