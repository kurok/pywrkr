"""CLI data replacements are selected before scenario files are opened."""

import json

import pytest

from pywrkr.main import _build_parser, _parse_and_validate_args


@pytest.fixture
def scenario_args(tmp_path):
    scenario = tmp_path / "flow.json"
    scenario.write_text(
        json.dumps({"data": {"users": {"file": "old.csv"}}, "steps": [{"path": "/${users.id}"}]})
    )
    return [
        "http://127.0.0.1:1",
        "-c",
        "1",
        "-n",
        "1",
        "--scenario",
        str(scenario),
        "--data",
        f"users={tmp_path / 'replacement.csv'}",
    ]


def parse(argv):
    parser = _build_parser()
    return _parse_and_validate_args(parser, parser.parse_args(argv))[0]


@pytest.mark.parametrize("original", [None, "name\nAlice\n"])
def test_override_skips_superseded_file(tmp_path, scenario_args, original):
    if original:
        (tmp_path / "old.csv").write_text(original)
    (tmp_path / "replacement.csv").write_text("id\n123\n")
    config = parse(scenario_args)
    assert config.scenario.data["users"].rows == ({"id": "123"},)


def test_malformed_replacement_is_rejected(tmp_path, scenario_args, capsys):
    (tmp_path / "replacement.csv").write_text("id\n")
    with pytest.raises(SystemExit) as exc:
        parse(scenario_args)
    assert exc.value.code == 64
    message = capsys.readouterr().err
    assert "Invalid --data" in message
    assert "replacement.csv" in message
