"""An entry of components.securitySchemes may be a $ref."""

import pytest

from pywrkr.openapi_import import openapi_to_scenario


def _headers(name):
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h.test"}],
        "components": {
            "securitySchemes": {
                "real": {"type": "http", "scheme": "bearer"},
                "alias": {"$ref": "#/components/securitySchemes/real"},
            }
        },
        "security": [{name: []}],
        "paths": {"/x": {"get": {"responses": {}}}},
    }
    return openapi_to_scenario(spec).scenario["steps"][0].get("headers")


def test_referenced_scheme():
    assert _headers("alias") == {"Authorization": "Bearer ${token}"}


def test_control_direct_scheme():
    assert _headers("real") == {"Authorization": "Bearer ${token}"}


@pytest.mark.parametrize(
    "target", ["#/components/securitySchemes/alias", "#/nowhere", "x.yaml#/a", "#/servers"]
)
def test_a_reference_that_does_not_resolve_is_reported(target):
    spec = {
        "openapi": "3.0.3",
        "servers": [{"url": "http://h.test"}],
        "components": {"securitySchemes": {"alias": {"$ref": target}}},
        "paths": {"/x": {"get": {}}, "/y": {"get": {}}},
    }
    report = openapi_to_scenario(spec)
    assert all("headers" not in step for step in report.scenario["steps"])
    (note,) = [line for line in report.summary_lines() if "`alias`" in line]
    assert "Add the credentials by hand" in note
