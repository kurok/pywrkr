"""Plain YAML scalars that only YAML 1.1 reads as a boolean or a number stay text."""

import json

import pytest

from pywrkr.openapi_import import _parse_json_or_yaml, convert_openapi

pytest.importorskip("yaml")
SPEC = """openapi: 3.0.3
info: {{title: t, version: "1"}}
servers: [{{url: http://h.test}}]
paths:
  /x:
    get:
      parameters:
        - {{name: q, in: query, schema: {{type: string, {key}: {value}}}}}
      responses: {{}}
"""


def _path(tmp_path, key, value):
    file = tmp_path / "spec.yaml"
    file.write_text(SPEC.format(key=key, value=value), encoding="utf-8")
    return json.loads(convert_openapi(str(file))[0])["steps"][0]["path"]


@pytest.mark.parametrize(
    ("key", "value", "sent"),
    [
        ("enum", "[NO, SE]", "NO"),
        ("example", "on", "on"),
        ("default", "yes", "yes"),
        ("example", "12:30", "12%3A30"),
        ("example", "1_000", "1_000"),
    ],
)
def test_yaml_1_1_scalars_stay_text(tmp_path, key, value, sent):
    assert _path(tmp_path, key, value) == f"/x?q={sent}"


@pytest.mark.parametrize(
    ("key", "value", "sent"),
    [
        ("enum", "['NO', SE]", "NO"),
        ("example", "'12:30'", "12%3A30"),
        ("example", "2024-01-02", "2024-01-02"),
        ("example", "true", "true"),
        ("example", "12", "12"),
    ],
)
def test_control_quoted_and_json_scalars(tmp_path, key, value, sent):
    assert _path(tmp_path, key, value) == f"/x?q={sent}"


@pytest.mark.parametrize(
    "written",
    ["off", "Yes", "y", "007", "0x1F", "0o17", "0b11", "+1555", "1:2:3.5", ".inf", "-.INF", ".nan"]
    + ["1e3", "1234e56", "123e456", "-1E5", "1.5e999", "!!float .inf"]
    + ["1,5", "=", "1e", "2024-01-02T03:04:05Z"],
)
def test_other_plain_values_stay_text(written):
    assert _parse_json_or_yaml(f"value: {written}", "spec.yaml") == {
        "value": written.removeprefix("!!float ")
    }


@pytest.mark.parametrize(
    ("written", "value"),
    [("true", True), ("False", False), ("TRUE", True), ("null", None), ("~", None), ("", None)]
    + [("0", 0), ("-12", -12), ("1.50", 1.5), ("-0.5", -0.5), (".5", 0.5), ("1.0e3", 1000.0)]
    + [("1.5E-3", 0.0015), ("!!int 0x1F", 31), ("!!str 12", "12"), ("'true'", "true")],
)
def test_json_values_keep_their_type(written, value):
    (parsed,) = _parse_json_or_yaml(f"value: {written}", "spec.yaml").values()
    assert (parsed, type(parsed)) == (value, type(value))


def test_a_merge_key_still_works():
    text = "a: &a {x: 1}\nb: {<<: *a, y: 2}"
    assert _parse_json_or_yaml(text, "spec.yaml")["b"] == {"x": 1, "y": 2}


FLAG_SPEC = """openapi: 3.0.3
info: {title: t, version: "1"}
servers: [{url: http://h.test}]
paths:
  /x:
    get:
      parameters:
        - {name: q, in: query, required: no, schema: {type: string}}
        - {name: list, in: query, explode: Off, example: [a, b], schema: {type: array}}
        - {name: flag, in: query, schema: {type: boolean, default: no}}
        - {name: text, in: query, schema: {type: string, default: no}}
        - {name: quoted, in: query, schema: {type: boolean, default: 'no'}}
"""


def test_boolean_fields_still_accept_yes_and_no(tmp_path):
    file = tmp_path / "spec.yaml"
    file.write_text(FLAG_SPEC, encoding="utf-8")
    content, report = convert_openapi(str(file))
    path = json.loads(content)["steps"][0]["path"]
    assert path == "/x?list=a,b&flag=false&text=no&quoted=no"
    assert report.placeholders == []
    assert _parse_json_or_yaml("a: {nullable: yes, name: yes}", "s.yaml")["a"] == {
        "nullable": True,
        "name": "yes",
    }
