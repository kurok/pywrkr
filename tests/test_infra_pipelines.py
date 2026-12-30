"""The AWS stacks start a valid run and the pipelines report its verdict (#574-#577).

Jenkins, Terraform and AWS cannot run here, so these tests read the files and
run the parts that are plain Python or shell.
"""

import importlib.util
import json
import pathlib
import re
import shutil
import subprocess
import sys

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


def _run(stream, code, results, run_id=None):
    lines = [] if code is None else [f"---PYWRKR_EXIT_CODE={code}---"]
    lines += ["---PYWRKR_JSON_START---", *results, "---PYWRKR_JSON_END---"]
    lines += [] if run_id is None else [f"---PYWRKR_RUN_ID={run_id}---"]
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
        (_run("a", 0, ["null"]), (None, 1)),
        (_run("a", 0, ["[]"]), (None, 1)),
        (_run("a", 64, ["42"]), (None, 64)),
        ([], (None, 1)),
        # A restarted master: results and code come from the same task.
        (_events("a", "---PYWRKR_EXIT_CODE=0---") + _run("b", 2, ['{"x": 2}']), ({"x": 2}, 2)),
    ],
)
def test_results_and_exit_code_of_one_run(events, expected):
    assert extract_results.extract(events) == expected


_OLD = _run("old", 0, ['{"x": 1}'], "11-1700")
_NEW = _run("new", 2, ['{"x": 2}'], "12-1800")


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        (_OLD + _NEW, ({"x": 2}, 2)),
        (_NEW + _OLD, ({"x": 2}, 2)),
        # The earlier build finished in our window and our own master did not.
        (_OLD, (None, 1)),
        (_OLD + _NEW[:-1], (None, 1)),
        # A master from before the run id, or one that got none.
        (_run("old", 0, ['{"x": 1}']) + _run("none", 0, ['{"x": 1}'], ""), (None, 1)),
        # An id that only starts like ours.
        (_run("old", 0, ['{"x": 1}'], "12-18001"), (None, 1)),
        # ECS restarted our own master: the first complete run counts.
        (_NEW + _run("again", 0, ['{"x": 3}'], "12-1800"), ({"x": 2}, 2)),
        # Our own run failed without results, whatever the earlier one says.
        (_OLD + _run("new", 64, [], "12-1800"), (None, 64)),
    ],
)
def test_only_the_run_with_the_id_of_the_build_counts(events, expected):
    assert extract_results.extract(events, "12-1800") == expected


@pytest.mark.parametrize("line", ["response: {}", "{} (echoed)"])
def test_inline_markers_do_not_select_a_stream_or_replace_its_results(line):
    # Even a complete run belongs to another build if its id only appears inline.
    wrong_id = _OLD + _events("old", line.format("---PYWRKR_RUN_ID=12-1800---"))
    assert extract_results.extract(wrong_id + _NEW, "12-1800") == ({"x": 2}, 2)

    incomplete = _events("other", line.format("---PYWRKR_JSON_END---"))
    assert extract_results.extract(incomplete + _NEW) == ({"x": 2}, 2)

    noise = _events(
        "new",
        line.format("---PYWRKR_EXIT_CODE=0---"),
        line.format("---PYWRKR_JSON_START---"),
        '{"x": 0}',
        "---PYWRKR_JSON_END---",
    )
    assert extract_results.extract(noise + _NEW) == ({"x": 2}, 2)


def test_crlf_run_with_an_end_marker_inside_a_json_string():
    results = {"error": "response: ---PYWRKR_JSON_END---"}
    run = _run("new", 2, [json.dumps(results)], "12-1800")
    message = "\r\n".join(event["message"] for event in run) + "\r\n"
    assert extract_results.extract(_events("new", message), "12-1800") == (results, 2)


def test_helper_takes_the_run_id_from_the_command_line(tmp_path, capsys):
    (tmp_path / "events.json").write_text(json.dumps({"events": _OLD + _NEW}))
    paths = [str(tmp_path / n) for n in ("events.json", "results.json", "exit_code")]
    assert extract_results.main(["--run-id", "12-1800", *paths]) == 0
    assert (tmp_path / "exit_code").read_text() == "2\n"
    assert json.loads((tmp_path / "results.json").read_text()) == {"x": 2}
    assert extract_results.main(["--run-id", "13-1900", *paths]) == 1
    assert "13-1900" in capsys.readouterr().err
    assert (tmp_path / "exit_code").read_text() == "1\n"
    # An unset variable in the pipeline must not match a master without an id.
    with pytest.raises(SystemExit):
        extract_results.main(["--run-id", "", *paths])


