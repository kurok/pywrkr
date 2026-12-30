"""Text from an OpenAPI document is data: it must not add request lines or run as a template.

Covers #490: placeholder-shaped parameter examples that carried CR/LF into a URL
file, ``servers[].url`` values with a newline, spec examples that became live
``${...}`` templates, and the missing upper bound of ``randstr()``.
"""

from __future__ import annotations

import http.server
import io
import json
import threading
from unittest.mock import patch

import pytest
import yaml

from pywrkr.main import _build_openapi_import_parser, _run_openapi_import
from pywrkr.multi_url import load_url_file
from pywrkr.openapi_import import (
    OpenApiImportConfig,
    SpecError,
    openapi_to_scenario,
    openapi_to_url_file,
)
from pywrkr.templating import validate_function_call
from tests.helpers import cli

BASE = "http://127.0.0.1:8001"
PINNED = OpenApiImportConfig(base_url=BASE)
EVIL = "DELETE http://127.0.0.1:8002/api/accounts/1"


def _spec(operation: dict, path: str = "/pets", **extra) -> dict:
    return {
        "openapi": "3.0.0",
        "info": {"title": "t"},
        "paths": {path: {"get": operation}},
        **extra,
    }


def _entries(document: dict, config: OpenApiImportConfig | None, tmp_path) -> list[tuple]:
    target = tmp_path / "urls.txt"
    target.write_text(openapi_to_url_file(document, config).scenario["_url_file"])
    return [(e.method, e.url) for e in load_url_file(str(target))]


def _body(example) -> dict:
    return {"requestBody": {"content": {"application/json": {"example": example}}}}


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("where", ["path", "query"])
def test_placeholder_shaped_example_cannot_add_url_file_lines(newline, where, tmp_path):
    example = "${a" + newline + EVIL + newline + "#}"
    if where == "path":
        param = {"name": "id", "in": "path", "required": True, "example": example}
        document = _spec({"parameters": [param]}, path="/pets/{id}")
    else:
        param = {"name": "q", "in": "query", "example": example}
        document = _spec({"parameters": [param]})
    entries = _entries(document, PINNED, tmp_path)
    assert len(entries) == 1
    method, url = entries[0]
    assert method == "GET"
    assert url.startswith("http://127.0.0.1:8001/")
    assert not any(ch.isspace() for ch in url)


def test_spec_placeholder_in_url_value_is_encoded():
    param = {"name": "id", "in": "path", "required": True, "example": "${a}"}
    report = openapi_to_scenario(_spec({"parameters": [param]}, path="/pets/{id}"), PINNED)
    assert report.scenario["steps"][0]["path"] == "/pets/%24%7Ba%7D"


def test_spec_example_equal_to_importer_placeholder_is_still_data():
    param = {"name": "id", "in": "path", "required": True, "example": "${id}"}
    report = openapi_to_scenario(_spec({"parameters": [param]}, path="/pets/{id}"), PINNED)
    assert report.scenario["steps"][0]["path"] == "/pets/%24%7Bid%7D"
    assert report.placeholders == []


def test_server_url_with_newline_is_ignored(tmp_path):
    url = "http://127.0.0.1:8001/health\n" + EVIL + "?"
    document = _spec({}, servers=[{"url": url}])
    with pytest.raises(SpecError, match="--base-url"):
        openapi_to_url_file(document)
    report = openapi_to_scenario(document)
    assert "base_url" not in report.scenario
    assert any("servers[]" in line for line in report.skipped)
    assert not any("DELETE" in line for line in report.skipped)


def test_server_url_with_space_is_ignored():
    document = _spec({}, servers=[{"url": "http://127.0.0.1:8001/x DELETE http://h/y"}])
    assert "base_url" not in openapi_to_scenario(document).scenario


def test_server_url_with_surrounding_spaces_is_still_accepted():
    document = _spec({}, servers=[{"url": " http://h.example/api/ "}])
    scenario = openapi_to_scenario(document).scenario
    assert scenario["base_url"] == "http://h.example"
    assert all(step["path"].startswith("/api/") for step in scenario["steps"])


def test_later_valid_server_entry_is_used_after_an_invalid_one():
    servers = [{"url": "http://a\nb/"}, {"url": "http://ok.example"}]
    report = openapi_to_scenario(_spec({}, servers=servers))
    assert report.scenario["base_url"] == "http://ok.example"
    assert any("servers[]" in line for line in report.skipped)


