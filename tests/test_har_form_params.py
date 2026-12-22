"""HAR form parameters should survive scenario conversion."""

import json

import pytest

from pywrkr.har_import import convert_har


def convert_form(tmp_path, post_data):
    file = tmp_path / "form.har"
    file.write_text(
        json.dumps(
            {
                "log": {
                    "entries": [
                        {
                            "request": {
                                "method": "POST",
                                "url": "http://127.0.0.1:1/submit",
                                "postData": post_data,
                            }
                        }
                    ]
                }
            }
        )
    )
    output = convert_har(file)
    return json.loads(output)["steps"][0]


@pytest.mark.parametrize(
    ("text_fields", "body"),
    [({}, "tag=a+b&tag=c&blank="), ({"text": "recorded=yes"}, "recorded=yes")],
)
def test_urlencoded_params_and_text_precedence(tmp_path, text_fields, body):
    media_type = "application/x-www-form-urlencoded"
    step = convert_form(
        tmp_path,
        {
            "mimeType": media_type,
            "params": [
                {"name": "tag", "value": "a b"},
                {"name": "tag", "value": "c"},
                {"name": "blank", "value": ""},
            ],
            **text_fields,
        },
    )
    assert step["body"] == body
    assert step["headers"]["Content-Type"] == media_type


@pytest.mark.parametrize(
    ("media_type", "params"),
    [
        ("multipart/form-data", [{"name": "file", "fileName": "example.txt"}]),
        ("application/x-www-form-urlencoded", [{"name": "tag", "value": 1}]),
    ],
)
def test_unrepresentable_params_are_reported(tmp_path, caplog, media_type, params):
    step = convert_form(tmp_path, {"mimeType": media_type, "params": params})
    assert "body" not in step
    assert "Cannot replay HAR form parameters" in caplog.text
