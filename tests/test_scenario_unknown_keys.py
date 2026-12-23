"""A scenario key that nothing reads is refused, so a misspelled assertion cannot pass (#727)."""

import json
from pathlib import Path

import pytest

from pywrkr.config import (
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    check_scenario_steps,
    load_scenario,
    parse_scenario,
)
from tests.test_usage_exit_code import cli

ROOT = Path(__file__).parent.parent
WS = "ws://127.0.0.1:1/feed"


@pytest.mark.parametrize(
    ("step", "message"),
    [
        ({"assert_statuss": 500}, "unknown key 'assert_statuss', did you mean 'assert_status'?"),
        ({"Think_Time": 1}, "unknown key 'Think_Time', did you mean 'think_time'?"),
        ({"thinktime": None}, "unknown key 'thinktime', did you mean 'think_time'?"),
        ({"base_url": "http://h"}, "'base_url'; it belongs at the top level"),
        ({"retries": 3}, "unknown key 'retries'; expected one of name,"),
        ({True: 3}, "unknown key True; expected one of name,"),
        ({"ws": WS, "path": WS, "holdd": 1}, "unknown key 'holdd', did you mean 'hold'?"),
        ({"send": "x"}, "sets 'send', which works only on a 'ws' step"),
        ({"send": ""}, "sets 'send', which works only on a 'ws' step"),
        ({"expect_message_contains": "never"}, "sets 'expect_message_contains', which works"),
        ({"hold": "abc"}, "sets 'hold', which works only on a 'ws' step"),
        ({"hold": 5}, "sets 'hold', which works only on a 'ws' step"),
    ],
)
def test_a_step_key_that_does_nothing_is_refused(step, message):
    with pytest.raises(ValueError) as error:
        parse_scenario({"steps": [{"path": "/ok"}, {"path": "/a", **step}]})
    assert str(error.value).startswith("Scenario step 2 ")
    assert message in str(error.value)


@pytest.mark.parametrize(
    ("top", "message"),
    [
        ({"think_tme": 1}, "unknown key 'think_tme', did you mean 'think_time'?"),
        ({"assert_status": 200}, "unknown key 'assert_status'; it belongs in a step"),
        ({"users": 3}, "unknown key 'users'; expected one of name,"),
    ],
)
def test_an_unknown_top_level_key_is_refused(top, message):
    with pytest.raises(ValueError) as error:
        parse_scenario({"steps": [{"path": "/"}], **top})
    assert str(error.value).startswith("Scenario file has ")
    assert message in str(error.value)


def test_the_command_line_exits_64_before_the_run(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"steps": [{"path": "/a", "assert_statuss": 500}]}))
    done = cli("http://127.0.0.1:1", "--scenario", str(path), "-n", "2", "-c", "1")
    assert done.returncode == 64
    assert "did you mean 'assert_status'?" in done.stderr


def test_notes_and_empty_values_are_accepted():
    notes = {"description": "d", "_comment": "c", "$schema": "s", "//": "n", "#": "n", "x-n": {}}
    nothing = {"send": None, "expect_message_contains": None, "hold": 0}
    scenario = parse_scenario(
        {**notes, "steps": [{"path": "/", **notes, **nothing}, {"ws": WS, "hold": "1s", **notes}]}
    )
    assert [step.hold for step in scenario.steps] == [0, 1]


def test_a_yaml_anchor_can_be_shared(tmp_path):
    pytest.importorskip("yaml")
    path = tmp_path / "s.yaml"
    path.write_text(
        "x-auth: &auth\n  headers: {X-Key: k}\nsteps:\n  - <<: *auth\n    path: /a\n",
        encoding="utf-8",
    )
    assert load_scenario(str(path)).steps[0].headers == {"X-Key": "k"}


def test_a_step_built_in_python_follows_the_same_rule():
    step = ScenarioStep(path="/a", send="hi")
    config = BenchmarkConfig(url="http://127.0.0.1:1", scenario=Scenario(steps=[step]))
    with pytest.raises(ValueError, match="step 1 sets 'send'"):
        check_scenario_steps(config)


SHIPPED = sorted(
    path
    for folder in ("examples", "infra/scenarios", "infra/multi-region/scenarios")
    for path in (ROOT / folder).glob("*.json")
    if '"steps"' in path.read_text(encoding="utf-8")
)


@pytest.mark.parametrize("path", SHIPPED, ids=lambda path: str(path.relative_to(ROOT)))
def test_the_shipped_scenarios_load(path):
    assert load_scenario(str(path)).steps


def test_the_shipped_scenarios_are_found():
    assert {path.parent.name for path in SHIPPED} == {"examples", "scenarios"}
