"""The AWS stacks start a valid run and the pipelines report its verdict (#574-#577).

Jenkins, Terraform and AWS cannot run here, so these tests read the files and
run the parts that are plain Python or shell.
"""

import importlib.util
import json
import pathlib
import re
import subprocess

import pytest

from pywrkr.config import load_scenario

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_INFRA = _ROOT / "infra"
_SINGLE = _INFRA / "jenkins" / "Jenkinsfile"
_MULTI = _INFRA / "multi-region" / "jenkins" / "Jenkinsfile"
_MODULES = [
    _INFRA / "terraform" / "modules" / "ecs-service-pywrkr" / "main.tf",
    _INFRA / "multi-region" / "terraform" / "modules" / "pywrkr-master" / "main.tf",
]
_HELPER = _INFRA / "jenkins" / "extract_results.py"

_spec = importlib.util.spec_from_file_location("extract_results", _HELPER)
assert _spec and _spec.loader
extract_results = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(extract_results)


def _events(stream, *messages):
    return [{"logStreamName": stream, "message": m} for m in messages]


def _run(stream, code, results):
    lines = [] if code is None else [f"---PYWRKR_EXIT_CODE={code}---"]
    lines += ["---PYWRKR_JSON_START---", *results, "---PYWRKR_JSON_END---"]
    return _events(stream, "banner", *lines)


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        (_run("a", 0, ['{"x":', "1}"]), ({"x": 1}, 0)),
        (_run("a", 2, ['{"x": 1}']), ({"x": 1}, 2)),
        # An unknown exit code is not a pass.
        (_run("a", None, ['{"x": 1}']), ({"x": 1}, 1)),
        (_run("a", 64, []), (None, 64)),
        (_run("a", 64, ["cat: can't open '/tmp/results.json'"]), (None, 64)),
        (_run("a", 0, []), (None, 1)),
        ([], (None, 1)),
        # A restarted master: results and code come from the same task.
        (_events("a", "---PYWRKR_EXIT_CODE=0---") + _run("b", 2, ['{"x": 2}']), ({"x": 2}, 2)),
    ],
)
def test_results_and_exit_code_of_one_run(events, expected):
    assert extract_results.extract(events) == expected


def test_helper_writes_a_failing_code_when_there_are_no_results(tmp_path):
    (tmp_path / "events.json").write_text(json.dumps({"events": []}))
    paths = [str(tmp_path / n) for n in ("events.json", "results.json", "exit_code")]
    assert extract_results.main(paths) == 1
    assert (tmp_path / "exit_code").read_text() == "1\n"
    assert not (tmp_path / "results.json").exists()


def test_multi_region_master_liveness_does_not_require_a_registration_listener():
    # After the last worker registers, the master closes the listener and
    # collects results over the existing connections. ECS tracks its process.
    task = _MODULES[1].read_text().split('resource "aws_ecs_task_definition" "master"')[1]
    container = task.split("container_definitions", 1)[1].split("\n  ])", 1)[0]
    assert re.search(r"\bessential\s*=\s*true\b", container)
    assert re.search(r"\bcontainerPort\s*=\s*var\.coordination_port", container)
    probe = re.search(r"\bhealthCheck\s*=\s*\{(.*?)\n\s*\}", container, re.S)
    if probe:
        assert "coordination_port" not in probe.group(1) and "9220" not in probe.group(1)


@pytest.mark.parametrize("module", _MODULES, ids=["single", "multi"])
def test_master_always_gets_the_url_and_a_large_enough_pool(module):
    text = module.read_text()
    assert re.search(r'connections_cmd\s*=\s*\["-c", tostring\(max\(var\.users, var\.conn', text)
    assert "[var.target_url]" in text
    assert not re.search(r"scenario_file == \"\" \?[^\n]*target_url", text)


