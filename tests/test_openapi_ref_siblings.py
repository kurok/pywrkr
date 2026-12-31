"""In OpenAPI 3.1 a schema may have keywords next to $ref, and they apply."""

import pytest

from pywrkr.openapi_import import (
    OpenApiImportConfig,
    _resolve_schema,
    _schema_value,
    openapi_to_scenario,
)

SCHEMAS = {
    "Color": {"type": "string", "enum": ["red", "green"]},
    "Text": {"type": "string"},
}


def _import(schema, version="3.1.0", required=False):
    spec = {
        "openapi": version,
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h.test"}],
        "components": {"schemas": SCHEMAS},
        "paths": {
            "/x": {
                "post": {
                    "parameters": [
                        {"name": "q", "in": "query", "required": required, "schema": schema}
                    ],
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"type": "object", "properties": {"q": schema}}
                            }
                        }
                    },
                }
            }
        },
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
    step = report.scenario["steps"][0]
    return step["path"], step["body"]["q"], report.placeholders


def test_default_next_to_ref_wins_over_the_enum_of_the_target():
    # What FastAPI/pydantic write for `color: Color = Color.green`.
    path, body, _ = _import({"$ref": "#/components/schemas/Color", "default": "green"})
    assert (path, body) == ("/x?q=green", "green")


@pytest.mark.parametrize("extra", [{"default": "v"}, {"examples": ["v"]}, {"example": "v"}])
def test_value_next_to_ref_is_not_reported_as_missing(extra):
    schema = {"$ref": "#/components/schemas/Text", **extra}
    path, body, placeholders = _import(schema, required=True)
    assert (path, body, placeholders) == ("/x?q=v", "v", [])


def test_control_all_of_form_of_the_same_schema():
    schema = {"allOf": [{"$ref": "#/components/schemas/Color"}], "default": "green"}
    assert _import(schema)[:2] == ("/x?q=green", "green")


def test_control_siblings_are_ignored_in_3_0():
    schema = {"$ref": "#/components/schemas/Color", "default": "green"}
    assert _import(schema, version="3.0.3")[:2] == ("/x?q=red", "red")


def _value(schema, version="3.1.0", **schemas):
    spec = {"openapi": version, "components": {"schemas": {**SCHEMAS, **schemas}}}
    return _schema_value(schema, spec)


REF = {"$ref": "#/components/schemas/Target"}


@pytest.mark.parametrize(
    ("beside", "target", "expected"),
    [
        # The closest value wins, whatever its key is.
        ({"default": "near"}, {"type": "string", "example": "far"}, ("near", True)),
        ({"enum": ["near"]}, {"type": "string", "example": "far"}, ("near", True)),
        ({"const": "near"}, {"type": "string", "default": "far"}, ("near", True)),
        # Text about the schema changes nothing.
        ({"description": "d", "title": "t"}, {"type": "string", "default": "far"}, ("far", True)),
        # A null that the schema does not allow counts as not given.
        ({"default": None}, {"type": "string", "default": "far"}, ("far", True)),
        ({"default": None}, {"type": ["string", "null"], "default": "far"}, (None, True)),
        ({"examples": [None, "near"]}, {"type": "string"}, ("near", True)),
        # Other keys fill gaps, and do not replace what the target says.
        ({"type": "integer"}, {}, (1, False)),
        ({"type": "integer"}, {"type": "string"}, ("string", False)),
        ({"allOf": [{"type": "integer"}]}, {"type": "string"}, ("string", False)),
    ],
)
def test_what_applies_next_to_a_ref(beside, target, expected):
    assert _value({**REF, **beside}, Target=target) == expected


def test_properties_next_to_a_ref_are_added():
    target = {"type": "object", "properties": {"a": {"const": 1}, "b": {"const": 2}}}
    beside = {"properties": {"b": {"const": 3}, "c": {}}, "required": ["c"]}
    assert _value({**REF, **beside}, Target=target)[0] == {"a": 1, "b": 3, "c": "${c}"}


def test_a_chain_of_refs_uses_the_closest_value():
    middle = {"$ref": "#/components/schemas/Text", "default": "middle"}
    assert _value(REF, Target=middle) == ("middle", True)
    assert _value({**REF, "default": "near"}, Target=middle) == ("near", True)
    assert _value(REF, version="3.0.3", Target=middle) == ("string", False)


def test_a_cycle_with_siblings_ends():
    assert _value({**REF, "title": "t"}, Target={**REF, "title": "u"}) == (None, False)


def test_text_next_to_a_ref_does_not_copy_the_target():
    """One copy per reference would take seconds for a large shared schema."""
    target = {"type": "string", "default": "far"}
    spec = {"openapi": "3.1.0", "components": {"schemas": {"Target": target}}}
    assert _resolve_schema({**REF, "description": "d"}, spec)[0] is target
    assert target == {"type": "string", "default": "far"}
    merged, _ = _resolve_schema({**REF, "format": "date"}, spec)
    assert merged == {**target, "format": "date"} and "format" not in target
