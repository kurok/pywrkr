"""A header parameter that a security scheme already supplies must not replace or repeat it."""

import pytest

from pywrkr.openapi_import import openapi_to_scenario

KEY = {"type": "apiKey", "in": "header", "name": "X-API-Key"}
BEARER = {"type": "http", "scheme": "bearer"}


def _import(scheme, name, **param):
    parameter = {"name": name, "in": "header", "required": True, "schema": {"type": "string"}}
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h.test"}],
        "components": {"securitySchemes": {"auth": scheme}},
        "security": [{"auth": []}],
        "paths": {"/x": {"get": {"parameters": [{**parameter, **param}], "responses": {}}}},
    }
    report = openapi_to_scenario(spec)
    return report.scenario["steps"][0]["headers"], [p.name for p in report.placeholders]


@pytest.mark.parametrize(
    ("scheme", "name", "expected"),
    [
        (KEY, "x-api-key", {"X-API-Key": "${X_API_Key}"}),
        (KEY, "X-API-Key", {"X-API-Key": "${X_API_Key}"}),
        (BEARER, "authorization", {"Authorization": "Bearer ${token}"}),
        (BEARER, "Authorization", {"Authorization": "Bearer ${token}"}),
    ],
)
def test_the_credential_header_is_written_once(scheme, name, expected):
    assert _import(scheme, name) == (expected, [])


@pytest.mark.parametrize("name", ["x-api-key", "X-API-Key"])
def test_control_null_example(name):
    assert _import(KEY, name, example=None) == ({"X-API-Key": "${X_API_Key}"}, [])


def test_control_other_header():
    assert _import(KEY, "X-Tenant") == (
        {"X-API-Key": "${X_API_Key}", "X-Tenant": "${X_Tenant}"},
        ["X_Tenant"],
    )


def test_control_a_public_operation_keeps_the_parameter():
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h.test"}],
        "components": {"securitySchemes": {"auth": KEY}},
        "security": [{"auth": []}],
        "paths": {
            "/x": {
                "get": {
                    "security": [],
                    "parameters": [
                        {"name": "x-api-key", "in": "header", "required": True, "example": "demo"}
                    ],
                }
            }
        },
    }
    (step,) = openapi_to_scenario(spec).scenario["steps"]
    assert step["headers"] == {"x-api-key": "demo"}
