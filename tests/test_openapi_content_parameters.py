"""A parameter described by `content` has its example there."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from pywrkr.openapi_import import openapi_to_scenario

VALUE = {"a": 1}


def _import(param):
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h.test"}],
        "paths": {
            "/x": {"get": {"parameters": [{"name": "f", "in": "query", **param}], "responses": {}}}
        },
    }
    report = openapi_to_scenario(spec)
    return report.scenario["steps"][0]["path"], report.placeholders


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize(
    "media",
    [
        {"example": VALUE},
        {"examples": {"one": {"value": VALUE}}},
        {"schema": {"type": "object", "example": VALUE}},
    ],
)
def test_content_example_is_used(media, required):
    path, placeholders = _import({"required": required, "content": {"application/json": media}})
    assert placeholders == []
    assert json.loads(parse_qs(urlsplit(path).query)["f"][0]) == VALUE


def test_control_schema_parameter():
    assert _import({"schema": {"type": "string", "example": "v"}}) == ("/x?f=v", [])


@pytest.mark.parametrize(
    ("media_type", "media", "written"),
    [
        ("application/json", {"example": "a b"}, "?f=%22a%20b%22"),
        ("application/json", {"example": "[1]", "schema": {"type": "array"}}, "?f=%5B1%5D"),
        ("application/vnd.x+json; v=1", {"example": [1]}, "?f=%5B1%5D"),
        ("application/json", {"schema": {"type": "integer", "default": 3}}, "?f=3"),
        ("text/plain", {"example": "a b"}, "?f=a%20b"),
        ("application/json", {"example": None}, ""),
        ("application/json", {"schema": {"type": "object"}}, ""),
        ("application/json", {}, ""),
    ],
)
def test_how_the_value_is_written(media_type, media, written):
    assert _import({"content": {media_type: media}}) == ("/x" + written, [])


@pytest.mark.parametrize("media", [{}, {"example": None}, {"schema": {"type": "object"}}])
def test_a_required_one_without_a_value_is_a_placeholder(media):
    path, placeholders = _import({"required": True, "content": {"application/json": media}})
    assert path == "/x?f=${f}" and len(placeholders) == 1


@pytest.mark.parametrize("content", [None, {}, [], {"application/json": None}])
def test_malformed_content_counts_as_no_value(content):
    assert _import({"content": content}) == ("/x", [])


def _steps(path, param):
    return openapi_to_scenario(
        {
            "openapi": "3.0.3",
            "servers": [{"url": "http://h.test"}],
            "paths": {path: {"get": {"operationId": "op", "parameters": [param]}}},
        }
    )


def test_in_a_header_and_in_the_path():
    content = {"application/json": {"example": {"a": 1}}}
    header = _steps("/x", {"name": "X-F", "in": "header", "content": content})
    assert json.loads(header.scenario["steps"][0]["headers"]["X-F"]) == VALUE
    path = _steps("/x/{f}", {"name": "f", "in": "path", "required": True, "content": content})
    assert path.scenario["steps"][0]["path"] == "/x/%7B%22a%22%3A%201%7D"


def test_another_media_type_is_named_in_the_report():
    content = {"application/xml": {"example": {"a": 1}}}
    report = _steps("/x", {"name": "f", "in": "query", "content": content})
    (line,) = report.skipped
    assert line.startswith("op: query parameter `f`: application/xml is not a JSON type")


@pytest.mark.parametrize(
    "own", [{"example": VALUE}, {"examples": {"a": {"value": VALUE}}}, {"default": VALUE}]
)
@pytest.mark.parametrize("media", [{}, {"schema": {"type": "object"}}, {"example": None}])
def test_a_value_of_the_parameter_itself_still_counts(own, media):
    path, placeholders = _import({"required": True, "content": {"application/json": media}, **own})
    assert json.loads(parse_qs(urlsplit(path).query)["f"][0]) == VALUE and placeholders == []
