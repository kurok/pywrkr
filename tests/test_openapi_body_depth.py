"""Nested optional models (pydantic's `Model | None`) are filled at every level."""

import json

import pytest

from pywrkr.openapi_import import (
    OpenApiImportConfig,
    Operation,
    _body_value,
    openapi_to_scenario,
)


def _schema(levels):
    properties = {"id": {"type": "integer", "example": 7}, "note": {"type": "string"}}
    if levels > 1:
        properties["child"] = {"anyOf": [_schema(levels - 1), {"type": "null"}]}
    return {"type": "object", "required": ["id"], "properties": properties}


def _expected(levels):
    body = {"id": 7, "note": "string"}
    if levels > 1:
        body["child"] = _expected(levels - 1)
    return body


def _import(levels):
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h.test"}],
        "paths": {
            "/x": {
                "post": {
                    "requestBody": {"content": {"application/json": {"schema": _schema(levels)}}}
                }
            }
        },
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
    return report.scenario["steps"][0]["body"], [p.name for p in report.placeholders]


@pytest.mark.parametrize("levels", [5, 6])
def test_deep_optional_models(levels):
    assert _import(levels) == (_expected(levels), [])


@pytest.mark.parametrize("levels", [1, 4])
def test_control_fewer_levels(levels):
    assert _import(levels) == (_expected(levels), [])


def _body(schemas, schema):
    spec = {
        "openapi": "3.1.0",
        "servers": [{"url": "http://h.test"}],
        "components": {"schemas": schemas},
        "paths": {
            "/x": {"post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}
        },
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
    return report.scenario["steps"][0]["body"]


def _depth(body, key):
    return 0 if not isinstance(body, dict) or key not in body else 1 + _depth(body[key], key)


@pytest.mark.parametrize("width", [1, 6])
def test_a_model_inside_itself_is_not_nested_deeper_than_before(width):
    """Six references per level would otherwise give more than a million objects."""
    ref = {"$ref": "#/components/schemas/Node"}
    child = {"anyOf": [ref, {"type": "null"}]}
    node = {"type": "object", "properties": {f"c{i}": child for i in range(width)}}
    assert _depth(_body({"Node": node}, ref), "c0") == 4


def test_a_long_row_of_options_ends():
    schema = {"type": "string", "example": "deep"}
    for _ in range(100):
        schema = {"anyOf": [schema]}
    assert _body({}, {"type": "object", "properties": {"p": schema}}) == {}


def test_the_limit_for_plain_models_is_the_same():
    schema = {"type": "string", "example": "deep"}
    for _ in range(12):
        schema = {"type": "object", "properties": {"p": schema}}
    assert _depth(_body({}, schema), "p") == 8


def _ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def _optional(name):
    return {"anyOf": [_ref(name), {"type": "null"}]}


def _all_to_all(count, wrap=_optional):
    names = [f"M{i}" for i in range(count)]
    return {
        name: {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "example": 1},
                **{other.lower(): wrap(other) for other in names if other != name},
            },
        }
        for name in names
    }


def _layers(count, width):
    """Each model refers to the next one only, so nothing is inside itself."""
    return {
        f"M{i}": {
            "type": "object",
            "properties": {"id": {"type": "integer", "example": 1}}
            | {f"p{j}": _optional(f"M{i + 1}") for j in range(width if i + 1 < count else 0)},
        }
        for i in range(count)
    }


def _entities(count):
    """``allOf: [Entity]`` with direct references beside it."""
    schemas = _all_to_all(count, _ref)
    for schema in schemas.values():
        schema["allOf"] = [_ref("E")]
    return {"E": {"type": "object", "properties": {"id": {"example": 1}}}, **schemas}


def _pets(width):
    pet = {"oneOf": [_ref("Dog")], "properties": {f"p{i}": _ref("M0") for i in range(width)}}
    return {"M0": pet, "Dog": {"allOf": [_ref("M0")], "properties": {"bark": {"example": 1}}}}


@pytest.mark.parametrize(
    "schemas",
    [_all_to_all(9), _layers(9, 6), _entities(7), _pets(5)],
    ids=["all-to-all", "layers", "entities", "pets"],
)
def test_models_that_refer_to_each_other_do_not_stop_the_import(schemas):
    """Filled completely, each of these bodies is over the limit for the whole import."""
    operation = {"post": {"requestBody": {"content": {"application/json": {"schema": _ref("M0")}}}}}
    spec = {
        "openapi": "3.1.0",
        "servers": [{"url": "http://h.test"}],
        "components": {"schemas": schemas},
        "paths": {f"/x{i}": operation for i in range(60)},
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
    assert len(report.scenario["steps"]) == 60
    assert sum("is very large" in line for line in report.skipped) == 60
    assert len(json.dumps(report.scenario)) < 8 * 1024 * 1024


def test_a_large_example_is_complete():
    text = "x" * 300_000
    spec_body = _body({}, {"type": "object", "properties": {"t": {"example": text}}})
    assert spec_body == {"t": text}
    operation = Operation("POST", "/x", body={"schema": {"example": text}})
    assert _body_value(operation, {"openapi": "3.1.0"}) == (text, True, True)


def test_a_body_over_the_limit_keeps_its_own_properties_at_the_top():
    """And everything that the fill without them has: the sixth level of ``deep``."""
    schemas = _entities(7)
    deep = {"type": "string", "example": "here"}
    for _ in range(6):
        deep = {"type": "object", "properties": {"deep": deep}}
    schemas["E"]["properties"]["deep"] = deep
    body = _body(schemas, _ref("M0"))
    assert body["id"] == 1 and body["m1"]["id"] == 1 and body["m6"]["m1"]["id"] == 1
    assert _depth(body, "deep") == 7


def test_a_wide_body_has_every_property():
    properties = {f"p{i}": {"type": "integer"} for i in range(20_000)}
    assert len(_body({}, {"type": "object", "properties": properties})) == 20_000
