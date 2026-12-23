"""One set of step rules and one numbering for every front end (#700)."""

from __future__ import annotations

import json

import pytest

import pywrkr
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, load_scenario
from pywrkr.distributed import check_worker_target
from tests.test_usage_exit_code import cli

URL = "http://127.0.0.1:9"


def _write(tmp_path, *steps, **keys):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"steps": list(steps), **keys}))
    return str(path)


BAD_STEPS = [
    ({"ws": "/ws"}, "Invalid URL scheme in scenario step 2: /ws."),
    ({"ws": "ftp://x/"}, "Invalid URL scheme in scenario step 2: ftp://x/."),
    ({"ws": "ftp://x/${id}"}, "Invalid URL scheme in scenario step 2: ftp://x/${id}."),
    ({"ws": "ws:///x"}, "URL has no host in scenario step 2"),
    ({"ws": "ws://h:0/x"}, "URL in scenario step 2 has an invalid port"),
    ({"ws": "ws://h/a b"}, "URL in scenario step 2 contains whitespace"),
    ({"path": "b"}, "Scenario step 2 path must start with '/'"),
    ({"path": "/a b"}, "URL in scenario step 2 path contains whitespace"),
    ({"path": "/", "think_time": -1}, "Scenario step 2 'think_time' must be"),
    ({"path": "/", "name": 0}, "Scenario step 2 'name' must be a string"),
    ({"path": "/b?x=${nope()}"}, "Step 2: GET /b?x=<redacted>: unknown function"),
    ({"path": "/${nope()}", "name": "home"}, "Step 2 (home): unknown function"),
]


@pytest.mark.parametrize(("step", "message"), BAD_STEPS, ids=[row[1] for row in BAD_STEPS])
def test_a_bad_step_gives_the_same_message_everywhere(tmp_path, step, message):
    with pytest.raises(ValueError) as loading:
        load_scenario(_write(tmp_path, {"path": "/a"}, step))
    assert message in str(loading.value)

    built = {**step, "path": step.get("path", step.get("ws"))}
    scenario = Scenario(steps=[ScenarioStep(path="/a"), ScenarioStep(**built)])
    with pytest.raises(ValueError) as library:
        pywrkr.run(URL, num_requests=2, duration=None, scenario=scenario)
    assert str(library.value) == str(loading.value)

    with pytest.raises(ValueError, match="tep 2"):
        check_worker_target(BenchmarkConfig(url=URL, scenario=scenario))


@pytest.mark.parametrize(
    ("step", "message"),
    [
        ("x", "Scenario step 2 must be a dict"),
        ({}, "Scenario step 2 must have a 'path' or 'ws'"),
        ({"path": "/b", "method": 5}, "Scenario step 2 'method' must be a string"),
        ({"ws": "ws://h/", "body": "x"}, "Scenario step 2 sets 'body'"),
        ({"path": "/b", "extract": 5}, "Scenario step 2 'extract' must be"),
        ({"path": "/b", "assert_status": "x"}, "Scenario step 2 'assert_status'"),
    ],
)
def test_type_errors_count_from_one_too(tmp_path, step, message):
    with pytest.raises(ValueError) as error:
        load_scenario(_write(tmp_path, {"path": "/a"}, step))
    assert str(error.value).startswith(message)


@pytest.mark.parametrize(
    "mode",
    [
        (),
        ("--master", "--bind", "127.0.0.1", "--port", "19217", "--expect-workers", "1"),
    ],
    ids=["run", "master"],
)
def test_the_command_line_refuses_the_reported_file(tmp_path, mode):
    path = _write(tmp_path, {"path": "/a"}, {"ws": "/ws"})
    done = cli(URL, "--scenario", path, "-n", "10", "-c", "1", *mode)
    assert done.returncode == 64, done
    assert "Invalid URL scheme in scenario step 2: /ws" in done.stderr
    assert "Total Requests" not in done.stdout


def test_valid_steps_still_load(tmp_path):
    path = _write(
        tmp_path,
        {"path": "/a", "name": ""},
        {"path": "", "name": None},
        {"path": "${url}"},
        {"ws": "ws://h:1/a?b"},
        {"ws": "wss://h:${port}/${users.id}"},
        {"ws": "${url}"},
        think_time=None,
    )
    scenario = load_scenario(path)
    assert [step.name for step in scenario.steps][:2] == ["Step 1: GET /a", "Step 2: GET "]
    assert scenario.think_time is None
