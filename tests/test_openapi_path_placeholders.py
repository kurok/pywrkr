"""Path parameters are substituted once and keep different names (#679)."""

from __future__ import annotations

import itertools
import re

import pytest

from pywrkr.openapi_import import OpenApiImportConfig, openapi_to_scenario


def _param(name, where="path", **extra):
    return {"in": where, "name": name, "required": True, "schema": {"type": "integer"}, **extra}


def _import(path, parameters):
    """The step, and the placeholder names that the report asks for."""
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "paths": {path: {"post": {"parameters": parameters, "responses": {}}}},
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
    (step,) = report.scenario["steps"]
    asked = [placeholder.name for placeholder in report.placeholders]
    text = step["path"] + "".join(step.get("headers", {}).values())
    # Everything the user is asked for is in the step, and nothing else is.
    assert sorted(asked) == sorted(set(re.findall(r"\$\{(\w+)\}", text)))
    return step, asked


@pytest.mark.parametrize("path", ["/w/{user-id}/{user_id}", "/w/{user_id}/{user-id}"])
@pytest.mark.parametrize("known", ["user_id", "user-id"])
def test_a_known_value_does_not_touch_the_other_placeholder(path, known):
    parameters = [
        _param(name, **({"example": 123} if name == known else {}))
        for name in ("user-id", "user_id")
    ]
    expected = path.replace(f"{{{known}}}", "123")
    expected = re.sub(r"\{.*?\}", "${user_id}", expected)
    for order in (parameters, parameters[::-1]):
        step, asked = _import(path, order)
        assert step["path"] == expected
        assert asked == ["user_id"]


def test_two_unknown_values_get_two_names():
    for order in itertools.permutations([_param("user-id"), _param("user_id"), _param("user.id")]):
        step, _ = _import("/w/{user-id}/{user_id}/{user.id}", list(order))
        names = re.findall(r"\$\{(\w+)\}", step["path"])
        # The name that needs no change keeps it, whatever the order.
        assert names[1] == "user_id"
        assert sorted(names) == ["user_id", "user_id_2", "user_id_3"]


def test_a_number_is_not_given_twice():
    parameters = [_param("a-b"), _param("a_b"), _param("a_b_2")]
    step, _ = _import("/{a-b}/{a_b}/{a_b_2}", parameters)
    assert step["path"] == "/${a_b_3}/${a_b}/${a_b_2}"


def test_names_differ_across_the_places_of_a_step():
    parameters = [_param("user-id"), _param("user_id", "query"), _param("User-Id", "header")]
    step, _ = _import("/w/{user-id}", parameters)
    assert step["path"] == "/w/${user_id_2}?user_id=${user_id}"
    assert step["headers"] == {"User-Id": "${User_Id}"}


def test_the_same_name_in_two_places_stays_one_variable():
    step, asked = _import("/w/{id}/x/{id}", [_param("id")])
    assert (step["path"], asked) == ("/w/${id}/x/${id}", ["id"])


def test_a_value_with_braces_is_data():
    parameters = [_param("a", example="{b}"), _param("b", example=2)]
    step, asked = _import("/{a}/{b}", parameters)
    assert (step["path"], asked) == ("/%7Bb%7D/2", [])


@pytest.mark.parametrize(
    ("path", "parameters", "expected"),
    [
        ("/{b-c}/{b_c}", [], "/${b_c_2}/${b_c}"),  # not declared
        ("/{b-c}/{b_c}", [_param("b_c")], "/${b_c_2}/${b_c}"),
        ("/{user id}/a b", [_param("user id")], "/${user_id}/a%20b"),
        ("/{id}", [_param("id", example=None)], "/${id}"),
        ("/w", [_param("id")], "/w"),  # declared, but not part of the path
    ],
)
def test_other_paths(path, parameters, expected):
    assert _import(path, parameters)[0]["path"] == expected