@pytest.fixture(params=[_SINGLE, _MULTI], ids=["single", "multi"])
def poll_step(request):
    text = request.param.read_text()
    for step in re.finditer(
        r"def (?P<result>\w+) = sh\(\s*script: (?P<quote>'''|\"\"\")"
        r"(?P<script>.*?)(?P=quote),\s*(?P<mode>\w+): true\s*\)"
        r"\s*(?:\.trim\(\)\s*)?(?P<condition>if [^\n]+)",
        text,
        re.S,
    ):
        if "--filter-pattern" in step["script"] and "PYWRKR_RUN_ID" in step["script"]:
            return text, step
    raise AssertionError("Could not find the CloudWatch polling step")


def test_pipeline_waits_for_and_reads_only_its_own_run(poll_step):
    text, step = poll_step
    assert 'env.PYWRKR_RUN_ID = "${env.BUILD_NUMBER}-${System.currentTimeMillis()}"' in text
    assert re.search(r"run_id:\s+env\.PYWRKR_RUN_ID", text)
    assert step["mode"] == "returnStatus"
    assert step["condition"].strip() == f"if ({step['result']} == 0) {{"
    assert "--output json" in step["script"]

    command = next(line for line in text.splitlines() if "extract_results.py" in line)
    assert re.search(r'--run-id \\?"\\?\$PYWRKR_RUN_ID\\?" ', command)


_MARKER = "---PYWRKR_RUN_ID=12-1800---"
_TARGET_SAMPLE = "target-response-example-secret"


def _render_regional_poll(script):
    # Interpolate the known Groovy values before unescaping the shell dollars.
    values = {"masterLogGroup": "master logs", "startTime": "123", "region": "us-east-1"}
    for name, value in values.items():
        script = script.replace(f"${{{name}}}", value)
    assert not re.search(r"(?<!\\)(?:\\\\)*\$", script), (
        "Unescaped dollar in the regional poll script"
    )
    return script.replace(r"\$", "$")


