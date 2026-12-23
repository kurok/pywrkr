"""Each line of the openapi-import report is true for the file that was written (#739)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from pywrkr.openapi_import import OpenApiImportConfig, convert_openapi
from tests.test_usage_exit_code import cli

METHODS = ("GET", "POST")
SCHEMES = {
    "key": {"type": "apiKey", "in": "query", "name": "api_key"},
    "sess": {"type": "apiKey", "in": "cookie", "name": "SESSION"},
    "head": {"type": "apiKey", "in": "header", "name": "X-Key"},
    "odd": {"type": "apiKey", "in": "body", "name": "odd"},
    "bearer": {"type": "http", "scheme": "bearer"},
}
PATHS = {
    "/w": {
        "post": {
            "operationId": "mk",
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "required": ["u"], "properties": {"u": {}}}
                    }
                }
            },
        }
    },
    "/w/{id}": {
        "get": {
            "operationId": "getW",
            "parameters": [
                {"name": "id", "in": "path", "required": True},
                {"name": "sid", "in": "cookie", "required": True, "example": "abc"},
                {"name": "opt", "in": "cookie"},
                {"name": "X-T", "in": "header", "required": True},
            ],
        }
    },
}


def _spec(tmp_path, paths=PATHS, schemes=SCHEMES, server="http://h.test"):
    path = tmp_path / "spec.json"
    document = {
        "openapi": "3.0.0",
        "servers": [{"url": server}],
        "components": {"securitySchemes": schemes},
        "paths": paths,
    }
    path.write_text(json.dumps(document))
    return str(path)


def _import(tmp_path, output_format):
    config = OpenApiImportConfig(methods=METHODS)
    return convert_openapi(_spec(tmp_path), None, output_format, config)


def _note(report, scheme):
    [note] = [note for note in report.auth_notes if note.startswith(f"`{scheme}`")]
    return note


@pytest.mark.parametrize("output_format", ["scenario", "url-file"])
def test_every_listed_placeholder_is_in_the_file(tmp_path, output_format):
    content, report = _import(tmp_path, output_format)
    names = [p.name for p in report.placeholders]
    assert names == (["u", "id", "X_T"] if output_format == "scenario" else ["id"])
    assert all(f"${{{name}}}" in content for name in names)
    for note in report.auth_notes:
        assert ("templated as" in note) is (output_format == "scenario" and "${" in note)


@pytest.mark.parametrize("output_format", ["scenario", "url-file"])
def test_a_required_cookie_parameter_is_skipped_and_an_optional_one_is_not_named(
    tmp_path, output_format
):
    _, report = _import(tmp_path, output_format)
    [line] = [line for line in report.skipped if "cookie" in line]
    assert line.startswith("getW: cookie parameter `sid` is required")


def test_the_notes_of_a_scenario(tmp_path):
    _, report = _import(tmp_path, "scenario")
    assert "Add it to the query string of each step." in _note(report, "key")
    assert "Add a `Cookie` header" in _note(report, "sess")
    assert "query" not in _note(report, "sess")
    assert "not written" in _note(report, "odd")
    for scheme in ("bearer", "head"):
        assert "change it to `${set.column}` and add a data set" in _note(report, scheme)
    [line] = [line for line in report.summary_lines() if line.startswith("Needs input -- 3")]
    assert "`extract` step, or change it to `${set.column}`" in line


def test_the_notes_of_a_url_file(tmp_path):
    _, report = _import(tmp_path, "url-file")
    assert "Add it to the query string of each URL." in _note(report, "key")
    assert "Pass it with -C" in _note(report, "sess")
    assert "Pass it with -H" in _note(report, "bearer")
    assert "Pass it with -H" in _note(report, "head")
    text = "\n".join(report.summary_lines())
    assert "a URL file sends it as literal text, so replace it in the file" in text
    assert "extract" not in text and "--data" not in text
    assert "the request body of 1 operation(s): a url-file holds only methods and URLs" in text
    assert "the header parameters of 1 operation(s)" in text


def test_nothing_is_lost_without_a_line_and_nothing_else_is_named(tmp_path):
    spec = _spec(tmp_path, paths={"/a": {"get": {}}}, schemes={})
    _, report = convert_openapi(spec, None, "url-file")
    assert report.summary_lines() == []


@pytest.mark.parametrize(
    ("output_format", "expected"), [("scenario", "(2 steps)"), ("url-file", "(2 URLs)")]
)
def test_the_count_of_what_was_written(tmp_path, output_format, expected):
    args = ["--method", "GET", "--method", "POST", "--format", output_format]
    done = cli("openapi-import", _spec(tmp_path), *args, "-o", str(tmp_path / "out"))
    assert done.returncode == 0, done.stderr
    assert done.stdout.rstrip().endswith(expected)


@pytest.fixture
def seen():
    """The requests that a local server got, and its URL as the first item."""
    requests: list = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            header = self.headers.get
            requests.append((self.path, header("Authorization"), header("Cookie")))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    requests.append(f"http://127.0.0.1:{server.server_port}")
    yield requests
    server.shutdown()
    server.server_close()
    thread.join()


def test_the_advice_works(tmp_path, seen):
    parameters = [{"name": "id", "in": "path"}]
    paths = {"/w/{id}": {"get": {"parameters": parameters}}}
    schemes = {"bearer": SCHEMES["bearer"], "sess": SCHEMES["sess"]}
    spec = _spec(tmp_path, paths, schemes, server=seen[0])
    run = ["-n", "1", "-c", "1"]

    scenario = tmp_path / "scenario.json"
    content, _ = convert_openapi(spec)
    scenario.write_text(content.replace("${id}", "${d.id}").replace("${token}", "${d.token}"))
    data = tmp_path / "d.csv"
    data.write_text("id,token\n7,abc\n")
    done = cli("--scenario", str(scenario), "--data", f"d={data}", *run)
    assert done.returncode == 0, done.stderr
    assert seen[1:] == [("/w/7", "Bearer abc", None)]

    urls = tmp_path / "urls.txt"
    content, _ = convert_openapi(spec, output_format="url-file")
    urls.write_text(content.replace("${id}", "8"))
    credentials = ["-H", "Authorization: Bearer abc", "-C", "SESSION=s"]
    done = cli("--url-file", str(urls), *credentials, *run)
    assert done.returncode == 0, done.stderr
    assert seen[2:] == [("/w/8", "Bearer abc", "SESSION=s")]