BODIES = [
    {"pad": "${randstr(9)}"},
    {"u": "${users.password}"},
    ["${token}"],
    {"${token}": 1},
    {"a": {"b": [{"c": "x ${counter()} y"}]}},
]


@pytest.mark.parametrize("example", BODIES)
def test_body_template_skips_the_operation(example):
    document = _spec({"operationId": "makePet", **_body(example)})
    report = openapi_to_scenario(document, PINNED)
    assert report.scenario["steps"] == []
    assert report.placeholders == []
    reasons = [line for line in report.skipped if "makePet" in line]
    assert len(reasons) == 1 and "body" in reasons[0]
    for fragment in ("randstr", "password", "token", "counter"):
        assert fragment not in reasons[0]
    assert not any("No operations matched" in line for line in report.skipped)


@pytest.mark.parametrize("keyword", ["default", "enum", "const", "example"])
def test_schema_values_with_templates_skip_the_operation(keyword):
    value = ["${users.password}"] if keyword == "enum" else "${users.password}"
    schema = {"type": "object", "properties": {"p": {"type": "string", keyword: value}}}
    body = {"requestBody": {"content": {"application/json": {"schema": schema}}}}
    report = openapi_to_scenario(_spec({"operationId": "op1", **body}), PINNED)
    assert report.scenario["steps"] == []
    assert any("op1" in line and "body" in line for line in report.skipped)


def test_schema_property_name_with_template_skips_the_operation():
    schema = {"type": "object", "properties": {"${randstr(9)}": {"type": "string"}}}
    body = {"requestBody": {"content": {"application/json": {"schema": schema}}}}
    report = openapi_to_scenario(_spec({"operationId": "op2", **body}), PINNED)
    assert report.scenario["steps"] == []
    assert any("op2" in line and "body" in line for line in report.skipped)


def test_body_key_with_template_skips_the_operation():
    report = openapi_to_scenario(_spec({"operationId": "k", **_body({"${x}": 1})}), PINNED)
    assert report.scenario["steps"] == []


def test_header_template_skips_the_operation():
    header = {"name": "X-Trace", "in": "header", "example": "${token}"}
    report = openapi_to_scenario(_spec({"operationId": "h", "parameters": [header]}), PINNED)
    assert report.scenario["steps"] == []
    reasons = [line for line in report.skipped if "header" in line]
    assert len(reasons) == 1 and "h" in reasons[0] and "token" not in reasons[0]


def test_path_key_template_skips_the_operation_without_echoing_it():
    document = _spec({"operationId": "x1"}, path="/x/${randstr(9)}")
    report = openapi_to_scenario(document, PINNED)
    assert report.scenario["steps"] == []
    reasons = [line for line in report.skipped if "path" in line and "${" in line]
    assert len(reasons) == 1
    assert "randstr" not in reasons[0] and "x1" in reasons[0]


def test_path_key_template_without_operation_id_does_not_echo_the_key():
    report = openapi_to_scenario(_spec({}, path="/x/${randstr(9)}"), PINNED)
    assert report.scenario["steps"] == []
    assert not any("randstr" in line for line in report.skipped)
    assert any("GET" in line and "path" in line for line in report.skipped)


def test_skipped_step_leaves_no_placeholders_behind():
    param = {"name": "id", "in": "path", "required": True}
    document = _spec({"operationId": "s", "parameters": [param], **_body({"a": "${x}"})}, "/p/{id}")
    report = openapi_to_scenario(document, PINNED)
    assert report.scenario["steps"] == []
    assert report.placeholders == []


def test_apikey_name_with_template_is_not_templated():
    schemes = {"k": {"type": "apiKey", "in": "header", "name": "${randstr(9)}"}}
    document = _spec({}, components={"securitySchemes": schemes})
    report = openapi_to_scenario(document, PINNED)
    assert "headers" not in report.scenario["steps"][0]
    assert len(report.auth_notes) == 1
    assert "randstr" not in report.auth_notes[0]
    assert "by hand" in report.auth_notes[0]


def test_http_scheme_label_with_template_is_not_templated():
    schemes = {"k": {"type": "http", "scheme": "${x}"}}
    document = _spec({}, components={"securitySchemes": schemes})
    report = openapi_to_scenario(document, PINNED)
    assert "headers" not in report.scenario["steps"][0]
    assert len(report.auth_notes) == 1