@pytest.mark.parametrize(
    ("events", "raw_json", "aws_status", "finished"),
    [
        pytest.param(_OLD + _NEW, None, 0, True, id="current-build"),
        pytest.param(_OLD + _NEW[:-1], None, 0, False, id="old-build"),
        pytest.param(
            _events("new", f"response: {_TARGET_SAMPLE} {_MARKER}"), None, 0, False, id="inline"
        ),
        pytest.param(_events("new", f"{_MARKER}\tresponse"), None, 0, False, id="tab-suffix"),
        pytest.param(_events("new", f"\t{_MARKER}"), None, 0, False, id="tab-prefix"),
        pytest.param(_events("new", f"response\r{_MARKER}"), None, 0, False, id="bare-cr"),
        pytest.param(_events("new", f"first\n{_MARKER}\nlast"), None, 0, True, id="multiline-lf"),
        pytest.param(
            _events("new", f"first\r\n{_MARKER}\r\nlast"), None, 0, True, id="multiline-crlf"
        ),
        pytest.param(
            _events("new", "---PYWRKR_RUN_ID=", "12-1800---"), None, 0, False, id="split-events"
        ),
        pytest.param([], None, 0, False, id="no-events"),
        pytest.param([], "", 0, False, id="empty-output"),
        pytest.param([], '{"events": [', 0, False, id="malformed-json"),
        pytest.param([], '{"events": [17]}', 0, False, id="malformed-event"),
        pytest.param([], "[]", 0, False, id="unexpected-json-shape"),
        pytest.param([], "", 254, False, id="aws-error"),
        pytest.param(_NEW, None, 254, False, id="aws-error-with-marker"),
    ],
)
def test_pipeline_poll_matches_a_complete_marker(
    poll_step, tmp_path, events, raw_json, aws_status, finished
):
    _, step = poll_step
    script = step["script"]
    if step["quote"] == '"""':
        script = _render_regional_poll(script)

    fake_aws = tmp_path / "aws"
    fake_aws.write_text(
        "#!/bin/sh\n"
        'case " $* " in\n'
        '  *" --output text "*) cat "$AWS_FIXTURE/text" ;;\n'
        '  *" --output json "*) cat "$AWS_FIXTURE/json" ;;\n'
        "  *) exit 99 ;;\n"
        "esac\n"
        'exit "$AWS_STATUS"\n'
    )
    fake_aws.chmod(0o755)
    (tmp_path / "text").write_text(
        "\t".join(e["message"] for e in events if "PYWRKR_RUN_ID" in e["message"])
    )
    (tmp_path / "json").write_text(json.dumps({"events": events}) if raw_json is None else raw_json)

    done = subprocess.run(
        ["sh", "-xe", "-c", script],
        cwd=_ROOT,
        env={
            "PATH": f"{tmp_path}:{pathlib.Path(sys.executable).parent}:/usr/bin:/bin",
            "AWS_FIXTURE": str(tmp_path),
            "AWS_STATUS": str(aws_status),
            "AWS_DEFAULT_REGION": "us-east-1",
            "MASTER_LOG_GROUP": "master logs",
            "TEST_START_TIME": "123",
            "PYWRKR_RUN_ID": "12-1800",
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert (done.returncode == 0) is finished, done.stdout + done.stderr
    assert _TARGET_SAMPLE not in done.stdout + done.stderr


@pytest.mark.parametrize("module", _MODULES, ids=["single", "multi"])
def test_run_id_reaches_the_master(module):
    assert '{ name = "PYWRKR_RUN_ID", value = var.run_id }' in module.read_text()
    root = module.parents[2]
    chain = [root, module.parent] + (
        [root / "modules" / "regional"] if "multi" in str(root) else []
    )
    for folder in chain:
        assert 'variable "run_id" {' in (folder / "variables.tf").read_text()
        text = (folder / "main.tf").read_text()
        # Everything that passes one per-run setting on passes the id on too.
        if folder != module.parent:
            passed = re.findall(r"\bprom_remote_write\s*= var\.prom_remote_write", text)
            assert len(re.findall(r"\brun_id\s*= var\.run_id\n", text)) == len(passed) > 0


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
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "PYWRKR_RUN_ID": "12-1800"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2
    events = _events("a", *done.stdout.splitlines())
    assert extract_results.extract(events) == ({"x": 1}, 2)
    assert extract_results.extract(events, "12-1800") == ({"x": 1}, 2)
    assert extract_results.extract(events, "11-1700") == (None, 1)
    # The pipelines wait for this line, so nothing they need may come after it.
    assert done.stdout.splitlines()[-1] == "---PYWRKR_RUN_ID=12-1800---"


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


_RATE_ROOTS = [
    _INFRA / "terraform" / "variables.tf",
    _INFRA / "multi-region" / "terraform" / "variables.tf",
]


@pytest.mark.parametrize("path", _RATE_ROOTS, ids=["single", "multi"])
def test_terraform_refuses_a_negative_rate(path, tmp_path):
    block = re.search(r'^variable "rate" \{\n.*?^\}\n', path.read_text(), re.S | re.M).group(0)
    assert re.search(r"condition\s*=\s*var\.rate >= 0\n", block)
    terraform = shutil.which("terraform")
    if terraform is None:
        return  # the condition above is all that can be checked here
    # The variable alone needs no provider and no network.
    (tmp_path / "main.tf").write_text(block + 'output "rate" {\n  value = var.rate\n}\n')
    for rate, ok in (("-1", False), ("-0.5", False), ("0", True), ("90", True)):
        plan = subprocess.run(
            [terraform, "plan", "-input=false", "-lock=false", f"-var=rate={rate}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert (plan.returncode == 0) is ok, plan.stdout + plan.stderr
        if not ok:
            assert "rate must be 0 (unlimited)" in plan.stderr


def test_single_region_pipeline_refuses_a_negative_rate_before_terraform():
    text = _SINGLE.read_text()
    check = re.search(r"params\.RATE \?: '0'\) ==~ /(.+?)/\)\) \{\s*error\(", text)
    assert check, "RATE is not checked"
    assert check.start() < text.index("stage('Prepare Terraform Vars')")
    for value, ok in (("-1", False), ("0", True), ("90", True), ("", False), ("1.5", False)):
        assert bool(re.fullmatch(check.group(1), value)) is ok
