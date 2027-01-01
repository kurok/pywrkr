"""A null that the spec gives for a nested value is sent as null (#680)."""

from __future__ import annotations

import pytest

from pywrkr.openapi_import import OpenApiImportConfig, openapi_to_scenario

NULLABLE = {"type": ["string", "null"]}


def _body(schema, components=None):
    """The generated body, and the names that the report asks for."""
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "components": {"schemas": components or {}},
        "paths": {
            "/a": {
                "post": {
                    "requestBody": {"content": {"application/json": {"schema": schema}}},
                    "responses": {},
                }
            }
        },
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
    (step,) = report.scenario["steps"]
    return step["body"], [placeholder.name for placeholder in report.placeholders]


def _object(subschema, required=True):
    return {
        "type": "object",
        "required": ["closedAt"] if required else [],
        "properties": {"closedAt": subschema, "other": {"type": "integer", "example": 2}},
    }


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize(
    "subschema",
    [
        {**NULLABLE, "example": None},
        {**NULLABLE, "examples": [None]},
        {**NULLABLE, "default": None},
        {**NULLABLE, "const": None},
        {**NULLABLE, "enum": [None, "x"]},
        {"type": "string", "nullable": True, "example": None},  # OpenAPI 3.0
        {"anyOf": [{"type": "string"}, {"type": "null"}], "example": None},
        {"$ref": "#/components/schemas/Closed"},
        {"type": "null"},
    ],
)
def test_a_given_null_is_sent(subschema, required):
    components = {"Closed": {**NULLABLE, "example": None}}
    body, asked = _body(_object(subschema, required), components)
    assert body == {"closedAt": None, "other": 2}
    assert asked == []


def test_null_deeper_in_the_body():
    inner = _object({**NULLABLE, "example": None})
    schema = {
        "type": "object",
        "properties": {
            "ticket": inner,
            "history": {"type": "array", "items": inner},
            "notes": {"type": "array", "items": {**NULLABLE, "example": None}},
        },
    }
    value = {"closedAt": None, "other": 2}
    assert _body(schema) == ({"ticket": value, "history": [value], "notes": [None]}, [])


@pytest.mark.parametrize("subschema", [{}, {"description": "no type"}, {"type": "unknown"}])
def test_a_value_that_is_not_given_is_still_asked_for(subschema):
    assert _body(_object(subschema)) == ({"closedAt": "${closedAt}", "other": 2}, ["closedAt"])
    assert _body(_object(subschema, required=False)) == ({"other": 2}, [])


@pytest.mark.parametrize(
    ("subschema", "value"),
    [
        ({"type": "integer", "example": None, "default": 5}, 5),
        ({"type": "string", "enum": [None, "x"]}, "x"),
        ({"type": "integer", "example": None}, 1),  # the type stub
        ({"type": "integer", "const": None}, 1),
    ],
)
def test_a_null_that_the_schema_forbids_is_not_an_example(subschema, value):
    assert _body(_object(subschema)) == ({"closedAt": value, "other": 2}, [])
