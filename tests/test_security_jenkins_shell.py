"""TARGET_URL must reach the Jenkins agent's shell as data, never as code (#482).

A double-quoted Groovy string inserts a build parameter before the shell parses
the line, so a quote in the value ends the argument and the rest runs as
commands. Jenkins cannot run here, so these tests read the pipeline and run the
shell command that it contains.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_JENKINSFILE = _ROOT / "infra" / "jenkins" / "Jenkinsfile"

# `"` also covers `"""`, the other Groovy string that interpolates.
_INTERPOLATING_SH = re.compile(r'\bsh\s*\(?\s*"|\bscript:\s*"')
_VALIDATOR_COMMAND = re.compile(
    r"script:\s*'(python3 infra/jenkins/validate_target_url\.py [^']*)'"
)


def _validator_command() -> str:
    match = _VALIDATOR_COMMAND.search(_JENKINSFILE.read_text())
    assert match, "the validator is not called from a single-quoted Groovy string"
    return match.group(1)


def _run(command: str, url: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "-c", command],
        cwd=_ROOT,
        env={**os.environ, "PYWRKR_TARGET_URL": url, **extra_env},
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_no_sh_step_uses_an_interpolating_string():
    # Blank the comment lines instead of dropping them, to keep line numbers.
    code = re.sub(r"(?m)^[ \t]*//.*$", "", _JENKINSFILE.read_text())
    lines = [code.count("\n", 0, m.start()) + 1 for m in _INTERPOLATING_SH.finditer(code)]
    assert not lines, f"sh step with a double-quoted Groovy string at line(s) {lines}"


@pytest.mark.parametrize(
    "payload",
    [
        "'; touch MARK; echo '",
        "$(touch MARK)",
        "`touch MARK`",
        '"; touch MARK; "',
    ],
)
def test_validator_command_is_inert_for_shell_metacharacters(tmp_path, payload):
    mark = tmp_path / "injected"
    # A loopback literal: the validator rejects it without a DNS lookup.
    result = _run(_validator_command(), "http://127.0.0.1/" + payload.replace("MARK", str(mark)))
    assert not mark.exists(), "the URL was run as a shell command"
    assert result.returncode == 1, result.stderr
    assert "not a public address" in result.stderr


def test_validator_receives_the_url_unchanged(tmp_path):
    stub = tmp_path / "python3"
    stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    stub.chmod(0o755)
    url = "https://example.com/a?b=1&c=it's $HOME *"
    path = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    result = _run(_validator_command(), url, PATH=path)
    assert result.stdout.splitlines() == ["infra/jenkins/validate_target_url.py", url]
