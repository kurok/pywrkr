"""Every option that sets the load is recorded and compared (#722)."""

import json
from dataclasses import fields, replace

import pytest

from pywrkr.compare import config_differences
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, WebSocketConfig
from pywrkr.reporting import _config_snapshot
from pywrkr.traffic_profiles import parse_traffic_profile
from tests.helpers import cli

PLAIN = BenchmarkConfig(url="http://h.test/a", rate=20.0)
USERS = BenchmarkConfig(url="http://h.test/a", users=5, think_time=0.01)
SOCKET = BenchmarkConfig(url="ws://h.test/a", websocket=WebSocketConfig(messages=["x"]))

# Option: (the config to change, the other value).
COMPARED = {
    "connections": (PLAIN, 3),
    "duration": (PLAIN, 3.0),
    "num_requests": (PLAIN, 100),
    "timeout_sec": (PLAIN, 1.0),
    "keepalive": (PLAIN, False),
    "http2": (PLAIN, True),
    "read_body": (PLAIN, False),
    "max_response_bytes": (PLAIN, 1234),
    "rate": (PLAIN, 21.0),
    "rate_ramp": (PLAIN, 200.0),
    "traffic_profile": (PLAIN, parse_traffic_profile("spike:multiplier=10")),
    "users": (USERS, 6),
    "ramp_up": (USERS, 2.0),
    "think_time": (USERS, 1.0),
    "think_time_jitter": (USERS, 0.1),
    "url": (PLAIN, "http://other.test/a"),
    "websocket": (SOCKET, WebSocketConfig(messages=["x"], message_interval=0.1)),
    "scenario": (PLAIN, Scenario(name="s", steps=[ScenarioStep("/")])),
}
# What is requested, how the run is judged, and what is written.
NOT_COMPARED = {
    *("method", "headers", "body", "basic_auth", "cookies", "session_cookies", "random_param"),
    *("follow_redirects", "ssl_config", "verify_content_length"),
    *("allow_partial", "fail_on_rate", "thresholds", "baseline", "save_baseline", "fail_on"),
    *("strict_config", "compare_format"),
    *("verbosity", "csv_output", "html_output", "json_output", "live_dashboard", "html_report"),
    *("latency_breakdown", "_quiet", "tags", "otel_endpoint", "prom_remote_write"),
    "export_interval",
    # Has no effect on the load (#726).
    "threads",
    # Set by a distributed master for its workers; the cluster's rate is compared.
    *("rate_nodes", "rate_shard"),
}


def _results(config):
    concurrency = config.users if config.users is not None else config.connections
    return json.loads(json.dumps({"config": _config_snapshot(config, concurrency)}))


def test_a_new_option_must_be_put_in_one_of_the_lists():
    assert set(COMPARED) | NOT_COMPARED == {field.name for field in fields(BenchmarkConfig)}
    assert not set(COMPARED) & NOT_COMPARED


@pytest.mark.parametrize("option", COMPARED)
def test_a_different_load_is_reported(option):
    config, value = COMPARED[option]
    assert config_differences(_results(config), _results(config)) == []
    changed = replace(config, **{option: value})
    assert config_differences(_results(config), _results(changed)) != []


def test_a_setting_of_another_mode_adds_no_line():
    lines = config_differences(_results(PLAIN), _results(replace(PLAIN, users=5)))
    assert [line.split(":")[0] for line in lines] == ["mode", "connections", "users"]


def test_the_http_response_limit_is_skipped_when_unrecorded_or_inapplicable():
    current = _results(replace(PLAIN, max_response_bytes=1234))
    assert current["config"]["max_response_bytes"] == 1234
    old = _results(PLAIN)
    del old["config"]["max_response_bytes"]
    assert config_differences(old, current) == []
    assert config_differences(current, old) == []
    socket = _results(SOCKET)
    assert socket["config"]["max_response_bytes"] is None
    assert not any("max_response_bytes" in line for line in config_differences(socket, current))


def test_the_scenario_think_time_wins():
    steps = [ScenarioStep("/")]
    own = replace(USERS, scenario=Scenario(name="s", steps=steps, think_time=2.0))
    assert _results(own)["config"]["think_time"] == 2.0
    unset = replace(USERS, scenario=Scenario(name="s", steps=steps))
    assert _results(unset)["config"]["think_time"] == 0.01


def test_an_older_file_still_compares_cleanly():
    old = _results(USERS)
    for name in ("rate_ramp", "traffic_profile", "ramp_up", "think_time", "think_time_jitter"):
        del old["config"][name]
    assert config_differences(old, _results(replace(USERS, think_time=1.0, ramp_up=3.0))) == []


def test_strict_config_exits_1(tmp_path):
    for name, config in (("a", USERS), ("b", replace(USERS, think_time=1.0))):
        data = {**_results(config), "requests_per_sec": 1.0, "total_requests": 5}
        (tmp_path / f"{name}.json").write_text(json.dumps(data))
    done = cli("compare", str(tmp_path / "a.json"), str(tmp_path / "b.json"), "--strict-config")
    assert done.returncode == 1
    assert "think_time: baseline 0.01 vs current 1.0" in done.stdout + done.stderr
