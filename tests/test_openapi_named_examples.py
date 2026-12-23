"""openapi-import uses the "examples" map of parameters and bodies (#717)."""

import pytest

from pywrkr.openapi_import import OpenApiImportConfig, openapi_to_scenario

BODY_SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "qty": {"type": "integer"}},
}
STUB = {"name": "string", "qty": 1}
BOOK = {"name": "Book", "qty": 3}


def _import(operation, method="get", path="/items", components=None):
    spec = {
        "openapi": "3.0.0",
        "paths": {path: {method: {"operationId": "op", "responses": {}, **operation}}},
        "components": components or {},
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("GET", "POST")))
    return report.scenario["steps"], report


def _param(examples, location="query", **extra):
    param = {"name": "status", "in": location, "required": True, "schema": {"type": "string"}}
    return {"parameters": [{**param, "examples": examples, **extra}]}


def _body(examples, schema=BODY_SCHEMA, **extra):
    media = {"schema": schema, "examples": examples, **extra}
    return {"requestBody": {"content": {"application/json": media}}}


def test_a_parameter_in_each_place():
    examples = {"open": {"value": "op en"}, "closed": {"value": "closed"}}
    (step,), report = _import(_param(examples))
    assert step["path"] == "/items?status=op%20en"
    assert report.placeholders == []
    (step,), _ = _import(_param(examples, "path"), path="/items/{status}")
    assert step["path"] == "/items/op%20en"
    (step,), _ = _import(_param(examples, "header"))
    assert step["headers"]["status"] == "op en"


def test_a_body():
    (step,), report = _import(_body({"book": {"value": BOOK}}), "post")
    assert step["body"] == BOOK
    assert report.placeholders == []


def test_example_wins():
    (step,), _ = _import(_param({"a": {"value": "map"}}, example="own"))
    assert step["path"] == "/items?status=own"
    (step,), _ = _import(_body({"a": {"value": BOOK}}, example={"name": "own"}), "post")
    assert step["body"] == {"name": "own"}


def test_examples_win_over_the_schema():
    schema = {"type": "string", "default": "d", "enum": ["d"]}
    (step,), _ = _import(_param({"a": {"value": "map"}}, schema=schema))
    assert step["path"] == "/items?status=map"


def test_a_ref_is_followed():
    components = {"examples": {"Book": {"value": BOOK}}}
    ref = {"$ref": "#/components/examples/Book"}
    (step,), _ = _import(_body({"b": ref}), "post", components=components)
    assert step["body"] == BOOK


@pytest.mark.parametrize(
    "unusable",
    [
        {"externalValue": "http://example.test/book.json"},
        {"$ref": "#/components/examples/Missing"},
        {"value": None},
        "text",
        None,
    ],
)
def test_an_entry_without_a_value_is_passed_over(unusable):
    (step,), _ = _import(_body({"a": unusable, "b": {"value": BOOK}}), "post")
    assert step["body"] == BOOK
    (step,), _ = _import(_body({"a": unusable}), "post")
    assert step["body"] == STUB
    (step,), report = _import(_param({"a": unusable}))
    assert step["path"] == "/items?status=${status}"
    assert len(report.placeholders) == 1


def test_null_is_sent_where_the_schema_allows_it():
    (step,), _ = _import(_body({"a": {"value": None}}, {**BODY_SCHEMA, "nullable": True}), "post")
    assert step["body"] == "null"


@pytest.mark.parametrize("examples", [[], {}, ["x"], "x", None])
def test_other_shapes_count_as_not_given(examples):
    (step,), _ = _import(_body(examples), "post")
    assert step["body"] == STUB


def test_a_template_in_an_example_stays_data():
    steps, report = _import(_body({"a": {"value": {"name": "${uuid()}"}}}), "post")
    assert steps == []
    assert any("template" in line for line in report.skipped)
    (step,), _ = _import(_param({"a": {"value": "${id}"}}))
    assert "${" not in step["path"]