@pytest.mark.parametrize("scheme", ["Bearer\r\nprivate", "Bearer\0private", "Bearer private"])
def test_openapi_rejects_crlf_in_security_scheme(scheme):
    document = _spec(
        {},
        components={"securitySchemes": {"bad": {"type": "http", "scheme": scheme}}},
        security=[{"bad": []}],
    )
    report = openapi_to_scenario(document, PINNED)
    (step,) = report.scenario["steps"]
    assert "headers" not in step
    (note,) = report.auth_notes
    assert "scheme" in note and "by hand" in note and "private" not in note


@pytest.mark.parametrize("scheme", ["", 123, "Key"])
def test_raw_http_scheme_must_be_a_token(scheme):
    schemes = {"bad": {"type": "http", "scheme": scheme}}
    report = openapi_to_scenario(_spec({}, components={"securitySchemes": schemes}), PINNED)
    (step,) = report.scenario["steps"]
    assert "headers" not in step


@pytest.mark.parametrize("name", ["X-Key\nprivate", "X-Key:private", False])
def test_invalid_apikey_header_name_is_omitted_from_exports(name):
    schemes = {"key": {"type": "apiKey", "in": "header", "name": name}}
    document = _spec({}, components={"securitySchemes": schemes})
    report = openapi_to_scenario(document, PINNED)
    (step,) = report.scenario["steps"]
    assert "headers" not in step
    for output in (report, openapi_to_url_file(document, PINNED)):
        (note,) = output.auth_notes
        assert "header" in note and "by hand" in note and "private" not in note


@pytest.mark.parametrize(
    "header",
    [
        {"name": "X-Trace private", "required": True},
        {"name": "X-Trace private", "example": "example", "style": "unknown"},
        {"name": "X-Trace", "example": ["first", "private\r\nsecond"]},
        {"name": "X-Trace", "example": "private\0"},
    ],
)
def test_invalid_parameter_header_skips_the_operation(header):
    document = _spec({"operationId": "op", "parameters": [{"in": "header", **header}]})
    report = openapi_to_scenario(document, PINNED)
    assert report.scenario["steps"] == []
    assert report.placeholders == []
    (note,) = report.skipped
    assert "op" in note and "header" in note and "private" not in note


def test_all_operations_skipped_is_not_reported_as_no_match():
    report = openapi_to_scenario(_spec(_body({"a": "${x}"})), PINNED)
    assert report.scenario["steps"] == []
    assert not any("No operations matched" in line for line in report.skipped)


def test_no_operations_at_all_still_says_so():
    report = openapi_to_scenario({"openapi": "3.0.0", "info": {}, "paths": {}}, PINNED)
    assert any("No operations matched" in line for line in report.skipped)


def test_recursive_yaml_alias_body_terminates():
    text = (
        "openapi: 3.0.0\ninfo: {title: t}\npaths:\n  /a:\n    get:\n      operationId: rec\n"
        "      requestBody:\n        content:\n          application/json:\n"
        "            example: &a [*a, '${x}']\n"
    )
    document = yaml.safe_load(text)
    report = openapi_to_scenario(document, PINNED)
    assert report.scenario["steps"] == []
    assert any("rec" in line and "body" in line for line in report.skipped)


def test_recursive_alias_without_template_terminates():
    loop: list = []
    loop.append(loop)
    report = openapi_to_scenario(_spec({"operationId": "r", **_body(loop)}), PINNED)
    assert isinstance(report.scenario["steps"], list)


def test_alias_fan_out_does_not_explode():
    node: object = "leaf"
    for _ in range(40):
        node = [node, node]  # 2**40 paths if every one were walked
    with pytest.raises(SpecError, match="larger than 32 MiB"):  # and at once
        openapi_to_scenario(_spec({"operationId": "fan", **_body(node)}), PINNED)


def test_deeply_nested_body_does_not_raise_recursion_error():
    node: object = "${x}"
    for _ in range(500):
        node = {"a": node}
    report = openapi_to_scenario(_spec({"operationId": "deep", **_body(node)}), PINNED)
    assert report.scenario["steps"] == []
    assert any("deep" in line and "body" in line for line in report.skipped)


def test_invalid_operator_base_url_is_a_spec_error():
    config = OpenApiImportConfig(base_url="http://127.0.0.1:8001\nDELETE http://x/")
    with pytest.raises(SpecError, match="--base-url"):
        openapi_to_scenario(_spec({}), config)


def test_cli_invalid_base_url_exits_64(tmp_path):
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(_spec({})))
    proc = cli("openapi-import", str(spec), "--base-url", "http://h/a b")
    assert proc.returncode == 64, proc.stderr
    assert "--base-url" in proc.stderr


