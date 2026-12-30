"""Repeated HAR request headers retain their values when the field supports a list."""

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr.config import BenchmarkConfig, load_scenario
from pywrkr.har_import import HarImportConfig, convert_har
from pywrkr.workers import run_benchmark


def _write_har(tmp_path, fields, *, url="http://example.test/resource", status=200):
    entry = {
        "request": {
            "method": "GET",
            "url": url,
            "headers": [{"name": name, "value": value} for name, value in fields],
        },
        "response": {"status": status},
    }
    path = tmp_path / "recording.har"
    path.write_text(json.dumps({"log": {"entries": [entry]}}))
    return str(path)


@pytest.mark.parametrize(
    ("first_name", "first_value", "second_value", "combined"),
    [
        ("Accept", "text/html", "application/json;q=0.9", "text/html, application/json;q=0.9"),
        ("Accept-Charset", "utf-8", "iso-8859-1;q=0.5", "utf-8, iso-8859-1;q=0.5"),
        ("Accept-Encoding", "gzip", "br;q=0.9", "gzip, br;q=0.9"),
        ("Accept-Language", "en", "fr;q=0.8", "en, fr;q=0.8"),
        ("If-Match", '"new"', '"old"', '"new", "old"'),
        ("if-none-match", 'W/"new,tag"', '"old"', 'W/"new,tag", "old"'),
    ],
)
def test_list_fields_are_combined_in_order_under_the_first_spelling(
    tmp_path, first_name, first_value, second_value, combined
):
    har = _write_har(tmp_path, [(first_name, first_value), (first_name.swapcase(), second_value)])
    config = HarImportConfig(preserve_headers=True, skip_headers=[])
    step = json.loads(convert_har(har, config=config))["steps"][0]

    assert step["headers"] == {first_name: combined}


def test_preserve_headers_still_applies_field_specific_rules(tmp_path):
    har = _write_har(
        tmp_path,
        [
            ("Accept", "text/html"),
            ("accept", "application/json"),
            ("Accept-Encoding", "gzip"),
            ("accept-encoding", "br"),
            ("Cookie", "a=1"),
            ("cookie", "b=2"),
            ("Content-Type", "text/plain"),
            ("Content-Type", "application/json"),
            ("X-Extended", "one"),
            ("X-Extended", "two"),
            ("x-extended", "three"),
            ("If-Match", "*"),
        ],
    )
    config = HarImportConfig(preserve_headers=True)
    config.skip_headers.append("ACCEPT")
    step = json.loads(convert_har(har, config=config))["steps"][0]

    assert step["headers"] == {
        "Cookie": "a=1; b=2",
        "Content-Type": "application/json",
        "X-Extended": "two",
        "x-extended": "three",
        "If-Match": "*",
    }
    assert "headers" not in json.loads(convert_har(har))["steps"][0]


def test_repeated_if_none_match_replays_the_recorded_304(tmp_path):
    async def handle(request):
        if any(tag.value == "current" for tag in request.if_none_match or ()):
            return web.Response(status=304, headers={"ETag": '"current"'})
        return web.Response(text="current")

    async def replay():
        app = web.Application()
        app.router.add_get("/resource", handle)
        async with Server(app) as server:
            out = tmp_path / "scenario.json"
            har = _write_har(
                tmp_path,
                [("If-None-Match", '"current"'), ("If-None-Match", '"old"')],
                url=str(server.make_url("/resource")),
                status=304,
            )
            options = HarImportConfig(assert_status=True, preserve_headers=True)
            convert_har(har, str(out), config=options)
            config = BenchmarkConfig(
                url=str(server.make_url("/")),
                scenario=load_scenario(str(out)),
                num_requests=1,
                connections=1,
                _quiet=True,
            )
            return (await run_benchmark(config))[0]

    stats = asyncio.run(replay())
    assert stats.total_requests == 1
    assert stats.status_codes == {304: 1}
    assert stats.errors == 0
