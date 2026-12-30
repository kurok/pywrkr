"""Media types match in any casing, and are sent as the spec writes them (#688)."""

from __future__ import annotations

import pytest

from pywrkr.openapi_import import OpenApiImportConfig, openapi_to_scenario


def _import(content):
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "paths": {"/a": {"post": {"requestBody": {"content": content}, "responses": {}}}},
    }
    report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
    (step,) = report.scenario["steps"]
    return step, report.skipped


@pytest.mark.parametrize(
    ("media_type", "sent"),
    [
        ("application/json", "application/json"),
        ("Application/JSON", "Application/JSON"),
        ("APPLICATION/JSON; charset=UTF-8", "APPLICATION/JSON; charset=UTF-8"),
        ('application/json; profile="a*b"', 'application/json; profile="a*b"'),
        ("application/Merge-Patch+JSON", "application/Merge-Patch+JSON"),
        ("Application/*+JSON", "application/json"),
    ],
)
def test_a_json_body_is_kept(media_type, sent):
    for example, body in (({"sku": "a"}, {"sku": "a"}), ("text", '"text"')):
        step, skipped = _import({media_type: {"example": example}})
        assert step["body"] == body
        assert step["headers"] == {"Content-Type": sent}
        assert skipped == []


@pytest.mark.parametrize("media_type", ["Application/XML", "text/plain", "MULTIPART/Form-Data"])
def test_other_types_are_still_reported(media_type):
    step, skipped = _import({media_type: {"example": "x"}})
    assert "body" not in step and "headers" not in step
    assert skipped == [f"POST /a: request body is {media_type}, and only JSON bodies are generated"]


def test_json_is_chosen_among_several_types():
    step, _ = _import({"Application/XML": {"example": "x"}, "Application/JSON": {"example": [1]}})
    assert (step["body"], step["headers"]) == ([1], {"Content-Type": "Application/JSON"})


@pytest.mark.parametrize(
    "media_type", ["multipart/form-data; boundary=json-separator", 'text/plain; profile="json"']
)
def test_json_in_parameters_does_not_make_a_non_json_body_json(media_type):
    step, skipped = _import({media_type: {"example": "wrong"}})
    assert "body" not in step and "headers" not in step
    assert skipped == [f"POST /a: request body is {media_type}, and only JSON bodies are generated"]


@pytest.mark.parametrize(
    "media_type", ["multipart/form-data; boundary=json-separator", 'text/plain; profile="json"']
)
def test_actual_json_subtype_wins_over_json_parameters(media_type):
    content = {media_type: {"example": "wrong"}, "application/json": {"example": {"ok": True}}}
    step, _ = _import(content)
    assert (step["body"], step["headers"]) == ({"ok": True}, {"Content-Type": "application/json"})


@pytest.mark.parametrize(
    "media_type",
    [
        "application/json\r\nprivate",
        "application/*+json\0private",
        "text/\nprivate",
        "application/json?private",
        "application/json/private",
    ],
)
def test_invalid_media_type_is_omitted_and_not_reported_verbatim(media_type):
    step, skipped = _import({media_type: {"example": [1]}})
    assert "body" not in step and "headers" not in step
    assert any("Content-Type" in note for note in skipped)
    assert all("private" not in note for note in skipped)


def test_invalid_media_type_does_not_shadow_a_valid_json_body():
    step, skipped = _import(
        {"application/json\rprivate": {"example": [1]}, "application/json": {"example": [2]}}
    )
    assert (step["body"], step["headers"]) == ([2], {"Content-Type": "application/json"})
    assert any("Content-Type" in note for note in skipped)
    assert all("private" not in note for note in skipped)
