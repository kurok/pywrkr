"""Form data that a recording lists as ``postData.params`` is imported (#677)."""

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

FORM = "application/x-www-form-urlencoded"
TAGS = [{"name": "tag", "value": "a b"}, {"name": "tag", "value": "c"}]


def _convert(tmp_path, post_data, url="http://127.0.0.1:1/submit", more=(), **options):
    entries = [{"request": {"method": "POST", "url": url, "postData": post_data}}, *more]
    har = tmp_path / "form.har"
    har.write_text(json.dumps({"log": {"entries": entries}}))
    return convert_har(str(har), **options)


def _step(tmp_path, post_data):
    return json.loads(_convert(tmp_path, post_data))["steps"][0]


@pytest.mark.parametrize(
    ("params", "body"),
    [
        (TAGS, "tag=a+b&tag=c"),
        ([{"name": "b", "value": "2"}, {"name": "a", "value": "1"}], "b=2&a=1"),
        ([{"name": "x", "value": ""}, {"name": "y", "value": None}, {"name": "z"}], "x=&y=&z="),
        ([{"name": "a&b", "value": "=ü${v}"}], "a%26b=%3D%C3%BC%24%7Bv%7D"),
        ([{"name": "a", "value": "1", "fileName": ""}], "a=1"),
    ],
)
def test_params_become_the_body(tmp_path, caplog, params, body):
    step = _step(tmp_path, {"mimeType": FORM, "params": params})
    assert step["body"] == body
    assert step["headers"] == {"Content-Type": FORM}
    assert "no body" not in caplog.text


@pytest.mark.parametrize("text", ["", None])
def test_empty_text_does_not_hide_the_params(tmp_path, text):
    assert _step(tmp_path, {"mimeType": FORM, "text": text, "params": TAGS})["body"] == (
        "tag=a+b&tag=c"
    )


def test_recorded_text_wins(tmp_path):
    step = _step(tmp_path, {"mimeType": FORM, "text": "raw=1", "params": TAGS})
    assert step["body"] == "raw=1"


def test_the_charset_of_the_form_is_used(tmp_path):
    mime = FORM.upper() + '; charset="windows-1251"'
    step = _step(tmp_path, {"mimeType": mime, "params": [{"name": "q", "value": "да"}]})
    assert step["body"] == "q=%E4%E0"
    assert step["headers"] == {"Content-Type": mime}


@pytest.mark.parametrize(
    ("mime", "params"),
    [
        ("multipart/form-data; boundary=x", TAGS),
        (None, TAGS),
        (FORM, [{"name": "f", "fileName": "a.txt", "value": ""}]),
        (FORM, [{"name": "n", "value": 1}]),
        (FORM, [{"value": "no name"}]),
        (FORM, ["a=1"]),
        (FORM, {"a": "1"}),
        (FORM + "; charset=nonsense", TAGS),
        (FORM + "; charset=ascii", [{"name": "q", "value": "ü"}]),
        (FORM, [{"name": "q", "value": "\ud800"}]),
    ],
)
def test_other_forms_are_reported(tmp_path, caplog, mime, params):
    post_data = {"mimeType": mime, "params": params}
    step = _step(tmp_path, post_data)
    assert "body" not in step
    assert "Step 1: POST /submit has no body" in caplog.text
    caplog.clear()
    _convert(tmp_path, post_data, output_format="url-file")
    assert "1 HAR entries with request bodies were dropped" in caplog.text


def test_a_request_that_is_not_imported_gives_no_warning(tmp_path, caplog):
    other = {"request": {"method": "GET", "url": "http://kept.test/"}}
    _convert(
        tmp_path,
        {"mimeType": "multipart/form-data", "params": TAGS},
        more=[other],
        config=HarImportConfig(allowed_domains=["kept.test"]),
    )
    assert "no body" not in caplog.text


def test_params_are_checked_for_credentials(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        _step(tmp_path, {"mimeType": FORM, "params": [{"name": "password", "value": "hunter2"}]})
    assert "password" in caplog.text
    assert "hunter2" not in caplog.text


def test_the_server_receives_the_recorded_form(tmp_path):
    received = []

    async def go():
        async def submit(request):
            received.append(list((await request.post()).items()))
            return web.Response()

        app = web.Application()
        app.router.add_post("/submit", submit)
        async with Server(app) as server:
            flow = tmp_path / "flow.json"
            post_data = {"mimeType": FORM, "params": TAGS}
            flow.write_text(_convert(tmp_path, post_data, url=str(server.make_url("/submit"))))
            config = BenchmarkConfig(
                url=str(server.make_url("/")),
                connections=1,
                duration=None,
                num_requests=1,
                scenario=load_scenario(str(flow)),
                _quiet=True,
            )
            await run_benchmark(config, install_signal_handlers=False)

    asyncio.run(go())
    assert received == [[("tag", "a b"), ("tag", "c")]]
