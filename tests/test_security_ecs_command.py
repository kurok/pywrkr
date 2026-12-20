"""The ECS master task must receive pywrkr arguments as argv, never through a shell (#483).

The multi-region master module joined every argument into one `sh -c` string, so
shell metacharacters in a Jenkins parameter ran as commands, and the default
threshold `p95 < 500ms` became a redirect. Terraform cannot run in CI, so these
tests read the modules and run the constant wrapper script that they contain.
"""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_MODULES = {
    "single-region": _ROOT / "infra/terraform/modules/ecs-service-pywrkr/main.tf",
    "multi-region": _ROOT / "infra/multi-region/terraform/modules/pywrkr-master/main.tf",
}
_VARIABLES = _ROOT / "infra/multi-region/terraform/variables.tf"

_SCRIPT = re.compile(r'master_shell_script\s*=\s*join\("\\n",\s*\[(.*?)\n\s*\]\)', re.S)
_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')

_modules = pytest.mark.parametrize("module", _MODULES.values(), ids=_MODULES.keys())


def _script_body(module: pathlib.Path) -> str:
    match = _SCRIPT.search(module.read_text())
    assert match, 'master_shell_script = join("\\n", [...]) not found'
    return match.group(1)


def _script_text(module: pathlib.Path) -> str:
    lines = [s.replace('\\"', '"') for s in _STRING.findall(_script_body(module))]
    return "\n".join(lines)


@_modules
def test_master_runs_arguments_as_positional_parameters(module):
    text = module.read_text()
    assert re.search(
        r'entryPoint\s*=\s*\["sh",\s*"-c",\s*local\.master_shell_script,\s*"sh"\]', text
    )
    assert re.search(r"command\s*=\s*local\.pywrkr_args", text)


@_modules
def test_master_script_is_constant(module):
    body = _script_body(module)
    assert '\\"$@\\"' in body
    for forbidden in ("var.", "local.", "${"):
        assert forbidden not in body


@_modules
def test_master_script_does_not_execute_arguments(module, tmp_path):
    results = tmp_path / "results.json"
    script = _script_text(module).replace("/tmp/results.json", str(results))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "pywrkr"
    stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > args.txt\nexit 3\n")
    stub.chmod(0o755)
    args = [
        "--threshold",
        "p95 < 500ms",
        "https://example.com;touch PWNED;$(touch PWNED)`touch PWNED`",
    ]
    result = subprocess.run(
        ["sh", "-c", script, "sh", *args],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert not (tmp_path / "PWNED").exists(), "an argument was run as a shell command"
    received = (tmp_path / "args.txt").read_text().splitlines()
    assert received[: len(args)] == args
    assert received[len(args) :] == ["--json", str(results)]
    assert result.returncode == 3


_VALIDATED = ["target_url", "thresholds", "scenario_file", "otel_endpoint", "prom_remote_write"]


def _variable_block(name: str) -> str:
    match = re.search(rf'variable "{name}" \{{.*?\n\}}\n', _VARIABLES.read_text(), re.S)
    assert match, f"variable {name} not found"
    return match.group(0)


@pytest.mark.parametrize("name", _VALIDATED)
def test_multi_region_variables_are_validated(name):
    assert "validation {" in _variable_block(name)


_REGIONS = 'regions={"us-east-1"={enabled=true,vpc_cidr="10.1.0.0/16",az_count=2,worker_count=2}}'
_STEP = "step:Step 1: GET /x:p95 < 500ms"


def _plan(workdir: pathlib.Path, *variables: str) -> subprocess.CompletedProcess[str]:
    cmd = ["terraform", "plan", "-input=false", "-no-color", "-var", _REGIONS]
    for variable in variables:
        cmd += ["-var", variable]
    return subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, timeout=120)


@pytest.fixture(scope="module")
def terraform_dir(tmp_path_factory):
    workdir = tmp_path_factory.mktemp("tfvalidate")
    shutil.copy(_VARIABLES, workdir / "variables.tf")
    init = subprocess.run(
        ["terraform", "init", "-backend=false", "-input=false", "-no-color"],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert init.returncode == 0, init.stderr
    return workdir


@pytest.mark.skipif(shutil.which("terraform") is None, reason="terraform is not installed")
class TestTerraformValidation:
    @pytest.mark.parametrize(
        "bad",
        [
            "target_url=--worker",
            "target_url=https://a b",
            'thresholds=["-x"]',
            "scenario_file=/scenarios/../etc/passwd",
        ],
    )
    def test_multi_region_validation_rejects_bad_values(self, terraform_dir, bad):
        result = _plan(terraform_dir, "target_url=https://example.com", bad)
        assert result.returncode != 0, result.stdout
        assert "Invalid value for variable" in result.stderr, result.stderr

    @pytest.mark.parametrize(
        "variables",
        [
            ["target_url=https://example.com", 'thresholds=["p95 < 500ms","error_rate < 5%"]'],
            ["target_url=https://example.com", f'thresholds=["{_STEP}"]'],
            ["target_url=https://example.com", "scenario_file=/scenarios/api-flow.json"],
        ],
    )
    def test_multi_region_validation_accepts_good_values(self, terraform_dir, variables):
        result = _plan(terraform_dir, *variables)
        assert result.returncode == 0, result.stderr
