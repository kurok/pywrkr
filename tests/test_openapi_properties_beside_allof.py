"""An object's own properties apply also when it has an allOf."""

import pytest

from pywrkr.openapi_import import _FORMAT_STUBS, OpenApiImportConfig, openapi_to_scenario

BASE = {"type": "object", "properties": {"kind": {"type": "string", "example": "cat"}}}
OWN = {
    "type": "object",
    "required": ["name"],
    "properties": {"name": {"type": "string", "example": "Tom"}},
}


def _import(schema):
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h.test"}],
        "components": {"schemas": {"Base": BASE}},
        "paths": {
            "/x": {"post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}
        },
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
    return report.scenario["steps"][0]["body"]


def test_own_properties_beside_all_of():
    body = _import({"allOf": [{"$ref": "#/components/schemas/Base"}], **OWN})
    assert body.get("name") == "Tom"


def test_control_without_all_of():
    assert _import(OWN) == {"name": "Tom"}


def test_control_only_all_of():
    assert _import({"allOf": [{"$ref": "#/components/schemas/Base"}]}) == {"kind": "cat"}


@pytest.mark.parametrize("key", ["anyOf", "oneOf"])
def test_options_that_only_say_what_is_required(key):
    assert _import({key: [{"required": ["name"]}, {"required": ["id"]}], **OWN}) == {"name": "Tom"}


def test_a_given_value_wins_over_a_stand_in():
    def body(own):
        base = {"$ref": "#/components/schemas/Base"}
        return _import({"allOf": [base], "required": ["kind"], "properties": {"kind": own}})

    assert body({"type": "string"}) == {"kind": "cat"}
    assert body({}) == {"kind": "cat"}
    assert body({"type": "string", "example": "dog"}) == {"kind": "dog"}
    assert BASE["properties"]["kind"]["example"] == "cat"


def test_the_example_of_an_option_is_not_changed():
    example = {"kind": "cat"}
    option = {"type": "object", "example": example}
    assert _import({"allOf": [option], **OWN}) == {"kind": "cat", "name": "Tom"}
    assert example == {"kind": "cat"}


def test_an_option_that_is_no_object_stays():
    assert _import({"oneOf": [{"type": "array", "example": [1]}], **OWN}) == [1]


def test_properties_beside_options_at_two_levels():
    inner = {"allOf": [{"$ref": "#/components/schemas/Base"}], **OWN}
    extra = {"properties": {"age": {"type": "integer", "example": 3}}}
    assert _import({"allOf": [inner], **extra}) == {"kind": "cat", "name": "Tom", "age": 3}


@pytest.mark.parametrize(
    ("base", "own", "expected"),
    [
        ({"type": "object"}, {"properties": {"id": {"example": 5}}}, {"id": 5}),
        (
            {"properties": {"zip": {"type": "string"}, "no": {"example": 7}}},
            {"properties": {"street": {"example": "Main"}, "no": {"type": "integer"}}},
            {"zip": "string", "street": "Main", "no": 7},
        ),
        ({"type": "array"}, {"type": "array", "items": {"enum": ["A"]}}, ["A"]),
        ({}, {"type": "string"}, "string"),
        ({"type": "string"}, {"type": "string", "format": "date"}, "2024-01-01"),
        ({"example": [1]}, {"type": "array"}, [1]),
    ],
)
def test_a_property_in_both_has_what_either_of_them_gives(base, own, expected):
    option = {"type": "object", "required": ["p"], "properties": {"p": base}}
    body = _import({"allOf": [option], "properties": {"p": own}})
    if expected == "2024-01-01":
        assert body["p"] == _FORMAT_STUBS["date"]
    else:
        assert body == {"p": expected}


def test_a_parameter_gets_no_stand_ins():
    option = {"type": "object", "example": {"a": 1}}
    schema = {
        "allOf": [option],
        "required": ["c"],
        "properties": {"b": {"type": "string"}, "c": {}},
    }
    spec = {
        "openapi": "3.0.3",
        "servers": [{"url": "http://h.test"}],
        "paths": {"/x": {"get": {"parameters": [{"name": "q", "in": "query", "schema": schema}]}}},
    }
    assert openapi_to_scenario(spec).scenario["steps"][0]["path"] == "/x?a=1"


def test_a_null_constant_beside_all_of_wins_over_a_stand_in():
    """A null from the spec is a value, so the type stub of the other part does not replace it."""
    nullable = {"type": ["string", "null"]}
    base = {"type": "object", "properties": {"closed": nullable, "other": nullable}}
    own = {"properties": {"closed": {**nullable, "const": None}}}
    assert _import({"allOf": [base], **own}) == {"closed": None, "other": "string"}
