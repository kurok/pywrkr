"""One target-URL validator for the library, the CLI and a distributed worker (#391)."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

import pywrkr
from pywrkr.api import _build_config
from pywrkr.config import (
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    check_scenario_steps,
    validate_target_url,
)
from pywrkr.distributed import check_worker_target

# (url, also rejected by the CLI)
BAD_URLS = [
    ("ftp://h/", True),
    ("http://", True),
    ("http:///path", True),
    ("http://h:99999/", True),
    ("/x", True),
    ("localhost:8080", True),
    ("not-a-url", True),
    ("http://h:abc/", True),
    ("", True),
    ("http://h/a b", True),
    ("ws://h/", False),  # the CLI drives WebSocket mode for ws://
    ("http://[::1/", True),
    ("http://h:0/", True),
    ("http://:80/", True),
]


def _cli(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pywrkr", *argv],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("url", [u for u, _ in BAD_URLS])
def test_library_rejects(url):
    with pytest.raises(ValueError):
        pywrkr.run(url, connections=1, duration=1)


@pytest.mark.parametrize("url", [u for u, cli in BAD_URLS if cli])
def test_cli_exits_64(url):
    result = _cli(url, "-n", "1", "-c", "1")
    assert result.returncode == 64, result.stderr


@pytest.mark.parametrize("url", [u for u, _ in BAD_URLS])
def test_validator_rejects(url):
    with pytest.raises(ValueError):
        validate_target_url(url, allow_ws=False)


@pytest.mark.parametrize(
    "url",
    [
        "http://[::1]:8080/",
        "http://u:p@h/",
        "http://bücher.de/",
        "http://localhost/",
        "https://h",
        "https://[2001:db8::1]/",
        "http://h:65535/",
        "http://h./",
        "https://h/path?q=1#f",
        "http://127.0.0.1:1/",
        "http://${HOST}/",
    ],
)
def test_validator_accepts(url):
    validate_target_url(url)


def test_validator_allow_ws():
    validate_target_url("ws://h:9000/x", allow_ws=True)
    validate_target_url("wss://h/", allow_ws=True)
    with pytest.raises(ValueError):
        validate_target_url("ws://h/")
    with pytest.raises(ValueError):
        validate_target_url("ws://:80/", allow_ws=True)


@pytest.mark.parametrize(
    "url", ["http://u:SECRET@/", "http://u:SECRET@h:99999/x", "http://u:SECRET@h:0/"]
)
def test_messages_never_hold_the_password(url):
    with pytest.raises(ValueError) as exc:
        validate_target_url(url, context=" from master")
    assert "SECRET" not in str(exc.value)


def test_message_says_what_is_wrong():
    with pytest.raises(ValueError, match="no host"):
        validate_target_url("http:///x")
    with pytest.raises(ValueError, match="port must be 1-65535"):
        validate_target_url("http://h:99999/")
    with pytest.raises(ValueError, match="Missing target URL"):
        validate_target_url("  ")
    with pytest.raises(ValueError, match="Missing target URL"):
        validate_target_url(None)


@pytest.mark.parametrize("url", [u for u, _ in BAD_URLS if u])
def test_worker_rejects(url):
    with pytest.raises(ValueError):
        check_worker_target(BenchmarkConfig(url=url))


def test_worker_accepts_a_good_target():
    check_worker_target(BenchmarkConfig(url="http://[::1]:8080/"))


def _scenario(base_url=None, *paths):
    return Scenario(
        name="s",
        base_url=base_url,
        steps=[ScenarioStep(path=p, method="GET") for p in paths],
    )


def test_cli_and_library_agree_that_base_url_is_unused_with_a_target(tmp_path):
    """A templated base_url is not read when a target URL is given (#391)."""
    base = "http://${host}:${port}"
    scenario = tmp_path / "s.json"
    scenario.write_text(json.dumps({"base_url": base, "steps": [{"path": "/a"}], "think_time": 0}))
    result = _cli("http://127.0.0.1:1/", "--scenario", str(scenario), "-n", "1", "-c", "1")
    assert result.returncode != 64, result.stderr
    cfg = BenchmarkConfig(url="http://127.0.0.1:1/", scenario=_scenario(base, "/a"))
    _build_config(cfg, {})  # must not raise


def test_cli_accepts_ws_urls_at_validation():
    result = _cli("ws://127.0.0.1:1/", "-d", "1", "-c", "1")
    assert result.returncode != 64, result.stderr


@pytest.mark.parametrize("path", ["/a b", "/a\tb"])
def test_library_rejects_a_bad_scenario_step_path(path):
    cfg = BenchmarkConfig(url="http://127.0.0.1:1/", scenario=_scenario(None, path))
    with pytest.raises(ValueError, match="scenario step 1"):
        pywrkr.run(cfg)


def test_scenario_steps_skip_templated_paths():
    cfg = BenchmarkConfig(url="http://h/", scenario=_scenario(None, "/a/${id} x", "${base}/y z"))
    check_scenario_steps(cfg)
    check_scenario_steps(BenchmarkConfig(url="http://h/"))


def test_worker_rejects_a_bad_scenario_step_path():
    cfg = BenchmarkConfig(url="http://h/", scenario=_scenario(None, "/a b"))
    with pytest.raises(ValueError, match="scenario step 1 path from master"):
        check_worker_target(cfg)
