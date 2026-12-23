"""Schemas that refer to each other may not fill the memory during an import (#861)."""

from __future__ import annotations

import json
import time

import pytest

from pywrkr import openapi_import
from pywrkr.openapi_import import OpenApiImportConfig, SpecError, convert_openapi
from tests.helpers import run_main

LIMIT = "examples for the requests would be larger than 32 MiB"


def _ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


def _spec(schemas: dict, bodies: list[dict]) -> dict:
    """A spec with one POST operation for each of *bodies*, a media type object."""
    return {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h"}],
        "paths": {
            f"/p{i}": {"post": {"requestBody": {"content": {"application/json": body}}}}
            for i, body in enumerate(bodies)
        },
        "components": {"schemas": schemas},
    }


def _chain(levels: int, width: int) -> dict:
    """Each schema has *width* properties of the next one; the last is a string."""
    schemas: dict = {
        f"L{i}": {
            "type": "object",
            "properties": {f"p{j}": _ref(f"L{i + 1}") for j in range(width)},
        }
        for i in range(levels)
    }
    schemas[f"L{levels}"] = {"type": "string"}
    return schemas


def _convert(tmp_path, spec: dict) -> dict:
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    content, _ = convert_openapi(
        str(path), None, "scenario", OpenApiImportConfig(methods=("POST",))
    )
    return json.loads(content)


@pytest.mark.parametrize(
    "schemas, bodies",
    [
        (_chain(8, 9), [{"schema": _ref("L0")}]),
        ({"L0": {"type": "object", "properties": {f"p{j}": _ref("L0") for j in range(9)}}},)
        + ([{"schema": _ref("L0")}],),
        (_chain(4, 9), [{"schema": _ref("L0")}] * 400),
        ({"L0": {"type": "string", "example": "x" * 1_000_000}}, [{"schema": _ref("L0")}] * 40),
    ],
    ids=["chain", "self", "many-operations", "shared-example"],
)
def test_the_import_stops_at_the_limit(tmp_path, schemas, bodies):
    started = time.monotonic()
    with pytest.raises(SpecError, match=LIMIT):
        _convert(tmp_path, _spec(schemas, bodies))
    assert time.monotonic() - started < 30


def test_the_command_names_the_problem_and_writes_no_file(tmp_path):
    path, out = tmp_path / "spec.json", tmp_path / "out.json"
    path.write_text(json.dumps(_spec(_chain(8, 9), [{"schema": _ref("L0")}])))
    result = run_main("openapi-import", str(path), "--method", "POST", "-o", str(out))
    assert result.returncode not in (0, None)
    assert LIMIT in result.stderr
    assert not out.exists()


def test_ordinary_nested_schemas_are_unchanged(tmp_path):
    scenario = _convert(tmp_path, _spec(_chain(3, 2), [{"schema": _ref("L0")}] * 50))
    leaf = {"p0": "string", "p1": "string"}
    middle = {"p0": leaf, "p1": leaf}
    assert [step["body"] for step in scenario["steps"]] == [{"p0": middle, "p1": middle}] * 50


def test_the_limit_counts_for_each_import(tmp_path, monkeypatch):
    monkeypatch.setattr(openapi_import, "_MAX_EXAMPLE_DATA", 20_000)
    spec = _spec(_chain(2, 9), [{"schema": _ref("L0")}])
    for _ in range(20):
        assert _convert(tmp_path, spec)["steps"]


@pytest.mark.parametrize(
    "value", ["", "text", 5, None, [], {}, ["a", {"k": [1, "b"]}], {"n": {"m": "x" * 100}}]
)
def test_the_estimate_is_near_the_written_size(value):
    assert abs(openapi_import._written_size(value) - len(json.dumps(value))) <= 20
