"""A replay preserves the recorded endpoint and inter-request timing."""

import asyncio
import json
import logging
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig, load_scenario
from pywrkr.har_import import HarEntry, HarImportConfig, convert_har, har_to_scenario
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


EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.mark.parametrize(
    ("example", "config"),
    [
        ("har-import-scenario.json", HarImportConfig()),
        ("har-import-scenario-with-assertions.json", HarImportConfig(include_static=True)),
    ],
)
def test_example_scenarios_have_the_pauses_of_their_recording(example, config):
    recording = json.loads((EXAMPLES / "sample-recording.har").read_text())
    entries = [
        HarEntry(
            # The example with static assets was made for one host.
            entry["request"]["url"].replace("cdn.example.com", "api.example.com"),
            method=entry["request"]["method"],
            time_ms=entry["time"],
            started_datetime=entry["startedDateTime"],
        )
        for entry in recording["log"]["entries"]
        if config.include_static or "cdn." not in entry["request"]["url"]
    ]
    generated = har_to_scenario(entries, config)["steps"]
    steps = load_scenario(str(EXAMPLES / example)).steps
    assert [(s.method, s.path, s.think_time) for s in steps] == [
        (s["method"], s["path"], s.get("think_time")) for s in generated
    ]


def _import_warnings(tmp_path, caplog, url, output_format):
    path = tmp_path / "recording.har"
    entry = {"request": {"method": "GET", "url": url}, "response": {"status": 200}}
    path.write_text(json.dumps({"log": {"entries": [entry]}}))
    with caplog.at_level(logging.WARNING):
        content = convert_har(str(path), output_format=output_format)
    return content, "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("output_format", ["scenario", "url-file"])
@pytest.mark.parametrize(
    ("path", "shown"),
    [
        ("/a;jsessionid=S3cretValue", "jsessionid"),
        ("/a;v=1;sid=S3cretValue/b?q=1", "sid"),
        ("/a;token=S3cretValue;color=red", "token"),
        ("/a;S3cretValueToken", "<unnamed field>"),
    ],
)
def test_credentials_in_path_parameters_are_warned_about(
    tmp_path, caplog, path, shown, output_format
):
    content, warnings = _import_warnings(tmp_path, caplog, f"http://h{path}", output_format)
    assert path in content
    assert f"path parameters {shown}, which may hold live credentials" in warnings
    assert "S3cretValue" not in warnings


def test_ordinary_path_parameters_are_not_warned_about(tmp_path, caplog):
    _, warnings = _import_warnings(tmp_path, caplog, "http://h/a;color=red;v=1.2", "scenario")
    assert "credentials" not in warnings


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
