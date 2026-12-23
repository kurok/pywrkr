"""A scenario that cannot work is refused before the run (#554, #558, #560)."""

import json

import pytest

import pywrkr
from pywrkr.config import (
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    check_scenario_steps,
    load_scenario,
)
from pywrkr.feeders import Feeder, validate_unique_capacity
from pywrkr.main import _build_parser, _parse_and_validate_args

URL = "http://127.0.0.1:1"
WS = "ws://127.0.0.1:1/feed"


def write(tmp_path, steps, **top):
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps({"steps": steps, **top}))
    return str(path)


def unique_scenario(tmp_path, rows, steps=1):
    (tmp_path / "rows.csv").write_text("id\n" + "".join(f"{i}\n" for i in range(rows)))
    return write(
        tmp_path,
        [{"path": "/${d.id}"}] * steps,
        data={"d": {"file": "rows.csv", "strategy": "unique"}},
    )


def cli(path, *args):
    parser = _build_parser()
    namespace = parser.parse_args(["--scenario", path, *args, URL])
    return _parse_and_validate_args(parser, namespace)


def refused(capsys, path, *args):
    with pytest.raises(SystemExit) as exc:
        cli(path, *args)
    assert exc.value.code == 64
    return capsys.readouterr().err


@pytest.mark.parametrize("suffix", ["json", "yaml"])
@pytest.mark.parametrize("value", [12, None, {"key": 1}, ["a"]])
def test_invalid_header_value_is_a_step_usage_error(tmp_path, capsys, suffix, value):
    import yaml

    data = {"steps": [{"path": "/a"}, {"path": "/b", "headers": {"X-Count": value}}]}
    path = tmp_path / f"scenario.{suffix}"
    path.write_text(json.dumps(data) if suffix == "json" else yaml.safe_dump(data))
    message = refused(capsys, str(path), "-n", "1")
    assert "Step 2" in message and "headers" in message and "string" in message
    assert "Traceback" not in message


def test_yaml_header_names_must_be_strings(tmp_path, capsys):
    path = tmp_path / "scenario.yaml"
    path.write_text("steps:\n  - path: /\n    headers: {12: 'value'}\n")
    assert "Step 1" in refused(capsys, str(path), "-n", "1")


def test_quoted_header_stays_a_string(tmp_path):
    path = tmp_path / "scenario.yaml"
    path.write_text("steps:\n  - path: /\n    headers: {X-Count: '12'}\n")
    assert load_scenario(str(path)).steps[0].headers == {"X-Count": "12"}


# -- think_time ---------------------------------------------------------------

BAD_THINK_TIMES = ["1", True, -1, -0.5, float("inf"), float("nan"), [1], {}]


@pytest.mark.parametrize("value", BAD_THINK_TIMES)
def test_bad_step_think_time_is_refused(tmp_path, value):
    path = write(tmp_path, [{"path": "/a"}, {"path": "/b", "think_time": value}])
    with pytest.raises(ValueError, match="Scenario step 2 'think_time' must be a number or null"):
        load_scenario(path)


@pytest.mark.parametrize("value", BAD_THINK_TIMES)
def test_bad_scenario_think_time_is_refused(tmp_path, value):
    path = write(tmp_path, [{"path": "/a"}], think_time=value)
    with pytest.raises(ValueError, match="Scenario 'think_time' must be a number or null"):
        load_scenario(path)


@pytest.mark.parametrize("value", [None, 0, 0.5, 2])
def test_good_think_time_loads(tmp_path, value):
    path = write(tmp_path, [{"path": "/a", "think_time": value}], think_time=value)
    scenario = load_scenario(path)
    assert scenario.steps[0].think_time == value
    assert (scenario.think_time or 0) == (value or 0)


def test_hand_built_think_time_is_refused():
    for scenario in (
        Scenario(steps=[ScenarioStep(path="/a", think_time="1")]),
        Scenario(think_time="1", steps=[ScenarioStep(path="/a")]),
    ):
        with pytest.raises(ValueError, match="'think_time' must be a number"):
            check_scenario_steps(BenchmarkConfig(url=URL, scenario=scenario))


# -- ws assertions -------------------------------------------------------------


@pytest.mark.parametrize(
    "key,value",
    [
        ("assert_json", {"$.a": 999}),
        ("assert_header", {"X-Id": "1"}),
        ("assert_body_regex", "a"),
        ("assert_max_latency", "1us"),
    ],
)
def test_ws_step_assertion_is_refused(tmp_path, key, value):
    path = write(tmp_path, [{"ws": WS, key: value}])
    with pytest.raises(ValueError, match=f"'{key}'.*expect_message_contains"):
        load_scenario(path)


