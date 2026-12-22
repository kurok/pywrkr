"""Replay generated OpenAPI scenarios against an HTTP receiver."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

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
