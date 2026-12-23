"""``--data`` replaces a data set without opening the file it replaces (#675)."""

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


def test_replacement_without_the_needed_column_is_rejected(tmp_path, scenario_args, capsys):
    # The replaced file has the column, which must not help.
    (tmp_path / "old.csv").write_text("id\n1\n")
    (tmp_path / "replacement.csv").write_text("name\nAlice\n")
    with pytest.raises(SystemExit) as exc:
        parse(scenario_args)
    assert exc.value.code == 64
    assert "users.id" in capsys.readouterr().err


def test_the_file_is_still_needed_without_a_replacement(tmp_path, scenario_args, capsys):
    other = [*scenario_args[:-1], f"other={tmp_path / 'replacement.csv'}"]
    (tmp_path / "replacement.csv").write_text("id\n123\n")
    for argv in (scenario_args[:-2], other):
        with pytest.raises(SystemExit) as exc:
            parse(argv)
        assert exc.value.code == 64
        assert "old.csv" in capsys.readouterr().err


def test_the_last_replacement_wins_and_keeps_its_strategy(tmp_path, scenario_args):
    (tmp_path / "replacement.csv").write_text("id\n123\n")
    missing = f"users={tmp_path / 'missing.csv'}"
    argv = [*scenario_args[:-2], "--data", missing, *scenario_args[-2:]]
    feeder = parse([*argv, "--data-strategy", "users=random"]).scenario.data["users"]
    assert (feeder.rows, feeder.strategy) == (({"id": "123"},), "random")