@pytest.mark.parametrize("module", _MODULES, ids=["single", "multi"])
def test_master_wrapper_logs_the_exit_code_before_the_results(module, tmp_path):
    block = re.search(
        r"master_shell_script = join\(\"\\n\", \[(.*?)\n  \]\)", module.read_text(), re.S
    )
    assert block
    lines = [
        json.loads(line.strip().rstrip(","))
        for line in block.group(1).splitlines()
        if line.strip().startswith('"')
    ]
    fake = tmp_path / "pywrkr"
    fake.write_text("#!/bin/sh\nexit 2\n")
    fake.chmod(0o755)
    results = tmp_path / "results.json"
    results.write_text('{"x": 1}')
    script = "\n".join(lines).replace("/tmp/results.json", str(results))
    done = subprocess.run(
        ["sh", "-c", script, "sh"],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2
    assert extract_results.extract(_events("a", *done.stdout.splitlines())) == ({"x": 1}, 2)


@pytest.mark.parametrize(
    "path", sorted(_INFRA.glob("**/scenarios/*.json")), ids=lambda p: "-".join(p.parts[-3:])
)
def test_sample_scenarios_load(path):
    assert load_scenario(str(path)).steps


def test_single_region_pipeline_checks_the_verdict_and_always_stops_the_load():
    text = _SINGLE.read_text()
    assert "pywrkr-report/exit_code" in text and "stage('Check Result')" in text
    post = text[text.index("\n    post {") :]
    assert "scaleToZero()" in post[post.index("always {") :]
    assert text.index("env.TF_APPLIED = 'true'") < text.index("terraform apply")


def test_single_region_cleanup_reuses_the_pipeline_executor():
    pipeline = _SINGLE.read_text()
    assert re.search(r"pipeline\s*\{\s*agent\s+any\b", pipeline)
    post = pipeline.split("\n    post {", 1)[1].split("\n    }", 1)[0]
    always = post.split("always {", 1)[1].split("\n        }", 1)[0]
    assert not re.search(r"\bnode\s*[({]", always)
    assert always.count("cleanWs()") == 1
    assert always.index("scaleToZero()") < always.index("cleanWs()")


def test_single_region_pipeline_uses_the_chosen_region():
    text = _SINGLE.read_text()
    assert "AWS_DEFAULT_REGION = \"${params.AWS_REGION ?: 'us-east-1'}\"" in text
    # The state bucket does not move with the region, and regions share no state.
    assert '"region=${TF_STATE_REGION}"' in text
    assert 'KEY="${AWS_DEFAULT_REGION}/${TF_STATE_KEY}"' in text


def test_multi_region_repository_exists_before_the_push():
    text = _MULTI.read_text()
    order = [
        "env.TF_APPLIED = 'true'",
        "-target=module.shared",
        "stage('Push to ECR')",
        "stage('Wait for ECR Replication')",
        "stage('Terraform Apply')",
        "stage('Run Load Tests')",
    ]
    positions = [text.index(marker) for marker in order]
    assert positions == sorted(positions)


def test_multi_region_rate_is_a_shared_regional_budget():
    from pywrkr.distributed import _shard_config_load

    master = _MODULES[1]
    terraform = _INFRA / "multi-region" / "terraform"
    rate_input = next(line for line in _MULTI.read_text().splitlines() if "name: 'RATE'" in line)
    assert "per region" in rate_input.lower()
    for inputs in (terraform / "variables.tf", master.with_name("variables.tf")):
        rate = inputs.read_text().split('variable "rate" {', 1)[1].split("}", 1)[0]
        assert "per region" in rate.lower()
    assert re.search(r'\["--rate",\s*tostring\(var\.rate\)\]', master.read_text())
    for count, share in ((1, 90), (3, 30)):
        rates = [_shard_config_load({"rate": 90}, i, count)["rate"] for i in range(count)]
        assert rates == [share] * count
        assert sum(rates) == 90


def test_multi_region_unknown_exit_code_is_not_a_pass():
    text = _MULTI.read_text()
    assert "extract_results.py" in text
    assert "text: '0'" not in text and "echo '0'" not in text
