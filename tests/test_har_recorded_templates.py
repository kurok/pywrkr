"""har-import says which steps hold recorded text that is a live template (#715)."""

import json
import logging

import pytest

from pywrkr.har_import import HarImportConfig, convert_har

CONFIG = HarImportConfig(preserve_headers=True)


def _har(tmp_path, *requests):
    entries = [
        {"request": {"method": "POST", "url": "http://h.test/a", **r}, "response": {}}
        for r in requests
    ]
    path = tmp_path / "in.har"
    path.write_text(json.dumps({"log": {"entries": entries}}))
    return str(path)


def _body(value):
    return {"postData": {"text": value if isinstance(value, str) else json.dumps(value)}}


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if "live template" in r.getMessage()]


@pytest.mark.parametrize(
    ("request_", "place"),
    [
        ({"url": "http://h.test/a?q=${secretName}"}, "path"),
        ({"headers": [{"name": "X-A", "value": "${secretName}"}]}, "header"),
        ({"headers": [{"name": "${secretName}", "value": "x"}]}, "header"),
        (_body({"subject": ["Hi ${secretName}"]}), "body"),
        (_body({"${secretName}": 1}), "body"),
        (_body("Hi ${secretName}"), "body"),
    ],
)
def test_the_step_and_the_place_are_named(request_, place, tmp_path, caplog):
    convert_har(_har(tmp_path, {}, request_), config=CONFIG)
    (message,) = _warnings(caplog)
    assert "in 1 step(s): Step 2: POST /a" in message and f"({place})" in message
    assert '"on_template_error": "keep_literal"' in message
    assert "always replaced" not in message
    assert "secretName" not in message


def test_a_function_call_has_its_own_advice(tmp_path, caplog):
    convert_har(_har(tmp_path, _body("${uuid()}")), config=CONFIG)
    (message,) = _warnings(caplog)
    assert "always replaced" in message and "keep_literal" not in message


def test_many_steps_are_counted(tmp_path, caplog):
    convert_har(_har(tmp_path, *[_body("${a}")] * 13), config=CONFIG)
    (message,) = _warnings(caplog)
    assert "in 13 step(s)" in message and "Step 10:" in message
    assert "Step 11:" not in message and "and 3 more" in message


def test_text_that_is_no_template_and_url_files_give_no_warning(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    plain = _har(tmp_path, _body("$a ${a b} ${1x} {b}"), _body({"n": [1, None, "x"]}))
    convert_har(plain, config=CONFIG)
    convert_har(_har(tmp_path, {"url": "http://h.test/${a}"}), output_format="url-file")
    assert _warnings(caplog) == []
