"""A broken quote in a CSV file is an error with a line number (#719)."""

import csv
import json

import pytest

from pywrkr.feeders import load_feeder
from pywrkr.traffic_profiles import CsvProfile
from tests.helpers import cli

ROWS = [f"{i},user{i}" for i in range(1, 1001)]


def _file(tmp_path, rows, header="id,name"):
    path = tmp_path / "users.csv"
    path.write_text("\n".join([header, *rows]) + "\n")
    return str(path)


def _with(index, row, rows=ROWS):
    return [*rows[:index], row, *rows[index + 1 :]]


@pytest.mark.parametrize("count", [1000, 30000])
def test_an_unclosed_quote(count, tmp_path):
    rows = [f"{i},user{i}" for i in range(1, count + 1)]
    path = _file(tmp_path, _with(4, '5,"user5', rows))
    with pytest.raises(ValueError, match=r"users\.csv\): line 6: a quoted value is not closed$"):
        load_feeder("d", path)


def test_a_missing_quote_before_a_quoted_value(tmp_path):
    """The next quote in the file closes the value, so the end of the file is not reached."""
    path = _file(tmp_path, _with(8, '9,"user9"', _with(4, '5,"user5')))
    with pytest.raises(ValueError, match="line 6: a quoted value has text after its closing"):
        load_feeder("d", path)


def test_the_line_counts_blank_lines_and_long_records(tmp_path):
    path = _file(tmp_path, ['1,"a\nb"', "", '2,"open', "3,c"])
    with pytest.raises(ValueError, match="line 5: a quoted value is not closed"):
        load_feeder("d", path)


def test_a_broken_header(tmp_path):
    with pytest.raises(ValueError, match="line 1: a quoted value is not closed"):
        load_feeder("d", _file(tmp_path, ["1,a"], header='id,"name'))


def test_a_long_value_is_read_and_the_limit_is_restored(tmp_path):
    before = csv.field_size_limit()
    long = "x" * (before + 10)
    assert load_feeder("d", _file(tmp_path, [f"1,{long}"])).rows[0]["name"] == long
    with pytest.raises(ValueError):
        load_feeder("d", _file(tmp_path, [f"1,{long},3"]))
    assert csv.field_size_limit() == before


def test_correct_quotes_are_still_read(tmp_path):
    rows = load_feeder("d", _file(tmp_path, ['1,"a ""b"", c\nd"', '2,""', '3,5" pipe'])).rows
    assert [row["name"] for row in rows] == ['a "b", c\nd', "", '5" pipe']


def test_a_traffic_profile(tmp_path):
    path = tmp_path / "profile.csv"
    path.write_text('time,rate\n0,"10\n5,20\n')
    with pytest.raises(ValueError, match=r"profile\.csv: line 2: a quoted value is not closed"):
        CsvProfile(str(path))


def test_the_command_exits_64(tmp_path):
    data = _file(tmp_path, _with(4, '5,"user5'))
    scenario = tmp_path / "flow.json"
    scenario.write_text(json.dumps({"steps": [{"path": "/a?x=${d.id}"}]}))
    done = cli("http://127.0.0.1:9/", "--scenario", str(scenario), "--data", f"d={data}")
    assert done.returncode == 64
    assert "line 6: a quoted value is not closed" in done.stderr
    assert "Traceback" not in done.stderr


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_blank_lines_before_header_are_skipped(tmp_path, newline):
    path = tmp_path / "users.csv"
    path.write_text(f"{newline}  {newline}id,name{newline}1,Ada{newline}")

    assert load_feeder("users", str(path)).rows == ({"id": "1", "name": "Ada"},)


def test_blank_only_file_has_no_header(tmp_path):
    path = tmp_path / "users.csv"
    path.write_text(" \n\r\n\t\n")

    with pytest.raises(ValueError, match="file is empty"):
        load_feeder("users", str(path))


def test_explicit_empty_header_column_is_still_rejected(tmp_path):
    path = tmp_path / "users.csv"
    path.write_text("\nid,\n1,Ada\n")

    with pytest.raises(ValueError, match="header column\\(s\\) 2 have no name"):
        load_feeder("users", str(path))


def test_empty_quoted_data_and_physical_error_line_after_blank_header_prefix(tmp_path):
    path = tmp_path / "users.csv"
    path.write_text('\n\nid,name\n1,""\n\n2,Ada,extra\n')

    with pytest.raises(ValueError, match="line 6 has 3 value\\(s\\)"):
        load_feeder("users", str(path))


def test_empty_quoted_data_after_blank_header_prefix_is_preserved(tmp_path):
    path = tmp_path / "users.csv"
    path.write_text('\n\nid,name\n1,""\n')

    assert load_feeder("users", str(path)).rows == ({"id": "1", "name": ""},)
