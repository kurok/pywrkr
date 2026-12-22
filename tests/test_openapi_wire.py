"""Replay generated OpenAPI scenarios against an HTTP receiver."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig, load_scenario
from pywrkr.openapi_import import OpenApiImportConfig, convert_openapi
from pywrkr.workers import run_benchmark


class TestOpenApiWire(unittest.IsolatedAsyncioTestCase):
    async def test_json_examples_keep_wire_body_and_content_type(self):
        seen = []

        async def receive(request):
            seen.append((await request.read(), request.headers.getall("Content-Type", [])))
            return web.Response()

        app = web.Application()
        app.router.add_post("/value", receive)
        async with TestServer(app) as server:
            base_url = str(server.make_url("/")).rstrip("/")
            for example, schema_type, media_type, expected in [
                (123, "integer", "application/json", b"123"),
                ("hello", "string", "application/json", b'"hello"'),
                (False, "boolean", "application/json", b"false"),
                (None, "string", "application/json", b"null"),
                ({"count": 2}, "object", "application/merge-patch+json", b'{"count": 2}'),
            ]:
                with self.subTest(example=example, media_type=media_type):
                    spec = {
                        "openapi": "3.0.3",
                        "info": {"title": "Scalar", "version": "1"},
                        "servers": [{"url": base_url}],
                        "paths": {
                            "/value": {
                                "post": {
                                    "requestBody": {
                                        "content": {
                                            media_type: {
                                                "schema": {
                                                    "type": schema_type,
                                                    "nullable": example is None,
                                                },
                                                "example": example,
                                            }
                                        }
                                    },
                                    "responses": {"200": {"description": "OK"}},
                                }
                            }
                        },
                    }
                    seen.clear()
                    with TemporaryDirectory() as tmp:
                        source = Path(tmp) / "spec.yaml"
                        output = Path(tmp) / "flow.json"
                        source.write_text(json.dumps(spec))
                        convert_openapi(
                            str(source), str(output), config=OpenApiImportConfig(methods=("POST",))
                        )
                        scenario = load_scenario(str(output))
                    config = BenchmarkConfig(
                        url=base_url, scenario=scenario, num_requests=1, connections=1, _quiet=True
                    )
                    stats, _ = await run_benchmark(config)
                    assert stats.errors == 0
                    assert seen == [(expected, [media_type])]


async def _received(spec_text):
    """Import *spec_text*, load the file, send one request; return its body and type."""
    seen = []

    async def receive(request):
        seen.append((await request.read(), request.headers.getall("Content-Type", [])))
        return web.Response()

    app = web.Application()
    app.router.add_post("/value", receive)
    async with TestServer(app) as server:
        base_url = str(server.make_url("/")).rstrip("/")
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "spec.yaml"
            output = Path(tmp) / "flow.json"
            source.write_text(spec_text)
            convert_openapi(
                str(source),
                str(output),
                config=OpenApiImportConfig(methods=("POST",), base_url=base_url),
            )
            scenario = load_scenario(str(output))
        config = BenchmarkConfig(
            url=base_url, scenario=scenario, num_requests=1, connections=1, _quiet=True
        )
        stats, _ = await run_benchmark(config)
    assert stats.errors == 0
    assert len(seen) == 1
    return seen[0]


def _spec(media_type, media):
    return f"""
openapi: 3.1.0
info: {{title: Body, version: "1"}}
components:
  schemas:
    Name: {{type: string}}
    Item: {{type: object, properties: {{n: {{type: integer}}}}}}
paths:
  /value:
    post:
      requestBody:
        content:
          "{media_type}": {media}
      responses: {{"200": {{description: OK}}}}
"""


JSON = "application/json"
ITEM = "{$ref: '#/components/schemas/Item'}"
NAME = "{$ref: '#/components/schemas/Name'}"


@pytest.mark.parametrize(
    ("media_type", "media", "body", "sent_type"),
    [
        # JSON text for a schema that is not a string is sent as written.
        (JSON, f"""{{schema: {ITEM}, example: '{{"n": 5}}'}}""", b'{"n": 5}', JSON),
        (JSON, """{example: '[1,2]'}""", b"[1,2]", JSON),
        (JSON, """{schema: {type: object, example: '{"n":5}'}}""", b'{"n":5}', JSON),
        # A string by its schema, or text that is not JSON, is encoded.
        (JSON, f"""{{schema: {NAME}, example: '{{"n": 5}}'}}""", b'"{\\"n\\": 5}"', JSON),
        (JSON, """{schema: {type: [string, "null"]}, example: '5'}""", b'"5"', JSON),
        (
            JSON,
            """{schema: {anyOf: [{type: string}, {type: "null"}]}, example: '5'}""",
            b'"5"',
            JSON,
        ),
        (JSON, "{example: hello}", b'"hello"', JSON),
        (
            "application/vnd.x+json; v=1",
            "{example: hello}",
            b'"hello"',
            "application/vnd.x+json; v=1",
        ),
        # Not a JSON document: a string stays as it is.
        (
            "application/x-ndjson",
            """{schema: {type: string}, example: "{\\"a\\":1}\\n{\\"a\\":2}\\n"}""",
            b'{"a":1}\n{"a":2}\n',
            "application/x-ndjson",
        ),
        # A media type range is not a content type.
        ("application/*+json", "{example: {n: 5}}", b'{"n": 5}', JSON),
        # Null goes out only when the schema allows it.
        (JSON, "{schema: {type: object, nullable: true}, example: }", b"null", JSON),
        (JSON, """{schema: {type: [object, "null"], default: null}}""", b"null", JSON),
        (
            JSON,
            """{schema: {anyOf: [{type: object}, {type: "null"}]}, example: null}""",
            b"null",
            JSON,
        ),
        (JSON, f"{{schema: {ITEM}, example: }}", b'{"n": 1}', JSON),
        (JSON, "{schema: {type: integer, default: null, enum: [null, 7]}}", b"7", JSON),
        # YAML reads an unquoted date as a date, which JSON does not have.
        (JSON, "{example: 2024-01-02}", b'"2024-01-02"', JSON),
        (JSON, "{example: {at: 2024-01-02T03:04:05Z}}", b'{"at": "2024-01-02T03:04:05Z"}', JSON),
    ],
)
def test_body_bytes_and_content_type(media_type, media, body, sent_type):
    assert asyncio.run(_received(_spec(media_type, media))) == (body, [sent_type])


def test_empty_example_without_a_schema_sends_no_body():
    body, _ = asyncio.run(_received(_spec(JSON, "{example: }")))
    assert body == b""
