"""A recorded JSON body keeps its values."""

import json
from decimal import Decimal

import pytest

from pywrkr.har_import import _json_keeps_values, _parse_json_body, convert_har


def _body(tmp_path, text):
    har = tmp_path / "r.har"
    har.write_text(
        json.dumps(
            {
                "log": {
                    "entries": [
                        {
                            "request": {
                                "method": "POST",
                                "url": "http://h.test/x",
                                "headers": [],
                                "postData": {"mimeType": "application/json", "text": text},
                            },
                            "response": {"status": 200},
                        }
                    ]
                }
            }
        )
    )
    out = tmp_path / "s.json"
    convert_har(str(har), str(out))
    step = json.loads(out.read_text())["steps"][0]
    body = step["body"]
    # Only an object gets the JSON type from the runner.
    assert isinstance(body, dict | list) or step["headers"]["Content-Type"] == "application/json"
    # The runner sends a string as written and encodes an object with json.dumps.
    return body if isinstance(body, str) else json.dumps(body)


def _strict(text):
    def refuse(name):
        raise ValueError(f"{name} is not JSON")

    return json.loads(
        text, parse_float=Decimal, parse_constant=refuse, object_pairs_hook=lambda pairs: pairs
    )


@pytest.mark.parametrize(
    "text",
    ['{"price": 0.12345678901234567890}', '{"n": 1e400}', '{"a": 1, "a": 2}']
    + ['{"n": 1e-400}', '{"n": -0}', '[{"b": {"a": 1, "a": 1}}]', '{"n": 9007199254740993.0}'],
)
def test_values_survive(tmp_path, text):
    assert _strict(_body(tmp_path, text)) == _strict(text)


@pytest.mark.parametrize(
    "text",
    ['{"price": 1.25}', '{"id": 12345678901234567890}', '{"a": [1, null, true]}']
    + ['{"n": 0.1, "m": 1.50, "k": 1E5, "z": -0.0}', '{"a": {"x": 1}, "b": {"x": 1}}'],
)
def test_control(tmp_path, text):
    assert _strict(_body(tmp_path, text)) == _strict(text)


def test_an_ordinary_body_stays_an_object(tmp_path):
    har = '{"n": 0.1, "a": [1, {"b": null}]}'
    assert _parse_json_body(har) == json.loads(har) and _json_keeps_values(har)


@pytest.mark.parametrize("number", ["NaN", "-Infinity", "0e99999999999999999999"])
def test_what_is_not_certain_stays_text(number):
    assert not _json_keeps_values(f"[{number}]")