def test_url_file_writer_rejects_a_line_with_whitespace():
    report = openapi_to_scenario(_spec({}), PINNED)
    assert report.scenario["steps"]
    with patch(
        "pywrkr.openapi_import._build_report",
        return_value=type(report)(
            scenario={"base_url": BASE, "steps": [{"name": "n", "method": "GET", "path": "/a\nb"}]}
        ),
    ):
        with pytest.raises(SpecError):
            openapi_to_url_file(_spec({}), PINNED)


def test_randstr_length_is_capped():
    with pytest.raises(ValueError, match="at most 1048576"):
        validate_function_call("randstr", "1048577")


def test_randstr_at_the_cap_is_accepted():
    validate_function_call("randstr", "1048576")
    validate_function_call("randstr", "12")


def test_generated_placeholders_stay_live():
    param = {"name": "widgetId", "in": "path", "required": True}
    uuid_body = {
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["id", "owner"],
                        "properties": {
                            "id": {"type": "string", "format": "uuid"},
                            "owner": {"type": "object", "properties": {}},
                            "user-id": {"type": "string", "example": None},
                        },
                    }
                }
            }
        }
    }
    schemes = {"b": {"type": "http", "scheme": "bearer"}}
    document = _spec(
        {"parameters": [param], **uuid_body},
        "/w/{widgetId}",
        components={"securitySchemes": schemes},
    )
    report = openapi_to_scenario(document, PINNED)
    step = report.scenario["steps"][0]
    assert step["path"] == "/w/${widgetId}"
    assert step["body"]["id"] == "${uuid()}"
    assert step["headers"]["Authorization"] == "Bearer ${token}"
    assert [p.name for p in report.placeholders if p.location == "path"] == ["widgetId"]


def test_generated_object_stub_placeholder_stays_live():
    schema = {"type": "object", "required": ["name"], "properties": {"name": {}}}
    body = {"requestBody": {"content": {"application/json": {"schema": schema}}}}
    step = openapi_to_scenario(_spec(body), PINNED).scenario["steps"][0]
    assert step["body"] == {"name": "${name}"}


def test_generated_body_placeholder_with_odd_property_name_is_sanitised():
    schema = {"type": "object", "required": ["user-id"], "properties": {"user-id": {}}}
    body = {"requestBody": {"content": {"application/json": {"schema": schema}}}}
    step = openapi_to_scenario(_spec(body), PINNED).scenario["steps"][0]
    assert step["body"] == {"user-id": "${user_id}"}


def test_plain_examples_are_unchanged():
    param = {"name": "id", "in": "path", "required": True, "example": "a b"}
    body = _body({"name": "rex", "n": 1})
    document = _spec({"parameters": [param], **body}, "/pets/{id}")
    step = openapi_to_scenario(document, PINNED).scenario["steps"][0]
    assert step["path"] == "/pets/a%20b"
    assert step["body"] == {"name": "rex", "n": 1}


class _Recorder(http.server.ThreadingHTTPServer):
    def __init__(self):
        self.hits: list[str] = []
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits.append(self.command + " " + self.path)  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_DELETE = do_GET

    def log_message(self, *args):
        pass


def test_cli_url_file_for_injection_spec_has_one_line_and_hits_only_the_base(tmp_path):
    first, second = _Recorder(), _Recorder()
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (first, second)]
    for t in threads:
        t.start()
    try:
        evil = f"${{a\nDELETE http://127.0.0.1:{second.server_address[1]}/api/accounts/1\n#}}"
        param = {"name": "id", "in": "path", "required": True, "example": evil}
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps(_spec({"parameters": [param]}, path="/pets/{id}")))
        out = tmp_path / "urls.txt"
        base = f"http://127.0.0.1:{first.server_address[1]}"
        args = _build_openapi_import_parser().parse_args(
            [str(spec), "--format", "url-file", "--base-url", base, "-o", str(out)]
        )
        with patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", io.StringIO()):
            _run_openapi_import(args)
        lines = out.read_text().splitlines()
        assert len(lines) == 1
        assert lines[0].startswith(f"{base}/pets/%24%7Ba%0ADELETE")
        proc = cli("--url-file", str(out), "-n", "3", "-c", "1")
        assert proc.returncode == 0, proc.stderr
    finally:
        for s in (first, second):
            s.shutdown()
            s.server_close()
    assert second.hits == []
    assert first.hits
