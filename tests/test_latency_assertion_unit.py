"""assert_max_latency without a time unit warns, as --threshold does (#736)."""

import json
import logging

import pytest

from pywrkr.config import load_scenario, parse_scenario
from pywrkr.distributed import _deserialize_scenario, _serialize_scenario
from tests.test_usage_exit_code import cli

WS = "ws://127.0.0.1:1/feed"


def _load(step):
    return parse_scenario({"steps": [{"path": "/ok"}, {"path": "/a", "name": "home", **step}]})


@pytest.mark.parametrize(
    ("value", "seconds"), [(500, 500), (0.5, 0.5), ("500", 500), (" 1.5 ", 1.5)]
)
def test_a_number_without_a_unit_warns_once_and_stays_seconds(caplog, value, seconds):
    with caplog.at_level(logging.WARNING, logger="pywrkr"):
        scenario = _load({"assert_max_latency": value})
    assert scenario.steps[1].assertions.max_latency == seconds
    (message,) = caplog.messages
    assert message.startswith("Scenario step 2 (home) 'assert_max_latency': ")
    assert f"{value!r} has no time unit; interpreting it as seconds" in message


@pytest.mark.parametrize(
    "step",
    [
        *({"assert_max_latency": value} for value in ("500ms", "1.5s", "250us", "2 s ", None)),
        {"path": WS, "ws": WS, "hold": "5"},
        {"path": WS, "ws": WS, "hold": 5},
    ],
)
def test_a_unit_or_a_hold_does_not_warn(caplog, step):
    with caplog.at_level(logging.WARNING, logger="pywrkr"):
        _load(step)
    assert caplog.messages == []


def test_a_worker_does_not_warn_about_the_seconds_it_gets(caplog):
    scenario = _load({"assert_max_latency": "500ms"})
    with caplog.at_level(logging.WARNING, logger="pywrkr"):
        received = _deserialize_scenario(_serialize_scenario(scenario))
    assert received.steps[1].assertions.max_latency == 0.5
    assert caplog.messages == []


def test_the_step_name_cannot_forge_a_log_line(caplog):
    with caplog.at_level(logging.WARNING, logger="pywrkr"):
        _load({"name": "a\nWARNING b", "assert_max_latency": 5})
    assert "\n" not in caplog.messages[0]


def test_the_command_line_shows_the_warning_once(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"steps": [{"path": "/a", "assert_max_latency": 500}]}))
    assert load_scenario(str(path)).steps
    done = cli("http://127.0.0.1:1", "--scenario", str(path), "-n", "2", "-c", "2")
    assert (done.stdout + done.stderr).count("has no time unit") == 1
