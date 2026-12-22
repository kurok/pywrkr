"""Imported scenarios reach the recorded or specified endpoints (#551, #555)."""

import json

import pytest

from pywrkr.har_import import HarImportConfig, convert_har
from pywrkr.openapi_import import (
    OpenApiImportConfig,
    openapi_to_scenario,
    openapi_to_url_file,
)


def _spec(server):
    return {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": server}],
        "paths": {"/widgets": {"get": {"responses": {"200": {"description": "ok"}}}}},
    }


@pytest.mark.parametrize(
    ("server", "base", "path"),
    [
        ("https://api.example.com/v1", "https://api.example.com", "/v1/widgets"),
        ("https://api.example.com/a/v1/", "https://api.example.com", "/a/v1/widgets"),
        ("https://api.example.com:8443", "https://api.example.com:8443", "/widgets"),
    ],
)
def test_server_path_goes_into_the_steps(server, base, path):
    scenario = openapi_to_scenario(_spec(server)).scenario
    assert scenario["base_url"] == base
    assert [step["path"] for step in scenario["steps"]] == [path]


def test_base_url_option_path_goes_into_the_steps():
    config = OpenApiImportConfig(base_url="http://localhost:8080/v2")
    scenario = openapi_to_scenario(_spec("https://api.example.com/v1"), config).scenario
    assert scenario["base_url"] == "http://localhost:8080"
    assert scenario["steps"][0]["path"] == "/v2/widgets"


def test_url_file_has_the_server_path_once():
    report = openapi_to_url_file(_spec("https://api.example.com/v1"))
    assert report.scenario["_url_file"] == "https://api.example.com/v1/widgets\n"


@pytest.mark.parametrize("keep", [False, True])
def test_har_pseudo_headers_are_never_preserved(tmp_path, keep):
    names = [":authority", ":method", ":path", ":scheme", "X-Api"]
    har = {
        "log": {
            "entries": [
                {
                    "request": {
                        "method": "GET",
                        "url": "https://example.com/x",
                        "headers": [{"name": n, "value": "v"} for n in names],
                    },
                    "response": {"status": 200},
                }
            ]
        }
    }
    source = tmp_path / "in.har"
    source.write_text(json.dumps(har))
    config = HarImportConfig(preserve_headers=True)
    if keep:
        config.skip_headers = []
    scenario = json.loads(convert_har(str(source), config=config))
    assert scenario["steps"][0]["headers"] == {"X-Api": "v"}
