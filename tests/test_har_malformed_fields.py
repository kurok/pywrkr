"""A malformed field in a recording costs one entry, not the import (#689)."""

from __future__ import annotations

from pathlib import Path

import pytest

from pywrkr.har_import import parse_har
from tests.test_usage_exit_code import cli

FIRST = '{"request": {"url": "http://h/first", "method": "GET"}, "response": {"status": 200}}'
LAST = FIRST.replace("first", "last")


def _har(path: Path, *entries: str) -> str:
    path.write_text('{"log": {"entries": [%s]}}' % ", ".join(entries))
    return str(path)


def _entry(field: str, value: str) -> str:
    request = {"url": '"http://h/odd"', "method": '"GET"'}
    outer = {}
    (request if field in ("url", "method", "headers", "postData") else outer)[field] = value
    if "status" in outer:
        outer = {"response": '{"status": %s}' % outer["status"]}
    outer["request"] = "{%s}" % ", ".join(f'"{k}": {v}' for k, v in request.items())
    return "{%s}" % ", ".join(f'"{k}": {v}' for k, v in outer.items())


SKIPPED = [
    ("method", "null"),
    ("method", "123"),
    ("method", "true"),
    ("method", "{}"),
    ("url", '"http://["'),
    ("url", '"http://h:99999/"'),
    ("url", '"http://h:port/"'),
]
KEPT = [
    ("headers", '[{"name": 123, "value": "x"}]'),
    ("headers", '[{"name": null, "value": "x"}, 5]'),
    ("headers", "7"),
    ("postData", '{"text": 5, "mimeType": []}'),
    ("status", "1e999"),
    ("status", "{}"),
    ("time", "1e999"),
    ("time", "1" + "0" * 400),
    ("time", "null"),
    ("startedDateTime", "5"),
]


@pytest.mark.parametrize("fmt", ["scenario", "url-file"])
@pytest.mark.parametrize(("field", "value"), SKIPPED + KEPT)
def test_the_other_entries_are_still_converted(tmp_path, field, value, fmt):
    path = _har(tmp_path / "a.har", FIRST, _entry(field, value), LAST)
    result = cli("har-import", path, "--format", fmt, "--preserve-headers", "--assert-status")
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    assert "/first" in result.stdout and "/last" in result.stdout
    assert ("/odd" in result.stdout) is ((field, value) in KEPT)


@pytest.mark.parametrize(("field", "value"), SKIPPED)
def test_a_recording_with_only_malformed_entries_is_an_input_error(tmp_path, field, value):
    result = cli("har-import", _har(tmp_path / "a.har", _entry(field, value)))
    assert result.returncode == 64
    assert "Skipping" in result.stderr
    assert "Error: The HAR file has no usable request" in result.stderr
    assert "Traceback" not in result.stderr


def test_a_missing_method_is_a_get(tmp_path):
    [entry] = parse_har(_har(tmp_path / "a.har", '{"request": {"url": "http://h/"}}'))
    assert entry.method == "GET"


def test_a_file_nested_too_deeply_is_an_input_error(tmp_path):
    path = tmp_path / "a.har"
    path.write_text("[" * 200_000 + "]" * 200_000)
    result = cli("har-import", str(path))
    assert result.returncode == 64
    assert "nested too deeply" in result.stderr
