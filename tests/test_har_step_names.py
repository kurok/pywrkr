"""HAR entries that differ only by a query value must stay separate steps (#455).

``default_step_name`` redacts the query, so both entries produced the name
``GET /slow?ms=<redacted>``. Per-step statistics (and ``step:`` thresholds) are
keyed by that name, so the two endpoints were merged into one row with pooled
latencies.
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import load_scenario
from pywrkr.har_import import HarImportConfig, convert_har
from pywrkr.reporting import build_step_stats


def _har(entries: list[dict]) -> str:
    return json.dumps(
        {"log": {"version": "1.2", "creator": {"name": "t", "version": "1"}, "entries": entries}}
    )


def _entry(url: str, method: str = "GET") -> dict:
    return {
        "request": {"method": method, "url": url, "headers": []},
        "response": {
            "status": 200,
            "headers": [],
            "content": {"mimeType": "text/plain", "text": "ok"},
        },
    }


class TestHarStepNamesAreUnique(unittest.TestCase):
    def _steps(self, entries):
        with tempfile.TemporaryDirectory() as d:
            har = pathlib.Path(d) / "rec.har"
            har.write_text(_har(entries))
            content = convert_har(str(har), config=HarImportConfig(), output_format="scenario")
        return json.loads(content)["steps"]

    def test_query_only_difference_gives_two_steps(self):
        steps = self._steps([_entry("http://h/slow?ms=100"), _entry("http://h/slow?ms=200")])
        self.assertEqual(len(steps), 2)
        names = [s["name"] for s in steps]
        self.assertEqual(len(set(names)), 2, f"duplicate step names: {names}")
        # The paths keep the real values.
        self.assertEqual([s["path"] for s in steps], ["/slow?ms=100", "/slow?ms=200"])

    def test_names_match_the_loader_convention(self):
        # Names must equal what load_scenario gives the same file without "name" fields.
        entries = [
            _entry("http://h/slow?ms=100"),
            _entry("http://h/slow?ms=200"),
            _entry("http://h/a", method="POST"),
            _entry("http://h/b;p=1?token=secret"),
        ]
        with tempfile.TemporaryDirectory() as d:
            har = pathlib.Path(d) / "rec.har"
            har.write_text(_har(entries))
            content = convert_har(str(har), config=HarImportConfig(), output_format="scenario")
            data = json.loads(content)
            generated = [s["name"] for s in data["steps"]]
            for step in data["steps"]:
                del step["name"]
            bare = pathlib.Path(d) / "bare.json"
            bare.write_text(json.dumps(data))
            expected = [s.name for s in load_scenario(str(bare)).steps]
        self.assertEqual(generated, expected)

    def test_distinct_paths_keep_distinct_names(self):
        steps = self._steps([_entry("http://h/a"), _entry("http://h/b")])
        self.assertEqual(len({s["name"] for s in steps}), 2)

    def test_generated_scenario_loads_with_both_steps(self):
        with tempfile.TemporaryDirectory() as d:
            har = pathlib.Path(d) / "rec.har"
            har.write_text(_har([_entry("http://h/slow?ms=100"), _entry("http://h/slow?ms=200")]))
            out = pathlib.Path(d) / "sc.json"
            convert_har(
                str(har), output_path=str(out), config=HarImportConfig(), output_format="scenario"
            )
            scenario = load_scenario(str(out))
        self.assertEqual(len(scenario.steps), 2)
        self.assertEqual(len({s.name for s in scenario.steps}), 2)


class TestStepStatsStaySeparate(unittest.IsolatedAsyncioTestCase):
    """The two steps must also report separately at run time."""

    async def test_two_query_variants_report_separately(self):
        from pywrkr.config import BenchmarkConfig
        from pywrkr.workers import run_benchmark

        async def handler(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/{tail:.*}", handler)
        with tempfile.TemporaryDirectory() as d:
            async with TestServer(app) as server:
                har = pathlib.Path(d) / "rec.har"
                har.write_text(
                    _har(
                        [
                            _entry(f"http://127.0.0.1:{server.port}/s?ms=1"),
                            _entry(f"http://127.0.0.1:{server.port}/s?ms=2"),
                        ]
                    )
                )
                out = pathlib.Path(d) / "sc.json"
                convert_har(
                    str(har),
                    output_path=str(out),
                    config=HarImportConfig(),
                    output_format="scenario",
                )
                scenario = load_scenario(str(out))
                config = BenchmarkConfig(
                    url="",
                    connections=1,
                    num_requests=6,
                    duration=None,
                    scenario=scenario,
                    _quiet=True,
                )
                stats, _ = await run_benchmark(config)
        blocks = build_step_stats(stats, 1.0)
        self.assertEqual(len(blocks), 2, f"steps merged: {list(blocks)}")
        self.assertEqual(sum(b["count"] for b in blocks.values()), 6)