def test_ws_step_null_assertion_still_loads(tmp_path):
    scenario = load_scenario(write(tmp_path, [{"ws": WS, "assert_json": None}]))
    assert scenario.steps[0].ws == WS


def test_hand_built_ws_step_with_assertions_is_refused():
    scenario = Scenario(steps=[ScenarioStep(path=WS, ws=WS, assert_status=200)])
    with pytest.raises(ValueError, match="not evaluated on a 'ws' step"):
        check_scenario_steps(BenchmarkConfig(url=URL, scenario=scenario))


# -- undeclared data sets -------------------------------------------------------


@pytest.mark.parametrize(
    "step",
    [
        {"path": "/${nope.col}"},
        {"path": "/", "headers": {"X-Id": "${nope.col}"}},
        {"method": "POST", "path": "/", "body": {"id": ["${nope.col}"]}},
        {"ws": WS, "send": "${nope.col}"},
    ],
)
def test_undeclared_data_set_is_refused_without_data_flags(tmp_path, capsys, step):
    message = refused(capsys, write(tmp_path, [step]))
    assert "not declared" in message


def test_data_flag_can_still_supply_the_set(tmp_path):
    (tmp_path / "rows.csv").write_text("col\n1\n")
    path = write(tmp_path, [{"path": "/${nope.col}"}])
    cli(path, "--data", f"nope={tmp_path / 'rows.csv'}")


def test_unknown_column_in_ws_send_is_refused(tmp_path):
    (tmp_path / "rows.csv").write_text("id\n1\n")
    path = write(tmp_path, [{"ws": WS, "send": "${d.nope}"}], data={"d": {"file": "rows.csv"}})
    with pytest.raises(ValueError, match="has no field 'nope'"):
        load_scenario(path)


def test_keep_literal_and_extracted_variables_are_accepted(tmp_path):
    cli(write(tmp_path, [{"path": "/${nope.col}"}], on_template_error="keep_literal"))
    cli(write(tmp_path, [{"path": "/a", "extract": {"t": {"json": "$.t"}}}, {"path": "/${t}"}]))


def test_library_run_refuses_an_undeclared_data_set(tmp_path):
    scenario = load_scenario(write(tmp_path, [{"path": "/${nope.col}"}]))
    with pytest.raises(ValueError, match="not declared"):
        pywrkr.run(URL, scenario=scenario, num_requests=1, duration=None)


def test_check_accepts_a_data_set_with_an_empty_shard():
    scenario = Scenario(
        steps=[ScenarioStep(path="/${d.id}")],
        data={"d": Feeder(name="d", strategy="sequential", rows=())},
    )
    # A distributed worker can get no rows of a small consuming set.
    check_scenario_steps(BenchmarkConfig(url=URL, scenario=scenario))


# -- unique capacity -------------------------------------------------------------


@pytest.mark.parametrize(
    "args", [("-d", "2"), ("-c", "3", "-d", "2"), ("-n", "20"), ("-c", "3", "-n", "20")]
)
def test_connections_count_as_users(tmp_path, capsys, args):
    err = refused(capsys, unique_scenario(tmp_path, 2), *args)
    assert "strategy 'unique'" in err


@pytest.mark.parametrize(
    "rows,args",
    [
        (10, ("-d", "2")),
        (2, ("-c", "2", "-d", "2")),
        (2, ("-n", "2")),  # fewer requests than connections
        (5, ("-c", "100", "-n", "5")),
        (2, ("-u", "2", "-c", "50", "-d", "2")),
    ],
)
def test_enough_rows_are_accepted(tmp_path, rows, args):
    cli(unique_scenario(tmp_path, rows), *args)


def test_distributed_counts_connections_per_node(tmp_path, capsys):
    path = unique_scenario(tmp_path, 5)
    master = ("--master", "--bind", "127.0.0.1", "--expect-workers", "2", "-c", "3", "-d", "2")
    message = refused(capsys, path, *master)
    assert "at least 6" in message


def test_fewer_requests_than_users_across_nodes():
    feeder = Feeder(name="d", strategy="unique", rows=({"id": "1"},) * 3)
    validate_unique_capacity({"d": feeder}, users=10, num_requests=3, steps=1, nodes=2)
    with pytest.raises(ValueError, match="at least 4"):
        validate_unique_capacity({"d": feeder}, users=10, num_requests=4, steps=1, nodes=2)
