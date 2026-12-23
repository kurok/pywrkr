"""A YAML value that does not fit its tag is one line and exit code 64 (#850)."""

from __future__ import annotations

import pytest

from pywrkr.config import ScenarioParseError, load_scenario
from pywrkr.openapi_import import SpecError, load_spec
from tests.helpers import cli

pytest.importorskip("yaml")

BAD = [
    ("!!bool abc", "bool"),
    ('!!int ""', "int"),
    ('!!float ""', "float"),
    ("!!timestamp abc", "timestamp"),
]


@pytest.mark.parametrize("value, kind", BAD)
def test_the_scenario_error_names_the_place(tmp_path, value, kind):
    path = tmp_path / "s.yaml"
    path.write_text(f"steps:\n  - path: /a\n    x-note: {value}\n")
    with pytest.raises(ScenarioParseError) as error:
        load_scenario(str(path))
    assert str(error.value) == f"YAML at line 3, column 13: the value is not a valid {kind}"


def test_the_command_exits_with_a_usage_error(tmp_path):
    path = tmp_path / "s.yaml"
    path.write_text("steps:\n  - path: /a\n    x-note: !!bool abc\n")
    result = cli("http://127.0.0.1:1", "--scenario", str(path), "-n", "1")
    assert result.returncode == 64
    assert "line 3, column 13: the value is not a valid bool" in result.stderr


@pytest.mark.parametrize("value, kind", BAD[:3])
def test_a_spec_gets_the_same_message(tmp_path, value, kind):
    path = tmp_path / "spec.yaml"
    path.write_text(f"openapi: 3.0.0\npaths: {{}}\nx-note: {value}\n")
    with pytest.raises(SpecError, match=f"line 3, column 9: the value is not a valid {kind}"):
        load_spec(str(path))
