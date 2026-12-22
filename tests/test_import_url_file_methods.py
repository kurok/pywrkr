"""Exported URL files must use the same methods as the URL-file reader."""

import json

import pytest

from pywrkr.har_import import convert_har
from pywrkr.multi_url import load_url_file
from pywrkr.openapi_import import OpenApiImportConfig, SpecError, convert_openapi

BASE = "http://127.0.0.1:1"


@pytest.mark.parametrize("mixed", [False, True])
def test_openapi_url_file_methods(tmp_path, mixed):
    source = tmp_path / "api.json"
    output = tmp_path / "urls.txt"
    param = {"name": "id", "in": "path", "required": True, "schema": {}}
    trace = {"parameters": [param], "responses": {"200": {"description": "ok"}}}
    paths = {"/trace/{id}": {"trace": trace}}
    if mixed:
        paths["/items"] = {"post": {"responses": {"200": {"description": "ok"}}}}
    source.write_text(
        json.dumps(
            {
                "openapi": "3.1.0",
                "info": {"title": "test", "version": "1"},
                "servers": [{"url": BASE}],
                "paths": paths,
            }
        )
    )

    def convert():
        return convert_openapi(
            str(source),
            str(output),
            "url-file",
            OpenApiImportConfig(methods=("POST", "TRACE")),
        )

    if not mixed:
        with pytest.raises(SpecError, match="TRACE"):
            convert()
        assert not output.exists()
        return
    _, report = convert()
    assert [(entry.method, entry.url) for entry in load_url_file(output)] == [
        ("POST", BASE + "/items")
    ]
    assert any("TRACE" in note and "url-file" in note for note in report.skipped)
    assert report.placeholders == []


@pytest.mark.parametrize("mixed", [False, True])
def test_har_url_file_methods(tmp_path, caplog, mixed):
    source = tmp_path / "recording.har"
    output = tmp_path / "urls.txt"
    entries = [{"request": {"method": "PROPFIND", "url": BASE + "/properties"}}]
    if mixed:
        entries.append({"request": {"method": "POST", "url": BASE + "/items"}})
    source.write_text(json.dumps({"log": {"entries": entries}}))

    if not mixed:
        with pytest.raises(ValueError, match="url-file"):
            convert_har(source, output, "url-file")
        assert not output.exists()
        return
    convert_har(source, output, "url-file")
    assert [(entry.method, entry.url) for entry in load_url_file(output)] == [
        ("POST", BASE + "/items")
    ]
    assert "PROPFIND" in caplog.text and "url-file" in caplog.text
