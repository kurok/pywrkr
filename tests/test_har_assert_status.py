"""--assert-status asserts only a status that the generated steps can get (#738)."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr.config import BenchmarkConfig, load_scenario
from pywrkr.har_import import HarImportConfig, convert_har
from pywrkr.workers import run_benchmark

ETAG = '"v1"'
RECORDED = [
    ("/moved", 302, {}),
    ("/plain", 200, {}),
    ("/cached", 304, {"if-none-match": ETAG}),
    ("/part", 206, {"Range": "bytes=0-3"}),
]


def _har(tmp_path, base, recorded, method="GET"):
    entries = [
        {
            "request": {
                "method": method,
                "url": base + path,
                "headers": [{"name": name, "value": value} for name, value in headers.items()],
            },
            "response": {"status": status},
        }
        for path, status, headers in recorded
    ]
    path = tmp_path / "in.har"
    path.write_text(json.dumps({"log": {"entries": entries}}))
    return str(path)


def _asserted(har, **options):
    config = HarImportConfig(assert_status=True, **options)
    steps = json.loads(convert_har(har, config=config))["steps"]
    return [step.get("assert_status") for step in steps]


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if "assert_status" in r.getMessage()]


async def _answer(request):
    if request.path == "/moved":
        return web.Response(status=302, headers={"Location": "/plain"})
    if request.path == "/cached" and request.headers.get("If-None-Match") == ETAG:
        return web.Response(status=304, headers={"ETag": ETAG})
    if request.path == "/part" and "Range" in request.headers:
        return web.Response(status=206, text="body", headers={"Content-Range": "bytes 0-3/9"})
    return web.Response(text="body text")


@pytest.mark.parametrize("preserve_headers", [False, True])
def test_the_generated_scenario_passes_against_the_recorded_server(tmp_path, preserve_headers):
    async def run():
        app = web.Application()
        app.router.add_get("/{tail:.*}", _answer)
        async with Server(app) as server:
            base = str(server.make_url("")).rstrip("/")
            out = tmp_path / "scenario.json"
            options = HarImportConfig(assert_status=True, preserve_headers=preserve_headers)
            convert_har(_har(tmp_path, base, RECORDED), str(out), config=options)
            config = BenchmarkConfig(
                url=base,
                scenario=load_scenario(str(out)),
                num_requests=len(RECORDED),
                connections=1,
                _quiet=True,
            )
            return (await run_benchmark(config))[0]

    stats = asyncio.run(run())
    assert stats.total_requests == len(RECORDED)
    assert stats.errors == 0


def test_a_status_without_its_header_is_not_asserted_and_named_once(tmp_path, caplog):
    har = _har(tmp_path, "http://h.test", RECORDED)
    with caplog.at_level(logging.WARNING):
        assert _asserted(har) == [302, 200, None, None]
    [warning] = _warnings(caplog)
    assert "No assert_status in 2 step(s)" in warning
    assert "Step 3: GET /cached (304); Step 4: GET /part (206)" in warning


def test_a_status_with_its_header_is_asserted(tmp_path, caplog):
    dated = ("/dated", 304, {"If-Modified-Since": "Thu, 01 Jan 2026 00:00:00 GMT"})
    har = _har(tmp_path, "http://h.test", [*RECORDED, dated])
    with caplog.at_level(logging.WARNING):
        assert _asserted(har, preserve_headers=True) == [302, 200, 304, 206, 304]
    assert not _warnings(caplog)


def test_a_header_on_the_skip_list_or_not_recorded_does_not_count(tmp_path):
    har = _har(tmp_path, "http://h.test", [*RECORDED[2:], ("/bare", 304, {"Range": "bytes=0-1"})])
    options = {"preserve_headers": True, "skip_headers": ["If-None-Match"]}
    assert _asserted(har, **options) == [None, 206, None]


def test_no_warning_without_the_option_or_for_a_url_file(tmp_path, caplog):
    har = _har(tmp_path, "http://h.test", RECORDED)
    with caplog.at_level(logging.WARNING):
        convert_har(har)
        convert_har(har, output_format="url-file", config=HarImportConfig(assert_status=True))
    assert not _warnings(caplog)
