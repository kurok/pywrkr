"""-t/--threads is accepted but changes neither the log nor the verdict (#726)."""

import json
import re

import pytest

from pywrkr.compare import average_results, config_differences
from tests.test_usage_exit_code import cli, server

__all__ = ["server"]  # the fixture


@pytest.mark.parametrize("threads", ["1", "3", "4", "9"])
def test_every_connection_of_a_scenario_has_its_own_number(server, tmp_path, threads):
    scenario = tmp_path / "s.json"
    # A failed assertion is logged with the number of the user.
    step = {"path": "/", "assert_status": 404}
    scenario.write_text(json.dumps({"name": "s", "steps": [step]}))
    run = ("--scenario", str(scenario), "-c", "4", "-n", "8", "-t", threads, "-v", "2")
    done = cli(server, *run)
    logged = re.findall(r"Scenario user (\d+) step", done.stdout + done.stderr)
    assert len(logged) == 8
    assert set(logged) == {"0", "1", "2", "3"}


def test_strict_config_accepts_another_thread_count(server, tmp_path):
    base = tmp_path / "base.json"
    first = cli(server, "-n", "20", "-c", "4", "-t", "1", "--json", str(base))
    assert first.returncode == 0, first.stderr
    gate = ("--baseline", str(base), "--strict-config")
    done = cli(server, "-n", "20", "-c", "4", "-t", "8", *gate)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "config differs" not in done.stdout + done.stderr


def test_baseline_files_may_have_different_thread_counts():
    runs = [{"config": {"connections": 4, "threads": n}} for n in (1, 4)]
    assert config_differences(average_results(runs), {"config": {"threads": 8}}) == []


def test_the_help_says_that_it_has_no_effect():
    text = " ".join(cli("--help").stdout.split())
    assert re.search(r"--threads THREADS No effect", text)
