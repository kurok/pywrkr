"""openapi-import keeps the path of a relative or templated server URL (#718)."""

import http.server
import json
import threading

import pytest

from pywrkr.openapi_import import (
    OpenApiImportConfig,
    SpecError,
    convert_openapi,
    openapi_to_scenario,
    openapi_to_url_file,
)

PATHS = {"/items": {"get": {"responses": {}}}}
REGION = {"region": {"default": "eu"}, "v": {"default": 2}}


def _import(*servers, base_url=None, spec_url=None):
    """The base_url, the path of the only step, and the report."""
    entries = [{"url": s} if isinstance(s, str) else s for s in servers]
    spec = {"openapi": "3.0.0", "paths": PATHS, "servers": entries}
    report = openapi_to_scenario(spec, OpenApiImportConfig(base_url=base_url, spec_url=spec_url))
    (step,) = report.scenario["steps"]
    return report.scenario.get("base_url"), step["path"], report


@pytest.mark.parametrize("url", ["/api/v1", "/api/v1/", "api/v1", "./api/v1"])
@pytest.mark.parametrize("base_url", [None, "http://t.test:81", "http://t.test:81/"])
def test_a_relative_server_path_is_in_the_steps(url, base_url):
    host, path, report = _import(url, base_url=base_url)
    assert host == (base_url and "http://t.test:81")
    assert path == "/api/v1/items"
    assert report.skipped == []
    assert "relative" in report.summary_lines()[0] and "`/api/v1`" in report.summary_lines()[0]


@pytest.mark.parametrize(
    ("url", "path"),
    [("/api", "/api/items"), ("v1", "/docs/v1/items"), ("../v1", "/v1/items"), ("/", "/items")],
)
def test_it_is_resolved_against_the_url_of_the_spec(url, path):
    spec_url = "https://s.test/docs/openapi.json?x=1"
    assert _import(url, spec_url=spec_url)[:2] == ("https://s.test", path)
    # --base-url gives the host only.
    assert _import(url, spec_url=spec_url, base_url="http://t.test")[:2] == ("http://t.test", path)


def test_a_base_url_with_a_path_replaces_everything():
    host, path, report = _import("/api/v1", base_url="http://t.test/other")
    assert (host, path, report.server_note) == ("http://t.test", "/other/items", None)


def test_the_lost_path_of_an_absolute_server_is_reported():
    host, path, report = _import("https://a.test/v2", base_url="http://t.test")
    assert (host, path) == ("http://t.test", "/items")
    assert "`/v2`" in report.server_note and "--base-url" in report.server_note
    assert _import("https://a.test", base_url="http://t.test")[2].server_note is None


def test_without_a_host_an_absolute_entry_is_preferred():
    assert _import("/api", "https://a.test/v1")[:2] == ("https://a.test", "/v1/items")


def test_server_variables_use_their_defaults():
    entry = {"url": "https://{region}.a.test/v{v}", "variables": REGION}
    host, path, report = _import(entry)
    assert (host, path) == ("https://eu.a.test", "/v2/items")
    assert "https://eu.a.test/v2" in report.server_note
    assert _import({**entry, "url": "/v{v}"})[1] == "/v2/items"


@pytest.mark.parametrize(
    "variables",
    [None, {}, {"region": None}, {"region": {}}, {"region": {"default": True}}]
    + [{"region": {"default": bad}} for bad in ("{x}", "${uuid()}", "a b", "a\nb")],
)
def test_a_variable_without_a_usable_default(variables):
    host, path, report = _import({"url": "/{region}", "variables": variables})
    assert (host, path) == (None, "/items")
    assert len(report.skipped) == 1 and "servers[] entry ignored" in report.skipped[0]


@pytest.mark.parametrize("url", ["ftp://a.test/x", "localhost:80/x", "?x", "#x", "//a.test/x"])
def test_unusable_entries_are_reported(url):
    host, path, report = _import(url)
    assert (host, path) == (None, "/items")
    assert len(report.skipped) == 1


def test_a_url_file_still_needs_a_host():
    spec = {"openapi": "3.0.0", "paths": PATHS, "servers": [{"url": "/api"}]}
    with pytest.raises(SpecError, match="--base-url"):
        openapi_to_url_file(spec)
    report = openapi_to_url_file(spec, OpenApiImportConfig(spec_url="http://s.test/openapi.json"))
    assert report.scenario["_url_file"] == "http://s.test/api/items\n"


@pytest.mark.parametrize(
    ("entry", "spec_url", "host", "path", "also_in_note"),
    [
        ("https://alice:private@a.test/v1", None, "https://a.test", "/v1", None),
        ("https://private%FF@[::1]:81/v1", None, "https://[::1]:81", "/v1", None),
        ("https://@a.test/v1", None, "https://a.test", "/v1", None),
        ("//alice:private@a.test/v1", "https://s.test/spec", "https://a.test", "/v1", None),
        ("v1", "https://alice:private@s.test/docs/spec", "https://s.test", "/docs/v1", "relative"),
        (
            {"url": "https://{user}@a.test/v1", "variables": {"user": {"default": "private"}}},
            None,
            "https://a.test",
            "/v1",
            "defaults give https://a.test/v1",
        ),
    ],
)
def test_openapi_strips_userinfo_from_server_url(entry, spec_url, host, path, also_in_note):
    entry = {"url": entry} if isinstance(entry, str) else entry
    spec = {"openapi": "3.0.0", "paths": PATHS, "servers": [entry]}
    config = OpenApiImportConfig(spec_url=spec_url)
    scenario = openapi_to_scenario(spec, config)
    assert scenario.scenario["base_url"] == host
    assert scenario.scenario["steps"][0]["path"] == path + "/items"
    urls = openapi_to_url_file(spec, config)
    assert urls.scenario["_url_file"] == host + path + "/items\n"
    for report in (scenario, urls):
        assert "userinfo" in report.server_note.lower()
        assert "private" not in "\n".join(report.summary_lines())
        if also_in_note:
            assert also_in_note in report.server_note


def test_base_url_overrides_a_server_with_userinfo():
    server = "https://alice:private@a.test/v1"
    assert _import(server, base_url="https://override.test/custom")[:2] == (
        "https://override.test",
        "/custom/items",
    )
    host, path, report = _import(server, base_url="https://override.test")
    assert (host, path) == ("https://override.test", "/items")
    assert "--base-url" in report.server_note and "private" not in report.server_note


def test_a_fetched_spec_gives_the_host_without_the_credentials():
    text = json.dumps({"openapi": "3.0.0", "paths": PATHS, "servers": [{"url": "/api"}]}).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text)

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host = f"127.0.0.1:{server.server_port}"
        content, _ = convert_openapi(f"http://user:pw@{host}/openapi.json")
        server.shutdown()
    scenario = json.loads(content)
    assert scenario["base_url"] == f"http://{host}"
    assert scenario["steps"][0]["path"] == "/api/items"
