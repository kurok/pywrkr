"""Control characters from HAR and OpenAPI documents in messages (#500)."""

import contextlib
import json
import logging
import urllib.error
from unittest import mock

import pytest

from pywrkr import main as main_mod
from pywrkr.har_import import parse_har

ESC_SEQ = "\x1b[2K"
FORGED = "FORGEDLINE"
PAYLOAD = f"{ESC_SEQ}\n{FORGED} [pywrkr.har_import] x"


def _har(*entries):
    return {"log": {"entries": list(entries)}}


def _entry(url, method="GET", post_data=None):
    request = {"method": method, "url": url}
    if post_data is not None:
        request["postData"] = post_data
    return {"request": request, "response": {"status": 200}}


def _write_har(tmp_path, har):
    path = tmp_path / "t.har"
    path.write_text(json.dumps(har), encoding="utf-8")
    return str(path)


def _run_cli(argv, capsys):
    with mock.patch("sys.argv", ["pywrkr", *argv]), pytest.raises(SystemExit) as exc:
        main_mod.main()
    return exc.value.code, capsys.readouterr()


def _spec(**overrides):
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "paths": {"/a": {"get": {"responses": {"200": {"description": "ok"}}}}},
    }
    spec.update(overrides)
    return spec


def _assert_no_raw_control(text):
    assert "\x1b" not in text
    assert "\x07" not in text
    assert not any(line.startswith(FORGED) for line in text.splitlines())


def test_har_base64_warning_has_no_control_characters(caplog, tmp_path):
    har = _har(
        _entry(
            f"http://127.0.0.1/ {PAYLOAD}",
            method="POST",
            post_data={"encoding": "base64", "text": "!", "mimeType": "text/plain"},
        )
    )
    with caplog.at_level(logging.WARNING, logger="pywrkr.har_import"):
        parse_har(_write_har(tmp_path, har))
    records = [r for r in caplog.records if "base64" in r.getMessage()]
    assert records
    for record in records:
        message = record.getMessage()
        assert "\x1b" not in message
        assert "\n" not in message


def test_har_invalid_method_is_skipped(caplog, tmp_path):
    har = _har(
        _entry("http://127.0.0.1/bad", method="GET\n::error::x"), _entry("http://127.0.0.1/ok")
    )
    with caplog.at_level(logging.WARNING, logger="pywrkr.har_import"):
        entries = parse_har(_write_har(tmp_path, har))
    assert [e.url for e in entries] == ["http://127.0.0.1/ok"]
    messages = [r.getMessage() for r in caplog.records]
    assert any("invalid HTTP method" in m for m in messages)
    assert all("\n" not in m and "\x1b" not in m for m in messages)


def test_har_multi_host_error_is_neutralized(tmp_path, capsys):
    path = tmp_path / "f39.har"
    path.write_text(
        json.dumps(_har(_entry("http://127.0.0.1/a"), _entry("http://x\x1bcevil\x07/b")))
    )
    code, captured = _run_cli(["har-import", str(path)], capsys)
    assert code == 64
    assert "multiple hosts" in captured.err
    assert "\x1b" not in captured.err
    assert "\x07" not in captured.err


@pytest.mark.parametrize("where", ["path", "scheme", "apikey", "media"])
def test_openapi_report_is_neutralized(where, tmp_path, capsys):
    path_key = "/a"
    schemes = {}
    security = None
    operation: dict = {"responses": {"200": {"description": "ok"}}}
    if where == "path":
        path_key = f"/a/{{id{PAYLOAD}}}"
    elif where == "scheme":
        schemes = {f"k{PAYLOAD}": {"type": "apiKey", "in": "header", "name": "X-K"}}
        security = [{f"k{PAYLOAD}": []}]
    elif where == "apikey":
        schemes = {"k": {"type": "apiKey", "in": "header", "name": f"X-K{PAYLOAD}"}}
        security = [{"k": []}]
    else:
        operation = {
            "requestBody": {"content": {f"text/{PAYLOAD}": {"schema": {"type": "string"}}}},
            "responses": {"200": {"description": "ok"}},
        }
    spec = _spec(paths={path_key: {"post" if where == "media" else "get": operation}})
    if schemes:
        spec["components"] = {"securitySchemes": schemes}
    if security:
        spec["security"] = security
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec))
    argv = ["openapi-import", str(spec_path), "-o", str(tmp_path / "out.json")]
    if where == "media":
        argv += ["--method", "POST"]
    # Inspect the report whether the import returns normally or exits with an error.
    with mock.patch("sys.argv", ["pywrkr", *argv]), contextlib.suppress(SystemExit):
        main_mod.main()
    captured = capsys.readouterr()
    assert captured.err.strip()
    _assert_no_raw_control(captured.err)


def test_openapi_http_reason_is_neutralized(capsys):
    error = urllib.error.HTTPError("http://127.0.0.1:1/s.json", 404, "x\x1b[2K", {}, None)
    with mock.patch("pywrkr.openapi_import._open_spec", side_effect=error):
        code, captured = _run_cli(["openapi-import", "http://127.0.0.1:1/s.json"], capsys)
    assert code == 64
    assert "404" in captured.err
    assert "\x1b" not in captured.err


def test_openapi_yaml_error_is_one_line(tmp_path, capsys):
    pytest.importorskip("yaml")
    spec_path = tmp_path / "bad.yaml"
    spec_path.write_text("a: [TOPSECRET\nb: }\n  - c: 'd\n")
    code, captured = _run_cli(["openapi-import", str(spec_path)], capsys)
    assert code == 64
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0].startswith("Error:")


def test_clean_har_and_spec_output_is_unchanged(tmp_path, capsys, caplog):
    spec = _spec(
        info={"title": "Caf\u00e9 API", "version": "1"},
        paths={"/caf\u00e9/{id}": {"get": {"responses": {"200": {"description": "ok"}}}}},
    )
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    with mock.patch(
        "sys.argv", ["pywrkr", "openapi-import", str(spec_path), "-o", str(tmp_path / "o.json")]
    ):
        main_mod.main()
    err = capsys.readouterr().err
    assert "GET /caf\u00e9/{id}: path `id`" in err
    har = _har(_entry("http://127.0.0.1/caf\u00e9", method="get"))
    assert [(e.method, e.url) for e in parse_har(_write_har(tmp_path, har))] == [
        ("GET", "http://127.0.0.1/caf\u00e9")
    ]


@pytest.mark.parametrize("key", ["openapi", "swagger"])
def test_openapi_version_error_is_neutralized(tmp_path, key):
    from pywrkr.openapi_import import SpecError, load_spec

    spec = _spec()
    del spec["openapi"]
    spec[key] = "3\x1b[2K\nFORGED"
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec))
    with pytest.raises(SpecError) as info:
        load_spec(str(spec_path))
    message = str(info.value)
    assert "\x1b" not in message
    assert "\n" not in message
