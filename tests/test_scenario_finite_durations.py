import pytest

from pywrkr.assertions import StepAssertions
from pywrkr.config import (
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    check_scenario_steps,
    load_scenario,
)
from tests.test_scenario_load_checks import refused


@pytest.mark.parametrize("field", ["hold", "assert_max_latency"])
@pytest.mark.parametrize(
    "suffix,value",
    [
        ("yaml", ".inf"),
        ("yaml", ".nan"),
        ("yaml", "-.inf"),
        ("json", "1e999"),
        ("json", "9" * 400),
        ("json", '"' + "9" * 400 + 'ms"'),
    ],
)
def test_non_finite_scenario_duration_is_usage_error(tmp_path, capsys, field, suffix, value):
    target = '"ws": "ws://127.0.0.1:1/ws"' if field == "hold" else '"path": "/"'
    path = tmp_path / f"scenario.{suffix}"
    path.write_text('{"steps": [{' + target + f', "{field}": {value}' + "}]}")
    with pytest.raises(ValueError, match=f"Scenario step 1 '{field}'.*finite"):
        load_scenario(str(path))
    message = refused(capsys, str(path), "-n", "1")
    assert field in message
    assert "finite" in message


@pytest.mark.parametrize("value", [float("inf"), float("nan"), -1.0, 10**400])
@pytest.mark.parametrize("field", ["hold", "max_latency"])
def test_step_built_in_python_needs_a_finite_duration(field, value):
    if field == "hold":
        step = ScenarioStep(path="ws://127.0.0.1:1/ws", ws="ws://127.0.0.1:1/ws", hold=value)
    else:
        step = ScenarioStep(path="/", assertions=StepAssertions(max_latency=value))
    config = BenchmarkConfig(url="http://127.0.0.1:1/", scenario=Scenario(steps=[step]))
    with pytest.raises(ValueError, match=f"step 1 '{field}' must be finite"):
        check_scenario_steps(config)


def test_zero_hold_still_loads(tmp_path):
    path = tmp_path / "scenario.yaml"
    path.write_text('steps: [{ws: "ws://127.0.0.1:1/ws", hold: 0}]')
    assert load_scenario(str(path)).steps[0].hold == 0
