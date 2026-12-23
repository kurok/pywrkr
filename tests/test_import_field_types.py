"""An empty key counts as empty and a wrong type is one line and exit 64 (#740)."""

from __future__ import annotations

import copy
import json

import pytest

from pywrkr.har_import import HarImportConfig, convert_har
from pywrkr.openapi_import import OpenApiImportConfig, SpecError, convert_openapi
from tests.test_usage_exit_code import cli

METHODS = ("GET", "POST", "TRACE")
HEAD = "openapi: 3.0.0\nservers: [{url: 'http://h.test'}]\n"
SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "t"},
    "servers": [{"url": "http://{r}.test/v1", "variables": {"r": {"default": "h"}}}],
    "security": [{"b": []}],
    "components": {
        "securitySchemes": {
            "b": {"type": "http", "scheme": "bearer"},
            "k": {"type": "apiKey", "in": "header", "name": "X-K"},
        },
        "schemas": {
            "W": {
                "type": "object",
                "required": ["u"],
                "properties": {"u": {}, "l": {"type": "array", "items": {"enum": ["a"]}}},
            }
        },
    },
    "paths": {
        "/a/{id}": {
            "parameters": [{"name": "id", "in": "path", "schema": {"type": "string"}}],
            "get": {
                "operationId": "g",
                "tags": ["a"],
                "security": [{"k": []}],
                "parameters": [{"name": "q", "in": "query", "example": ["a", 1]}],
                "responses": {"200": {}},
            },
            "post": {
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/W"},
                            "examples": {"one": {"value": None}},
                        }
                    }
                }
            },
            "trace": {"operationId": "t"},
        }
    },
}
HAR = {
    "log": {
        "entries": [
            {
                "startedDateTime": "2026-01-01T00:00:00Z",
                "time": 5,
                "request": {
                    "method": "POST",
                    "url": "http://h.test/a?q=1",
                    "headers": [{"name": "X-A", "value": "1"}],
                    "postData": {"mimeType": "text/plain", "text": "a", "params": []},
                },
                "response": {"status": 200},
            }
        ]
    }
}
VALUES = [None, True, 7, 1.5, float("inf"), "", "x", [], [None], [[]], [{}], {}, {"a": None}]


def _replaced(node, value):
    """Copies of *node*, each with another part of it replaced by *value*."""
    yield value
    for key in node if isinstance(node, dict) else range(len(node) if type(node) is list else 0):
        for part in _replaced(node[key], value):
            changed = copy.copy(node)
            changed[key] = part
            yield changed


@pytest.mark.parametrize("fmt", ["scenario", "url-file"])
@pytest.mark.parametrize("value", VALUES, ids=repr)
def test_any_type_in_any_field(value, fmt, tmp_path):
    path = tmp_path / "in.json"
    for spec in _replaced(SPEC, value):
        path.write_text(json.dumps(spec))
        try:
            convert_openapi(str(path), None, fmt, OpenApiImportConfig(methods=METHODS))
        except SpecError as exc:
            assert "\n" not in str(exc)
    for har in _replaced(HAR, value):
        path.write_text(json.dumps(har))
        try:
            convert_har(str(path), None, fmt, HarImportConfig(preserve_headers=True))
        except ValueError as exc:
            assert "\n" not in str(exc)


def _yaml(tmp_path, body: str, head: str = HEAD) -> str:
    path = tmp_path / "spec.yaml"
    path.write_text(head + body)
    return str(path)


def _steps(path: str) -> list[dict]:
    content, _ = convert_openapi(path, config=OpenApiImportConfig(methods=METHODS))
    return json.loads(content)["steps"]


