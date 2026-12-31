"""A spec without `servers`, imported from a URL, has the server "/" relative to that URL."""

import http.server
import json
import threading

import pytest

from pywrkr.openapi_import import convert_openapi


@pytest.fixture
def spec_host():
    base = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "paths": {"/items": {"get": {"responses": {}}}},
    }
    docs = {
        "/openapi.json": base,
        "/empty.json": {**base, "servers": []},
        "/explicit.json": {**base, "servers": [{"url": "/"}]},
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            data = json.dumps(docs[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


@pytest.mark.parametrize("name", ["openapi.json", "empty.json"])
def test_missing_servers_use_the_spec_url(spec_host, name):
    content, _ = convert_openapi(f"{spec_host}/{name}")
    assert json.loads(content).get("base_url") == spec_host


@pytest.mark.parametrize("name", ["openapi.json", "empty.json"])
def test_missing_servers_url_file(spec_host, name):
    content, _ = convert_openapi(f"{spec_host}/{name}", output_format="url-file")
    assert content == f"{spec_host}/items\n"


def test_control_explicit_root_server(spec_host):
    content, _ = convert_openapi(f"{spec_host}/explicit.json")
    assert json.loads(content)["base_url"] == spec_host
    content, _ = convert_openapi(f"{spec_host}/explicit.json", output_format="url-file")
    assert content == f"{spec_host}/items\n"
