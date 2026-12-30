"""``--autofind`` says when no step failed, so its count is only a lower bound (#728)."""

from __future__ import annotations

import json

import pytest

from pywrkr.ci import load_results, render_markdown
from pywrkr.config import AutofindConfig, StepResult
from pywrkr.reporting import print_autofind_summary
from pywrkr.workers import _write_autofind_json
from tests.helpers import cli, server  # noqa: F401 -- a fixture


def _step(users: int, passed: bool = True, **more) -> StepResult:
    return StepResult(users, 1.0, 0.1, 0.2, 0.3, 0.0, 9, 0, passed, **more)


def _ramp(server: str, path, *options: str):  # noqa: F811
    ramp = ["--autofind", "--start-users", "2", "--step-duration", "0.3", "--think-time", "0.05"]
    return cli(server, *ramp, "--json", str(path), *options)


def test_autofind_applies_response_limit_to_each_step(server, tmp_path):  # noqa: F811
    # The fixture serves two bytes. One byte must fail even the first step.
    path = tmp_path / "af.json"
    done = _ramp(server, path, "--max-users", "3", "--max-response-bytes", "1")
    assert done.returncode == 1, done
    (step,) = json.loads(path.read_text())["steps"]
    assert step["total_errors"] == step["total_requests"] > 0


def test_ramp_without_a_failure_reports_a_lower_bound(server, tmp_path):  # noqa: F811
    path = tmp_path / "af.json"
    done = _ramp(server, path, "--max-users", "7")
    assert done.returncode == 0, done
    assert "  Sustainable load: at least 4 users (no step failed up to --max-users 7)\n" in (
        done.stdout
    )
    assert "Maximum sustainable load" not in done.stdout
    data = json.loads(path.read_text())
    assert [s["users"] for s in data["steps"]] == [2, 4]
    assert data["max_sustainable_users"] == 4
    assert data["limit_found"] is False

    done = cli("summary", str(path))
    assert done.returncode == 0, done
    last = done.stdout.rstrip().splitlines()[-1]
    assert last == "**Max sustainable users:** at least 4 (no step failed up to --max-users 7)"


def test_first_step_that_fails_is_a_limit(server, tmp_path):  # noqa: F811
    path = tmp_path / "af.json"
    done = _ramp(server, path, "--max-users", "7", "--max-p95", "0.0000001")
    assert done.returncode == 2, done
    assert "Maximum sustainable load: could not be determined" in done.stdout
    data = json.loads(path.read_text())
    assert (data["max_sustainable_users"], data["limit_found"]) == (None, True)


@pytest.mark.parametrize(
    ("steps", "found", "limit_found", "console", "markdown"),
    [
        (
            [_step(2), _step(4, False), _step(3)],
            3,
            True,
            "Maximum sustainable load: 3 users",
            "**Max sustainable users:** 3",
        ),
        (
            [_step(2), _step(4)],
            4,
            False,
            "Sustainable load: at least 4 users (no step failed up to --max-users 5)",
            "**Max sustainable users:** at least 4 (no step failed up to --max-users 5)",
        ),
        (
            [_step(2), _step(4, False), _step(3, False, interrupted=True)],
            None,
            False,
            "Interrupted: result inconclusive",
            "**Max sustainable users:** inconclusive — the ramp was interrupted.",
        ),
    ],
)
@pytest.mark.parametrize("old_file", [False, True])
def test_wording(steps, found, limit_found, console, markdown, old_file, tmp_path, capsys):
    path = tmp_path / "af.json"
    config = AutofindConfig(url="http://h/", max_users=5, json_output=str(path))
    print_autofind_summary(steps, found, config.max_users)
    assert f"  {console}\n" in capsys.readouterr().out

    _write_autofind_json(config, steps, found)
    data = load_results(str(path))
    assert data["limit_found"] is limit_found
    if old_file:
        # 6.0.0 did not write the key. The steps say the same.
        del data["limit_found"]
    assert render_markdown(data).rstrip().splitlines()[-1] == markdown


def test_summary_without_the_ramp_limit(capsys):
    """The function is public, and ``ramp_limit`` is optional."""
    print_autofind_summary([_step(2)], 2)
    assert "  Sustainable load: at least 2 users (no step failed)\n" in capsys.readouterr().out