def test_empty_yaml_keys_count_as_empty(tmp_path):
    path = _yaml(
        tmp_path,
        """\
components:
security:
tags:
paths:
  /a:
    parameters:
    get:
      operationId:
      tags:
      parameters:
      security:
      requestBody:
      responses:
""",
    )
    done = cli("openapi-import", path)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["steps"] == [{"name": "GET /a", "path": "/a", "method": "GET"}]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("paths: {/a: {get: {parameters: 5}}}", "GET /a: `parameters` must be a list, got int"),
        ("paths: {/a: {parameters: x, get: {}}}", "/a: `parameters` must be a list, got str"),
        ("paths: {/a: {get: {tags: x}}}", "GET /a: `tags` must be a list, got str"),
        ("paths: {/a: {get: {requestBody: x}}}", "GET /a: `requestBody` must be an object"),
        ("components: [x]\npaths: {/a: {get: {}}}", "`components` must be an object, got list"),
        ("components: {x: 5}\npaths: {/a: {$ref: '#/components/x'}}", "must be an object, got int"),
        ("paths: {/a: {get: {summary: !!int 'abc'}}}", "line 3, column 29: the value is not a"),
        ("paths: {/a: {get: {summary: !!bool 'abc'}}}", "the value is not a valid bool"),
        ("paths: {/a: {get: {summary: 0x_}}}", "the value is not a valid int"),
        (
            "paths: {/a: {get: {requestBody: {content: {application/json: {example: &a [*a]}}}}}}",
            "the generated scenario cannot be loaded",
        ),
    ],
)
def test_a_wrong_type_is_one_line(body, message, tmp_path):
    done = cli("openapi-import", _yaml(tmp_path, body))
    assert done.returncode == 64
    assert message in done.stderr
    assert done.stderr.startswith("Error: ") and done.stderr.count("\n") == 1


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b'{"openapi": "3.0.0", "info": "caf\xe9"}', "not UTF-8 text"),
        (b"[" * 200_000 + b"]" * 200_000, "nested too deeply"),
        (b'{"openapi": ' + b"9" * 5_000 + b"}", "too many digits"),
        (
            b'{"openapi": "3.0.0", "servers": [{"url": "http://h"}], "paths": {"/a": {"get": '
            b'{"parameters": [{"name": "q", "example": "\\ud800"}]}}}}',
            "surrogates not allowed",
        ),
    ],
)
def test_a_document_that_cannot_be_read(content, message, tmp_path):
    path = tmp_path / "spec.json"
    path.write_bytes(content)
    done = cli("openapi-import", str(path))
    assert done.returncode == 64
    assert message in done.stderr
    assert "Traceback" not in done.stderr


def test_a_url_that_cannot_be_written_leaves_no_file(tmp_path):
    spec, out = tmp_path / "spec.json", tmp_path / "urls.txt"
    server = {"url": "http://h/{v}", "variables": {"v": {"default": "\ud800"}}}
    document = {"openapi": "3.0.0", "servers": [server], "paths": {"/a": {"get": {}}}}
    spec.write_text(json.dumps(document))
    with pytest.raises(SpecError, match="step 1"):
        convert_openapi(str(spec), str(out), "url-file")
    assert not out.exists()


def test_yaml_values_and_keys_stay_the_text_that_was_written(tmp_path):
    body = """\
paths:
  /a:
    post:
      requestBody:
        content:
          application/json:
            schema:
              properties:
                on: {example: !!timestamp 2026-01-02}
                404: {example: !!binary aGk=}
                2026-01-02: {example: !!set {a, b}}
      responses:
        200: {description: ok}
"""
    (step,) = _steps(_yaml(tmp_path, body))
    assert step["body"] == {"on": "2026-01-02", "404": "aGk=", "2026-01-02": {"a": None, "b": None}}


def test_yaml_merge_keys_still_work(tmp_path):
    body = "x: &x {parameters: [{name: q, example: 1}]}\npaths: {/a: {get: {<<: *x, tags: [a]}}}"
    assert _steps(_yaml(tmp_path, body))[0]["path"] == "/a?q=1"


@pytest.mark.parametrize("command", ["har-import", "openapi-import"])
@pytest.mark.parametrize("error", [AttributeError, KeyError, OverflowError, RecursionError])
def test_both_commands_have_a_last_line_of_defence(command, error, monkeypatch, capsys):
    from pywrkr import main as cli_main

    def fail(*args, **kwargs):
        raise error("boom")

    monkeypatch.setattr(cli_main, "convert_har", fail)
    monkeypatch.setattr(cli_main, "convert_openapi", fail)
    monkeypatch.setattr("sys.argv", ["pywrkr", command, "in.json"])
    with pytest.raises(SystemExit) as exit_info:
        cli_main.main()
    assert exit_info.value.code == 64
    err = capsys.readouterr().err
    assert err.startswith("Error: in.json: a field has an unexpected type or value")
    assert err.count("\n") == 1
