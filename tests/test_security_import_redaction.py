"""Redaction of URLs in openapi-import and har-import errors and logs (#497)."""

import base64
import json
import logging
from unittest import mock

import pytest

from pywrkr import main as main_mod
from pywrkr.har_import import HarEntry, har_to_url_file, parse_har
from pywrkr.openapi_import import SpecError, load_spec

URL = "http://u:PASSW@h.example/o.json?access_token=SECRET"


@pytest.mark.parametrize(
    "body",
    [{"swagger": "2.0"}, {}, [], {"openapi": "4.0"}, {"openapi": "3.0.0"}],
    ids=["swagger2", "empty", "list", "version4", "no-paths"],
)
def test_spec_validation_errors_redact_the_url(body):
    with mock.patch("pywrkr.openapi_import._fetch_remote", return_value=json.dumps(body)):
        with pytest.raises(SpecError) as exc:
            load_spec(URL)
    message = str(exc.value)
    assert "h.example/o.json" in message
    assert "SECRET" not in message
    assert "PASSW" not in message


def test_invalid_yaml_error_has_no_document_text():
    pytest.importorskip("yaml")
    with mock.patch("pywrkr.openapi_import._fetch_remote", return_value="a: [TOPSECRET\nb: }"):
        with pytest.raises(SpecError) as exc:
            load_spec(URL)
    message = str(exc.value)
    assert "line" in message
    assert "TOPSECRET" not in message
    assert "SECRET" not in message.replace("TOPSECRET", "")
    assert "PASSW" not in message


def test_invalid_yaml_local_file_has_no_document_text(tmp_path):
    pytest.importorskip("yaml")
    path = tmp_path / "spec.yaml"
    path.write_text("a: [TOPSECRET\nb: }")
    with pytest.raises(SpecError) as exc:
        load_spec(str(path))
    assert "line" in str(exc.value)
    assert "TOPSECRET" not in str(exc.value)
    assert str(path) in str(exc.value)


def test_yaml_error_without_a_position_has_no_double_colon():
    pytest.importorskip("yaml")
    with mock.patch("pywrkr.openapi_import._fetch_remote", return_value="a: \x07"):
        with pytest.raises(SpecError) as exc:
            load_spec(URL)
    assert "YAML:" in str(exc.value) or "YAML at" in str(exc.value)
    assert "::" not in str(exc.value)


def test_openapi_import_cli_redacts_stderr(capsys):
    argv = ["pywrkr", "openapi-import", URL]
    with mock.patch("pywrkr.openapi_import._fetch_remote", return_value='{"swagger": "2.0"}'):
        with mock.patch("sys.argv", argv), pytest.raises(SystemExit) as exc:
            main_mod.main()
    assert exc.value.code == 64
    err = capsys.readouterr().err
    assert "SECRET" not in err
    assert "PASSW" not in err


@pytest.mark.parametrize(
    "source",
    [
        "api.example/o.json?access_token=SECRET",
        "api.example/o.json#access_token=SECRET",
        "api.example/o.json;token=SECRET",
    ],
)
def test_missing_spec_that_looks_like_a_url_is_redacted(source):
    with pytest.raises(SpecError) as exc:
        load_spec(source)
    assert "SECRET" not in str(exc.value)
    assert "api.example/o.json" in str(exc.value)


def test_local_spec_errors_show_the_path():
    """Regression: local paths stay as typed."""
    with pytest.raises(SpecError) as exc:
        load_spec("/nonexistent/spec.json")
    assert "/nonexistent/spec.json" in str(exc.value)


def test_local_spec_path_with_params_stays_in_full_in_errors(tmp_path):
    """Regression: a local path is never run through the URL redactor."""
    path = tmp_path / "a;v=1#frag.json"
    path.write_text('{"swagger": "2.0"}')
    with pytest.raises(SpecError) as exc:
        load_spec(str(path))
    assert str(path) in str(exc.value)


def _write_har(tmp_path, entries):
    path = tmp_path / "x.har"
    path.write_text(json.dumps({"log": {"entries": entries}}))
    return str(path)


def test_har_base64_warning_redacts_the_url(tmp_path, caplog):
    bad = base64.b64encode(b"\xff\xfe").decode()
    entry = {
        "request": {
            "method": "POST",
            "url": "https://u:PW@app.example/up?f=r(1)&token=SECRET",
            "headers": [],
            "postData": {"mimeType": "text/plain", "text": bad, "encoding": "base64"},
        },
        "response": {"status": 200},
    }
    with caplog.at_level(logging.WARNING):
        parse_har(_write_har(tmp_path, [entry]))
    text = caplog.text
    assert "Skipping base64 body" in text
    assert "app.example/up" in text
    assert "SECRET" not in text
    assert "PW@" not in text


def test_har_control_character_warning_redacts_the_url(caplog):
    entries = [HarEntry(method="GET", url="https://u:PW@app.example/a?token=SECRET\x1b/x")]
    with caplog.at_level(logging.WARNING):
        har_to_url_file(entries)
    assert "control characters" in caplog.text
    assert "\x1b" not in caplog.text
    assert "SECRET" not in caplog.text
    assert "PW@" not in caplog.text
