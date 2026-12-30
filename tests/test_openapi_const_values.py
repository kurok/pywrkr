"""OpenAPI 3.1 structured constants are exact values for requests."""

import pytest

from pywrkr import openapi_import
from pywrkr.openapi_import import OpenApiImportConfig, SpecError, openapi_to_scenario


def _import(schema=None, parameters=()):
    operation = {
        "parameters": list(parameters),
        "responses": {"200": {"description": "OK"}},
    }
    if schema is not None:
        operation["requestBody"] = {"content": {"application/json": {"schema": schema}}}
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "Widgets", "version": "1"},
        "paths": {"/widgets": {"post": operation}},
    }
    return openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "object", "const": {"id": 7}}, {"id": 7}),
        ({"type": "array", "items": {"type": "string"}, "const": ["x", "y"]}, ["x", "y"]),
    ],
    ids=["object", "array"],
)
def test_a_structured_const_fills_the_request_body(schema, expected):
    report = _import(schema)
    (step,) = report.scenario["steps"]
    assert step["body"] == expected
    assert report.placeholders == []


def test_a_structured_const_fills_a_body_property():
    report = _import(
        {
            "type": "object",
            "required": ["options", "name"],
            "properties": {
                "options": {"const": {"labels": ["red", "blue"], "active": False}},
                "name": {},
            },
        }
    )
    (step,) = report.scenario["steps"]
    assert step["body"] == {
        "options": {"labels": ["red", "blue"], "active": False},
        "name": "${name}",
    }
    assert [placeholder.name for placeholder in report.placeholders] == ["name"]


@pytest.mark.parametrize(
    ("schema", "style", "expected"),
    [
        (
            {"type": "array", "items": {"type": "string"}, "const": ["red", "dark blue"]},
            "form",
            "/widgets?filter=red&filter=dark%20blue",
        ),
        ({"type": "object", "const": {"id": 7}}, "deepObject", "/widgets?filter%5Bid%5D=7"),
        ({"type": "array", "const": []}, "form", "/widgets"),
        ({"type": "object", "const": {}}, "form", "/widgets"),
    ],
    ids=["array", "object", "empty-array", "empty-object"],
)
def test_a_structured_const_fills_a_required_query_parameter(schema, style, expected):
    report = _import(
        parameters=[
            {"in": "query", "name": "filter", "required": True, "style": style, "schema": schema}
        ]
    )
    (step,) = report.scenario["steps"]
    assert step["path"] == expected
    assert report.placeholders == []
    assert report.skipped == []


def test_a_structured_const_obeys_the_body_template_guard():
    report = _import({"const": {"labels": ["${label}"]}})
    assert report.scenario["steps"] == []
    assert report.placeholders == []
    assert any("body contains" in note for note in report.skipped)


def test_a_structured_const_counts_toward_the_example_limit(monkeypatch):
    monkeypatch.setattr(openapi_import, "_MAX_EXAMPLE_DATA", 128)
    with pytest.raises(SpecError, match="the examples for the requests would be larger"):
        _import({"const": {"name": "x" * 200}})
