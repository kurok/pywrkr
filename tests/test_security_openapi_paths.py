"""Path keys of an OpenAPI document must not be able to change the target host.

The runner and the URL-file writer build a URL as scheme://host + step path, so
a key such as ``.evil.test/x`` or ``7/x`` would otherwise move the request (and
the operator's credentials) to another host.
"""

from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from pywrkr import openapi_import
from pywrkr.main import _build_openapi_import_parser, _run_openapi_import
from pywrkr.openapi_import import (
    OpenApiImportConfig,
    SpecError,
    openapi_to_scenario,
    openapi_to_url_file,
    select_operations,
)

BASE = "http://127.0.0.1:2001"


def _op(op_id: str = "op") -> dict:
    return {"get": {"operationId": op_id, "responses": {"200": {"description": "ok"}}}}


def _spec(paths: dict) -> dict:
    return {"openapi": "3.0.0", "info": {"title": "t"}, "paths": paths}


@pytest.mark.parametrize("key", [".evil.test/x", "@evil.test/x", ":8443/x", "7/x", "pets", ""])
def test_path_key_without_leading_slash_is_skipped(key):
    report = openapi_to_scenario(_spec({key: _op()}), OpenApiImportConfig(base_url=BASE))
    assert report.scenario["steps"] == []
    assert any(repr(key) in line for line in report.skipped), report.skipped


def test_bad_key_does_not_drop_good_ones():
    spec = _spec({"/pets": _op("a"), "@evil.test/pets": _op("b")})
    report = openapi_to_scenario(spec, OpenApiImportConfig(base_url=BASE))
    assert [s["path"] for s in report.scenario["steps"]] == ["/pets"]


def test_url_file_never_leaves_the_base_host():
    spec = _spec({"/pets": _op("a"), "@evil.test/pets": _op("b"), "7/x": _op("c")})
    report = openapi_to_url_file(spec, OpenApiImportConfig(base_url=BASE))
    lines = report.scenario["_url_file"].splitlines()
    assert lines
    for line in lines:
        assert urlsplit(line.split()[-1]).netloc == "127.0.0.1:2001"


class _Recorder(http.server.ThreadingHTTPServer):
    def __init__(self, port: int = 0):
        self.hits: list[str] = []
        super().__init__(("127.0.0.1", port), _Handler)


def _port_pair() -> tuple[_Recorder, _Recorder]:
    """Two loopback servers where the second port is the first port plus one digit.

    The digit stands in for a host suffix, so the test needs no DNS.
    """
    for port in range(4001, 6500, 7):
        try:
            first = _Recorder(port)
        except OSError:
            continue
        try:
            return first, _Recorder(port * 10 + 7)
        except OSError:
            first.server_close()
    raise RuntimeError("no free loopback port pair")


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits.append(self.path)  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def test_cli_generated_scenario_does_not_reach_another_server(tmp_path):
    first, second = _port_pair()
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (first, second)]
    for t in threads:
        t.start()
    try:
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps(_spec({"7/x": _op("bad"), "/ok": _op("good")})))
        out = tmp_path / "s.json"
        base = f"http://127.0.0.1:{first.server_address[1]}"
        args = _build_openapi_import_parser().parse_args(
            [str(spec), "--base-url", base, "-o", str(out)]
        )
        with patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", io.StringIO()):
            _run_openapi_import(args)
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "pywrkr", "--scenario", str(out), "-C", "sid=1"]
            + ["-u", "1", "-d", "3"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        for s in (first, second):
            s.shutdown()
            s.server_close()
    assert second.hits == []
    assert len(first.hits) >= 1


def test_valid_paths_are_unchanged():
    spec = _spec({"/": _op("a"), "/pets/{id}": _op("b"), "//double": _op("c")})
    report = openapi_to_scenario(spec, OpenApiImportConfig(base_url=BASE))
    assert len(report.scenario["steps"]) == 3
    assert not any("does not start" in s for s in report.skipped)


def test_non_string_key_does_not_raise():
    spec = _spec({1: _op("a"), "/a": _op("b")})
    operations, skipped = select_operations(spec, OpenApiImportConfig())
    assert len(operations) == 1
    assert any("path 1:" in s for s in skipped)


@pytest.mark.parametrize("key", ["/@evil/x", "/\\evil/x", "/:8443/x", "//evil/x"])
@pytest.mark.parametrize("base", [BASE, "https://h/api/"])
def test_slash_keys_keep_the_base_host(key, base):
    report = openapi_to_url_file(_spec({key: _op()}), OpenApiImportConfig(base_url=base))
    lines = report.scenario["_url_file"].splitlines()
    assert len(lines) == 1
    assert urlsplit(lines[0]).netloc == urlsplit(base).netloc


def test_url_file_raises_if_a_step_path_changes_the_host(monkeypatch):
    real = openapi_import.openapi_to_scenario

    def fake(spec, config=None):
        report = real(spec, config)
        report.scenario["steps"][0]["path"] = "7/x"
        return report

    monkeypatch.setattr(openapi_import, "openapi_to_scenario", fake)
    with pytest.raises(SpecError, match="leaves the base URL's host"):
        openapi_to_url_file(_spec({"/a": _op()}), OpenApiImportConfig(base_url=BASE))


def test_cli_with_only_bad_keys_exits_zero_and_reports_no_operations(tmp_path):
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(_spec({"7/x": _op()})))
    out = os.path.join(tempfile.mkdtemp(), "s.json")
    args = _build_openapi_import_parser().parse_args([str(spec), "--base-url", BASE, "-o", out])
    with (
        patch("sys.stdout", new_callable=io.StringIO),
        patch("sys.stderr", new_callable=io.StringIO) as err,
    ):
        _run_openapi_import(args)
    assert "No operations matched" in err.getvalue()
    assert "'7/x'" in err.getvalue()
