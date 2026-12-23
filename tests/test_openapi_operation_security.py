"""openapi-import reads the security of each operation (#716)."""

import pytest

from pywrkr.openapi_import import OpenApiImportConfig, openapi_to_scenario

SCHEMES = {
    "bearer": {"type": "http", "scheme": "bearer"},
    "key": {"type": "apiKey", "in": "header", "name": "X-Key"},
}
BEARER = {"Authorization": "Bearer ${token}"}
KEY = {"X-Key": "${X_Key}"}
ABSENT = object()


def _import(operations, top=ABSENT, methods=("GET", "POST")):
    """Import a spec with one GET per entry of *operations* (name -> its security)."""
    paths = {}
    for name, security in operations.items():
        operation = {"operationId": name, "responses": {}}
        if security is not ABSENT:
            operation["security"] = security
        paths[f"/{name}"] = {"post" if name == "login" else "get": operation}
    spec = {"openapi": "3.0.0", "paths": paths, "components": {"securitySchemes": SCHEMES}}
    if top is not ABSENT:
        spec["security"] = top
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=methods))
    return {s["name"]: s.get("headers", {}) for s in report.scenario["steps"]}, report.auth_notes


def test_a_public_operation_gets_no_header():
    headers, notes = _import({"login": [], "me": ABSENT}, top=[{"bearer": []}])
    assert headers == {"login": {}, "me": BEARER}
    assert len(notes) == 1 and "`bearer`" in notes[0]


def test_an_operation_uses_its_own_schemes():
    operations = {
        "both": [{"bearer": [], "key": []}],
        "either": [{"bearer": []}, {"key": []}],
        "key": [{"key": []}],
        "me": ABSENT,
        "optional": [{}],
    }
    headers, notes = _import(operations, top=[{"bearer": []}])
    assert headers == {
        "both": BEARER | KEY,
        "either": BEARER | KEY,
        "key": KEY,
        "me": BEARER,
        "optional": {},
    }
    assert len(notes) == 2


def test_security_only_on_operations_leaves_the_others_public():
    """What FastAPI writes: no top-level list."""
    operations = {"health": ABSENT, "me": [{"bearer": []}], "login": ABSENT}
    assert _import(operations)[0] == {"health": {}, "me": BEARER, "login": {}}
    # The rule does not depend on which operations were selected.
    protected_login = {"health": ABSENT, "login": [{"bearer": []}]}
    assert _import(protected_login, methods=("GET",)) == ({"health": {}}, [])


def test_the_top_level_list():
    assert _import({"me": ABSENT}, top=[])[0] == {"me": {}}
    assert _import({"me": ABSENT}, top=[{"key": []}])[0] == {"me": KEY}
    # Schemes that nothing refers to are assumed to be needed.
    assert _import({"me": ABSENT})[0] == {"me": BEARER | KEY}


@pytest.mark.parametrize("security", [None, "bearer", {"bearer": []}])
def test_a_malformed_security_counts_as_absent(security):
    assert _import({"me": security}, top=[{"key": []}])[0] == {"me": KEY}


def test_an_unknown_scheme_adds_nothing():
    assert _import({"me": [{"nope": []}]}) == ({"me": {}}, [])
