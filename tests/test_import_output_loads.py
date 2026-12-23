"""What har-import and openapi-import write can be loaded, or they exit 64 (#714)."""

import json

import pytest

from pywrkr.config import load_scenario, validate_scenario_templates
from pywrkr.har_import import HarImportConfig, convert_har
from pywrkr.multi_url import load_url_file
from pywrkr.openapi_import import OpenApiImportConfig, SpecError, convert_openapi
from tests.test_usage_exit_code import cli

URL = "http://h.test/ok"


def _har(tmp_path, *requests):
    entries = [{"request": {"method": "GET", **r}, "response": {}} for r in requests]
    path = tmp_path / "in.har"
    path.write_text(json.dumps({"log": {"entries": entries}}))
    return str(path)


def _spec(tmp_path):
    path = tmp_path / "spec.json"
    path.write_text(
        json.dumps(
            {
                "openapi": "3.0.0",
                "servers": [{"url": "http://h.test"}],
                "paths": {"/a": {"get": {"responses": {}}}},
            }
        )
    )
    return str(path)


def _post(text):
    return {"url": "http://h.test/bad", "method": "POST", "postData": {"text": text}}


@pytest.mark.parametrize(
    "request_",
    [
        _post("cost ${price(1)}"),
        _post('{"a": ["${foo.bar}"]}'),
        {"url": "http://h.test/bad?x=${foo.bar}"},
        {"url": "http://h.test/bad", "headers": [{"name": "X-A", "value": "${price(1)}"}]},
    ],
)
def test_a_request_with_a_template_that_cannot_be_filled_is_left_out(request_, tmp_path, caplog):
    out = tmp_path / "s.json"
    har = _har(tmp_path, request_, {"url": URL})
    convert_har(har, str(out), config=HarImportConfig(preserve_headers=True))
    scenario = load_scenario(str(out))
    validate_scenario_templates(scenario)
    assert [step.name for step in scenario.steps] == ["Step 1: GET /ok"]
    assert "http://h.test/bad" in caplog.text and "Skipping" in caplog.text

    with pytest.raises(ValueError, match="Nothing to write"):
        convert_har(_har(tmp_path, request_), config=HarImportConfig(preserve_headers=True))


def test_known_templates_stay_live(tmp_path):
    har = _har(tmp_path, _post("${uuid()} ${token}"))
    assert json.loads(convert_har(har))["steps"][0]["body"] == "${uuid()} ${token}"


def test_fields_of_another_type_become_text(tmp_path):
    headers = [
        {"name": "X-N", "value": 5},
        {"name": "X-None", "value": None},
        {"name": 7, "value": "seven"},
        {"name": None, "value": "x"},
    ]
    request = {
        "url": URL,
        "method": "POST",
        "headers": headers,
        "postData": {"text": 12.5, "mimeType": None},
    }
    out = tmp_path / "s.json"
    har = _har(tmp_path, request, {"url": 5}, {"url": URL, "method": None})
    convert_har(har, str(out), config=HarImportConfig(preserve_headers=True))
    (step,) = load_scenario(str(out)).steps
    assert step.headers == {"X-N": "5", "X-None": "", "7": "seven"}
    assert step.body == "12.5"


def test_a_url_that_cannot_be_a_target(tmp_path, caplog):
    har = _har(tmp_path, {"url": "http://h.test:99999/"}, {"url": URL})
    out = tmp_path / "urls.txt"
    convert_har(har, str(out), "url-file")
    assert [entry.url for entry in load_url_file(str(out))] == [URL]
    assert "cannot be a target" in caplog.text
    only_bad = _har(tmp_path, {"url": "http://h.test:99999/"})
    for output_format in ("scenario", "url-file"):
        with pytest.raises(ValueError):
            convert_har(only_bad, output_format=output_format)


def test_openapi_with_nothing_selected(tmp_path):
    spec, out = _spec(tmp_path), tmp_path / "out"
    config = OpenApiImportConfig(tags=["none"])
    with pytest.raises(SpecError, match="nothing to write: No operations matched"):
        convert_openapi(spec, str(out), "url-file", config)
    assert not out.exists()
    # Documented: a scenario without steps is written, and the report says so.
    assert json.loads(convert_openapi(spec, config=config)[0])["steps"] == []


@pytest.mark.parametrize("value", [-1.0, float("nan")])
def test_a_bad_think_time_from_the_library(value, tmp_path):
    with pytest.raises(SpecError, match="cannot be loaded.*think_time"):
        convert_openapi(_spec(tmp_path), config=OpenApiImportConfig(think_time=value))
    with pytest.raises(ValueError, match="think_time_multiplier"):
        convert_har(
            _har(tmp_path, {"url": URL}), config=HarImportConfig(think_time_multiplier=value)
        )


@pytest.mark.parametrize(
    ("command", "option", "values"),
    [
        ("har-import", "--think-time-multiplier", ["-1", "nan", "inf"]),
        ("openapi-import", "--think-time", ["-1", "nan", "inf"]),
        ("openapi-import", "--timeout", ["0", "-1", "nan", "inf", "1e300"]),
    ],
)
def test_the_options_are_checked(command, option, values, tmp_path):
    source = _har(tmp_path, {"url": URL}) if command == "har-import" else _spec(tmp_path)
    for value in values:
        done = cli(command, source, f"{option}={value}")
        assert done.returncode == 64, value
        assert f"argument {option}: must be" in done.stderr, value
    assert cli(command, source, f"{option}=0.5").returncode == 0
