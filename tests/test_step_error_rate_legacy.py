"""A step whose errors were never recorded has an unknown error rate, not 0%."""

import json
import subprocess
import sys

import pytest


def document(checkout):
    # The shape pywrkr 1.5.5 wrote: step blocks hold only sample statistics.
    return {
        "duration_sec": 1.0,
        "connections": 2,
        "total_requests": 20,
        "total_errors": 10,
        "requests_per_sec": 20.0,
        "total_bytes": 200,
        "transfer_per_sec_bytes": 200.0,
        "latency": {"min": 0.001, "max": 0.002, "mean": 0.001, "median": 0.001, "stdev": 0.0},
        "percentiles": {"p50": 0.001, "p75": 0.001, "p90": 0.001, "p95": 0.002, "p99": 0.002},
        "step_stats": {"checkout": checkout},
    }


STATS = {"count": 10, "min": 0.001, "max": 0.002, "mean": 0.001, "median": 0.001, "stdev": 0.0}
LEGACY = document(STATS)  # every checkout request failed, but the file does not say so
KNOWN_BAD = document({**STATS, "errors": 10, "error_rate": 100.0})
KNOWN_GOOD = document({**STATS, "errors": 0, "error_rate": 0.0})


@pytest.fixture
def cli(tmp_path):
    def run(command, *files_then_args):
        args = []
        for number, item in enumerate(files_then_args):
            if isinstance(item, dict):
                path = tmp_path / f"doc-{number}.json"
                path.write_text(json.dumps(item), encoding="utf-8")
                item = str(path)
            args.append(item)
        return subprocess.run(
            [sys.executable, "-m", "pywrkr", command, *args],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=tmp_path,
        )

    return run


def test_threshold_on_unrecorded_step_errors_fails(cli):
    done = cli("summary", LEGACY, "--threshold", "step:checkout error_rate < 1%")
    assert done.returncode == 2, done.stdout
    assert "not measured" in done.stdout


@pytest.mark.parametrize("pair", [(LEGACY, KNOWN_BAD), (KNOWN_BAD, LEGACY)])
def test_rule_on_unrecorded_step_errors_is_unknown(cli, pair):
    done = cli("compare", *pair, "--fail-on", "step:checkout error_rate > +1")
    assert done.returncode == 3, done.stdout
    assert "[UNKNOWN]" in done.stdout


def test_glob_with_an_unrecorded_step_does_not_invent_a_rate(cli, tmp_path):
    for name, doc in (("a", LEGACY), ("b", KNOWN_BAD)):
        (tmp_path / f"base-{name}.json").write_text(json.dumps(doc), encoding="utf-8")
    done = cli("compare", "base-*.json", KNOWN_BAD, "--fail-on", "step:checkout error_rate > +1")
    assert "[UNKNOWN]" in done.stdout, done.stdout


@pytest.mark.parametrize("doc, code", [(KNOWN_GOOD, 0), (KNOWN_BAD, 2)])
def test_control_recorded_step_errors(cli, doc, code):
    done = cli("summary", doc, "--threshold", "step:checkout error_rate < 1%")
    assert done.returncode == code, done.stdout


def test_a_run_without_errors_had_none_in_its_steps(cli, tmp_path):
    clean = {**LEGACY, "total_errors": 0}
    assert cli("summary", clean, "--threshold", "step:checkout error_rate < 1%").returncode == 0
    rule = ("--fail-on", "step:checkout error_rate > +1")
    assert cli("compare", clean, KNOWN_GOOD, *rule).returncode == 0
    for name in "ab":
        (tmp_path / f"base-{name}.json").write_text(json.dumps(clean), encoding="utf-8")
    assert "[PASS]" in cli("compare", "base-*.json", KNOWN_GOOD, *rule).stdout
    assert "[FAIL]" in cli("compare", "base-*.json", KNOWN_BAD, *rule).stdout
