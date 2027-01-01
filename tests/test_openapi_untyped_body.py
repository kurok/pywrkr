"""A required JSON body without a usable schema is not dropped without a word."""

import pytest

from pywrkr.openapi_import import OpenApiImportConfig, openapi_to_scenario


def _import(content, required=True):
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://h.test"}],
        "paths": {
            "/x": {
                "post": {
                    "operationId": "op",
                    "requestBody": {"required": required, "content": content},
                }
            }
        },
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
    return report.scenario["steps"][0], report.summary_lines()


@pytest.mark.parametrize("media", [{}, {"schema": {}}, {"schema": {"title": "Payload"}}])
def test_missing_required_body_is_reported_or_written(media):
    step, lines = _import({"application/json": media})
    assert "body" in step or any("body" in line for line in lines)


def test_control_non_json_body_is_reported():
    step, lines = _import({"text/csv": {"schema": {"type": "string"}}})
    assert "body" not in step and any("body" in line for line in lines)


def test_control_typed_body():
    assert _import({"application/json": {"schema": {"type": "string"}}})[0]["body"] == '"string"'


def test_an_optional_body_and_a_null_body_are_not_reported():
    step, lines = _import({"application/json": {"schema": {}}}, required=False)
    assert "body" not in step and not any("required" in line for line in lines)
    step, lines = _import({"application/json": {"example": None, "schema": {"type": "null"}}})
    assert step["body"] == "null" and not any("required" in line for line in lines)


def test_a_required_body_without_content_is_reported():
    step, lines = _import(None)
    assert "body" not in step and any("no `content`" in line for line in lines)
