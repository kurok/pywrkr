"""--html-report / -e must not be overwritten once per endpoint (#449).

In ``--url-file`` mode each endpoint runs separately and writes its own
``--html-report`` / ``-e/--csv`` document. They used to share one path, so the
file that survived described only the last endpoint while ``--json`` (written
once, combined) described all of them.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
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

    def test_trailing_separator_unchanged(self):
        self.assertEqual(_per_endpoint_path("out/reports/", 1), "out/reports/")
        self.assertEqual(_per_endpoint_path("out/reports" + os.sep, 2), "out/reports" + os.sep)
        if os.altsep:
            self.assertEqual(
                _per_endpoint_path("out\\reports" + os.altsep, 1), "out\\reports" + os.altsep
            )


def _run(tmp_path, count):
    """Run ``count`` endpoints against a local server, with all outputs under tmp_path."""

    async def go():
        async def handler(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            url_entries = [UrlEntry(url=f"http://127.0.0.1:{server.port}/") for _ in range(count)]
            config = BenchmarkConfig(
                url=url_entries[0].url,
                connections=1,
                duration=0.4,
                json_output=str(tmp_path / "r.json"),
                html_report=str(tmp_path / "r.html"),
                csv_output=str(tmp_path / "r.csv"),
            )
            # The reporting (and with it every output file) is skipped entirely
            # when _quiet is set, so the run must be allowed to report; its
            # stdout is swallowed instead.
            with contextlib.redirect_stdout(io.StringIO()):
                await run_multi_url(url_entries, config)

    asyncio.run(go())


def test_two_endpoints_write_two_reports(tmp_path):
    _run(tmp_path, 2)
    assert sorted(p.name for p in tmp_path.glob("r*.html")) == ["r-1.html", "r-2.html"]
    assert sorted(p.name for p in tmp_path.glob("r*.csv")) == ["r-1.csv", "r-2.csv"]
    # The combined JSON is still written once, as before.
    assert (tmp_path / "r.json").exists()


def test_two_endpoints_report_their_own_totals(tmp_path):
    _run(tmp_path, 2)
    totals = []
    for name in ("r-1.html", "r-2.html"):
        text = re.sub(r"<[^>]+>", " ", (tmp_path / name).read_text())
        match = re.search(r"Total Requests ([\d,]+)", re.sub(r"\s+", " ", text))
        assert match is not None, f"{name} has no total"
        totals.append(int(match.group(1).replace(",", "")))
    assert all(t > 0 for t in totals)
    combined = json.loads((tmp_path / "r.json").read_text())
    assert sum(totals) == combined["total_requests"]


def test_single_endpoint_keeps_the_given_path(tmp_path):
    _run(tmp_path, 1)
    assert (tmp_path / "r.html").exists()
    assert (tmp_path / "r.csv").exists()
    assert list(tmp_path.glob("r-*.html")) == []
