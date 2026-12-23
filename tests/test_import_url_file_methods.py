"""``--format url-file`` writes only what ``--url-file`` can read (#678)."""

from __future__ import annotations

import json

import pytest

from pywrkr.har_import import convert_har
from pywrkr.multi_types import HTTP_METHODS
from pywrkr.multi_url import load_url_file
from pywrkr.openapi_import import OpenApiImportConfig, SpecError, convert_openapi
from tests.test_usage_exit_code import cli

BASE = "http://127.0.0.1:1"
ALL_OPENAPI = ("GET", "HEAD", "OPTIONS", "TRACE", "POST", "PUT", "PATCH", "DELETE")


def _spec(tmp_path, methods):
    operation = {
        # Without an example the import asks for a value.
        "parameters": [{"name": "id", "in": "query", "required": True, "schema": {}}],
        "responses": {"200": {"description": "ok"}},
    }
    path = tmp_path / "api.json"
    path.write_text(
        json.dumps(
            {
                "openapi": "3.1.0",
                "info": {"title": "test", "version": "1"},
                "servers": [{"url": BASE}],
                "paths": {f"/{method}": {method.lower(): operation} for method in methods},
            }
        )
    )
    return str(path)


def _har(tmp_path, methods):
    entries = [{"request": {"method": m, "url": f"{BASE}/{i}"}} for i, m in enumerate(methods)]
    path = tmp_path / "recording.har"
    path.write_text(json.dumps({"log": {"entries": entries}}))
    return str(path)


def _read(path):
    return sorted(entry.method for entry in load_url_file(str(path)))


def test_openapi_round_trip_of_every_method(tmp_path):
    output = tmp_path / "urls.txt"
    config = OpenApiImportConfig(methods=ALL_OPENAPI)
    _, report = convert_openapi(_spec(tmp_path, ALL_OPENAPI), str(output), "url-file", config)
    assert _read(output) == sorted(HTTP_METHODS)
    (note,) = report.skipped
    assert note.startswith("TRACE /TRACE") and "url-file" in note and "--format scenario" in note
    # Nothing is asked for an operation that is not in the file.
    assert len(report.placeholders) == len(HTTP_METHODS)
    assert not any("TRACE" in str(placeholder) for placeholder in report.placeholders)


def test_openapi_with_no_usable_method_fails(tmp_path):
    output = tmp_path / "urls.txt"
    config = OpenApiImportConfig(methods=("TRACE",))
    with pytest.raises(SpecError, match="cannot hold the method TRACE"):
        convert_openapi(_spec(tmp_path, ["TRACE"]), str(output), "url-file", config)
    assert not output.exists()


def test_har_round_trip(tmp_path, caplog):
    output = tmp_path / "urls.txt"
    methods = [*HTTP_METHODS, "PROPFIND", "PROPFIND", "TRACE", "M-SEARCH"]
    convert_har(_har(tmp_path, methods), str(output), "url-file")
    assert _read(output) == sorted(HTTP_METHODS)
    assert "4 HAR entries skipped" in caplog.text
    assert "'M-SEARCH' (1), 'PROPFIND' (2), 'TRACE' (1)" in caplog.text


def test_har_with_no_usable_method_fails(tmp_path):
    output = tmp_path / "urls.txt"
    with pytest.raises(ValueError, match="cannot hold these methods: 'PROPFIND' \\(1\\)"):
        convert_har(_har(tmp_path, ["PROPFIND"]), str(output), "url-file")
    assert not output.exists()


def test_the_scenario_format_keeps_every_method(tmp_path, caplog):
    methods = ["PROPFIND", "GET"]
    steps = json.loads(convert_har(_har(tmp_path, methods)))["steps"]
    assert [step["method"] for step in steps] == methods
    config = OpenApiImportConfig(methods=("TRACE",))
    content, _ = convert_openapi(_spec(tmp_path, ["TRACE"]), config=config)
    assert [step["method"] for step in json.loads(content)["steps"]] == ["TRACE"]
    assert "skipped" not in caplog.text


@pytest.mark.parametrize("command", ["openapi-import", "har-import"])
def test_the_command_line_reports_the_failure(tmp_path, command):
    output = tmp_path / "urls.txt"
    if command == "openapi-import":
        source = [_spec(tmp_path, ["TRACE"]), "--method", "TRACE"]
    else:
        source = [_har(tmp_path, ["TRACE"])]
    done = cli(command, *source, "--format", "url-file", "-o", str(output))
    assert done.returncode != 0
    assert "TRACE" in done.stderr and "--format scenario" in done.stderr
    assert "Traceback" not in done.stderr
    assert not output.exists()
