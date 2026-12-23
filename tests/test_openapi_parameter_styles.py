"""Array and object parameters are written by ``style`` and ``explode`` (#687)."""

from __future__ import annotations

import json
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest

from pywrkr.openapi_import import OpenApiImportConfig, openapi_to_scenario, openapi_to_url_file

COLORS = ["blue", "black", "brown"]
RGB = {"R": 100, "G": 200}


def _report(convert, path, *parameters):
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h"}],
        "paths": {path: {"get": {"parameters": list(parameters), "responses": {}}}},
    }
    return convert(spec, OpenApiImportConfig())


def _import(where, value, **param):
    """The generated step for one parameter named ``color``, and the import notes."""
    parameter = {"in": where, "name": "color", "example": value, "required": True, **param}
    path = "/w/{color}" if where == "path" else "/w"
    report = _report(openapi_to_scenario, path, parameter)
    (step,) = report.scenario["steps"]
    return step, report.skipped


def test_the_reported_parameter():
    parameter = {
        "in": "query",
        "name": "tag",
        "schema": {"type": "array", "items": {"type": "string"}},
        "example": ["red", "blue"],
    }
    report = _report(openapi_to_scenario, "/widgets", parameter)
    assert report.scenario["steps"][0]["path"] == "/widgets?tag=red&tag=blue"
    assert report.skipped == []
    urls = _report(openapi_to_url_file, "/widgets", parameter).scenario["_url_file"]
    assert urls == "http://h/widgets?tag=red&tag=blue\n"


# The table of style examples in the OpenAPI specification, with its values.
@pytest.mark.parametrize(
    ("where", "style", "explode", "scalar", "array", "obj"),
    [
        ("path", "matrix", False, ";color=blue", ";color=blue,black,brown", ";color=R,100,G,200"),
        (
            "path",
            "matrix",
            True,
            ";color=blue",
            ";color=blue;color=black;color=brown",
            ";R=100;G=200",
        ),
        ("path", "label", False, ".blue", ".blue,black,brown", ".R,100,G,200"),
        ("path", "label", True, ".blue", ".blue.black.brown", ".R=100.G=200"),
        ("path", "simple", False, "blue", "blue,black,brown", "R,100,G,200"),
        ("path", "simple", True, "blue", "blue,black,brown", "R=100,G=200"),
        ("header", "simple", False, "blue", "blue,black,brown", "R,100,G,200"),
        ("header", "simple", True, "blue", "blue,black,brown", "R=100,G=200"),
        ("query", "form", False, "color=blue", "color=blue,black,brown", "color=R,100,G,200"),
        ("query", "form", True, "color=blue", "color=blue&color=black&color=brown", "R=100&G=200"),
        (
            "query",
            "spaceDelimited",
            False,
            "color=blue",
            "color=blue%20black%20brown",
            "color=R%20100%20G%20200",
        ),
        (
            "query",
            "pipeDelimited",
            False,
            "color=blue",
            "color=blue%7Cblack%7Cbrown",
            "color=R%7C100%7CG%7C200",
        ),
        ("query", "deepObject", True, None, None, "color%5BR%5D=100&color%5BG%5D=200"),
    ],
)
def test_every_style_of_the_specification(where, style, explode, scalar, array, obj):
    for value, expected in (("blue", scalar), (COLORS, array), (RGB, obj)):
        if expected is None:
            continue
        step, notes = _import(where, value, style=style, explode=explode)
        if where == "header":
            assert step["headers"] == {"color": expected}
        else:
            assert step["path"] == ("/w/" if where == "path" else "/w?") + expected
        assert notes == []


@pytest.mark.parametrize(
    ("where", "param", "expected"),
    [
        ("query", {}, "/w?color=blue&color=black&color=brown"),
        ("query", {"explode": False}, "/w?color=blue,black,brown"),
        ("query", {"style": "pipeDelimited"}, "/w?color=blue%7Cblack%7Cbrown"),
        ("query", {"style": None, "explode": None}, "/w?color=blue&color=black&color=brown"),
        ("path", {}, "/w/blue,black,brown"),
    ],
)
def test_defaults(where, param, expected):
    assert _import(where, COLORS, **param)[0]["path"] == expected


@pytest.mark.parametrize("explode", [True, False])
def test_each_element_is_escaped(explode):
    values = ["a,b", "c&d=e", "f g", "ü/?#", "${x}"]
    step, _ = _import("query", values, explode=explode)
    query = urlsplit(step["path"]).query
    if explode:
        assert parse_qsl(query) == [("color", value) for value in values]
    else:
        # A comma in an element stays different from the commas between them.
        assert query == "color=a%2Cb,c%26d%3De,f%20g,%C3%BC%2F%3F%23,%24%7Bx%7D"
    path = _import("path", values)[0]["path"]
    assert path == "/w/a%2Cb,c%26d%3De,f%20g,%C3%BC%2F%3F%23,%24%7Bx%7D"


def test_types_empty_values_and_null():
    assert _import("query", [1, 2.5, True, None])[0]["path"] == "/w?color=1&color=2.5&color=true"
    assert _import("query", {"a b": None, "c d": False})[0]["path"] == "/w?c%20d=false"
    assert _import("query", [])[0]["path"] == "/w"
    assert _import("query", {})[0]["path"] == "/w"
    assert _import("path", [])[0]["path"] == "/w/"


@pytest.mark.parametrize(
    ("where", "value", "param", "style"),
    [
        ("query", [["a"], "b"], {}, "form"),
        ("query", {"a": {"b": 1}}, {"style": "deepObject"}, "deepObject"),
        ("query", COLORS, {"style": "deepObject"}, "deepObject"),
        ("query", COLORS, {"style": "simple"}, "simple"),
        ("path", COLORS, {"style": "form"}, "form"),
        ("header", [{"a": 1}], {}, "simple"),
        ("query", "blue", {"style": ["form"]}, "['form']"),
    ],
)
def test_a_value_that_the_style_cannot_hold_is_reported(where, value, param, style):
    step, notes = _import(where, value, **param)
    (note,) = notes
    assert note.startswith(
        f"GET /w{'/{color}' if where == 'path' else ''}: {where} parameter `color`"
    )
    assert style in note
    text = value if isinstance(value, str) else json.dumps(value)
    if where == "header":
        assert step["headers"] == {"color": text}
    else:
        assert unquote(step["path"]) == ("/w/" if where == "path" else "/w?color=") + text


def test_a_value_to_supply_keeps_its_place_in_the_style():
    param = {"in": "path", "name": "id", "required": True, "style": "matrix"}
    query = {"in": "query", "name": "tag", "required": True, "schema": {"type": "array"}}
    report = _report(openapi_to_scenario, "/w{id}", param, query)
    assert report.scenario["steps"][0]["path"] == "/w;id=${id}?tag=${tag}"
    assert [p.name for p in report.placeholders] == ["id", "tag"]
