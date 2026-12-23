"""YAML aliases may not make a small OpenAPI document expand without limit (#851)."""

from __future__ import annotations

import json
import time

import pytest

from pywrkr.openapi_import import OpenApiImportConfig, SpecError, convert_openapi, load_spec
from tests.helpers import run_main

yaml = pytest.importorskip("yaml")

HEAD = "openapi: 3.0.0\ninfo: {title: t, version: '1'}\nservers: [{url: 'http://h'}]\n"
PATHS = (
    "paths:\n  /w:\n    post:\n      requestBody:\n        content:\n"
    "          application/json:\n            example: %s\n"
)


def _lists(levels: int) -> str:
    """Lists of nine aliases each, so every level is nine times larger."""
    rows = ["x-0: &a0 [x,x,x,x,x,x,x,x,x]"]
    rows += [f"x-{i}: &a{i} [{','.join([f'*a{i - 1}'] * 9)}]" for i in range(1, levels)]
    return HEAD + "\n".join(rows) + "\n" + PATHS % f"*a{levels - 1}"


def _merges(levels: int) -> str:
    """The same growth through merge keys, which copy while the document is read."""
    rows = ["x-0: &a0 {k: v}"]
    rows += [f"x-{i}: &a{i} {{<<: [{','.join([f'*a{i - 1}'] * 9)}]}}" for i in range(1, levels)]
    return HEAD + "\n".join(rows) + "\n" + PATHS % f"*a{levels - 1}"


def _write(tmp_path, text: str) -> str:
    path = tmp_path / "spec.yaml"
    path.write_text(text)
    return str(path)


@pytest.mark.parametrize("bomb", [_lists(9), _lists(60), _merges(9), _merges(60)])
def test_nested_aliases_are_refused_at_once(tmp_path, bomb):
    path = _write(tmp_path, bomb)
    started = time.monotonic()
    with pytest.raises(SpecError, match="its YAML aliases expand to more than 4 MiB"):
        load_spec(path)
    assert time.monotonic() - started < 5


def test_the_command_names_the_problem_in_one_line(tmp_path):
    out = tmp_path / "out.json"
    result = run_main("openapi-import", _write(tmp_path, _lists(9)), "-o", str(out))
    assert result.returncode not in (0, None)
    assert "YAML aliases expand" in result.stderr
    assert not out.exists()


def test_ordinary_aliases_still_work(tmp_path):
    text = HEAD + "x-a: &a {id: 7, tags: [x, y]}\nx-b: &b {<<: *a, name: n}\n" + PATHS % "[*a, *b]"
    content, _ = convert_openapi(
        _write(tmp_path, text), None, "scenario", OpenApiImportConfig(methods=("POST",))
    )
    first = {"id": 7, "tags": ["x", "y"]}
    assert json.loads(content)["steps"][0]["body"] == [first, {**first, "name": "n"}]


def test_a_large_document_without_aliases_is_not_limited(tmp_path):
    spec = load_spec(_write(tmp_path, HEAD + f"x-big: {'y' * (5 * 1024 * 1024)}\npaths: {{}}\n"))
    assert len(spec["x-big"]) == 5 * 1024 * 1024


@pytest.mark.parametrize("text", ["", "# nothing\n"])
def test_an_empty_document_keeps_its_message(tmp_path, text):
    with pytest.raises(SpecError, match="expected an OpenAPI object at the document root"):
        load_spec(_write(tmp_path, text))


def test_an_alias_inside_its_own_value_is_still_an_error(tmp_path):
    path = _write(tmp_path, HEAD + "x-a: &a [1, *a]\n" + PATHS % "*a")
    with pytest.raises(SpecError):
        convert_openapi(path, None, "scenario", OpenApiImportConfig(methods=("POST",)))
