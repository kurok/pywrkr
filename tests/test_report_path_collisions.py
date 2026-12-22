"""Reject colliding CLI report destinations before sending any load."""

import os

import pytest

from pywrkr.main import _build_parser, _parse_and_validate_args


def parse(*args):
    parser = _build_parser()
    return _parse_and_validate_args(parser, parser.parse_args(list(args)))


@pytest.mark.parametrize(
    "args",
    [
        ["--baseline", "run.json", "--html-report", "./run.json"],
        ["--baseline", "run*.json", "--csv", "alias"],
        ["--save-baseline", "run.json", "--csv", "alias"],
        ["--csv", "run.json", "--html-report", "alias"],
        ["--json", "run.json", "--csv", "alias"],
    ],
)
def test_report_alias_is_rejected_before_run(tmp_path, monkeypatch, args, capsys):
    monkeypatch.chdir(tmp_path)
    report = tmp_path / "run.json"
    report.write_text('{"total_requests": 1}')
    os.link(report, "alias")
    with pytest.raises(SystemExit) as error:
        parse("http://localhost/", *args)
    assert error.value.code == 64
    assert "same file" in capsys.readouterr().err
    assert report.read_text() == '{"total_requests": 1}'


@pytest.mark.parametrize("option", ["--csv", "--html-report"])
def test_multi_url_checks_final_numbered_paths(tmp_path, monkeypatch, option):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "urls").write_text("http://localhost/a\nhttp://localhost/b\n")
    args = ["--url-file", "urls", option, "run.csv", "--json"]
    with pytest.raises(SystemExit) as error:
        parse(*args, "run-2.csv")
    assert error.value.code == 64
    parse(*args, "run.csv")  # Only the numbered files are written for this option.
