"""Keep the shipped sample outputs in examples/ in step with the tool (#329).

The artifacts are regenerated with ``python examples/regenerate.py``; these
tests fail when the JSON results or the terminal report's sections change
without that being re-run.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shlex
from pathlib import Path

import pytest

from pywrkr.config import load_scenario
from tests.collector_fixture import CollectorReceiver
from tests.helpers import cli, run_main

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
RUN_NAMES = [
    "basic-benchmark",
    "rate-limited",
    "traffic-profile-sine",
    "user-simulation",
    "latency-breakdown",
    "threshold-check",
]
# Keys each mode adds on top of a plain run's.
RATE_KEYS = {
    "rate_limit_waits",
    "target_rps",
    "rate_achieved",
    "rate_shortfall_pct",
    "rate_verdict",
}
MODE_KEYS = {
    "threshold-check": {"thresholds"},
    "rate-limited": RATE_KEYS,
    "traffic-profile-sine": RATE_KEYS | {"traffic_profile"},
    "latency-breakdown": {"latency_breakdown"},
}


def _sections(text: str) -> list[str]:
    """The report's section titles: the lines right after a ``====`` rule."""
    lines = text.splitlines()
    return [
        line.strip()
        for prev, line in zip(lines, lines[1:])
        if re.fullmatch(r"=+", prev) and re.match(r"  [A-Z]", line)
    ]


@pytest.fixture(scope="module")
def live_run(tmp_path_factory):
    """A short plain run against a local server: (terminal text, JSON results)."""
    out = tmp_path_factory.mktemp("live") / "run.json"
    with CollectorReceiver() as server:
        done = run_main("-c", "2", "-d", "1", "--json", str(out), f"{server.url}/")
    assert done.returncode == 0
    return done.stdout, json.loads(out.read_text())


def test_example_json_has_the_current_schema(live_run):
    _, results = live_run
    current = set(results)
    basic = set(json.loads((EXAMPLES / "basic-benchmark.json").read_text()))
    assert basic == current, "regenerate examples/ with python examples/regenerate.py"
    for name in RUN_NAMES:
        shipped = json.loads((EXAMPLES / f"{name}.json").read_text())
        assert current <= set(shipped), f"{name}.json lacks {sorted(current - set(shipped))}"
        assert set(shipped) - current == MODE_KEYS.get(name, set()), name
        # The nested run configuration drifts too.
        extra = {"pool_size"} if name == "user-simulation" else set()
        assert set(shipped["config"]) == set(results["config"]) | extra, name


def test_example_outputs_match_the_current_report(live_run):
    text, _ = live_run
    shipped = (EXAMPLES / "basic-benchmark-output.txt").read_text()
    assert _sections(shipped) == _sections(text)
    for name in RUN_NAMES:
        out = (EXAMPLES / f"{name}-output.txt").read_text()
        # The preamble went to logging.info, which the CLI does not print.
        assert "Running benchmark" not in out and "Running user simulation" not in out, name
        assert "BENCHMARK RESULTS" in _sections(out), name


def _readme_import_commands() -> list[list[str]]:
    text = (EXAMPLES / "README.md").read_text().replace("\\\n", " ")
    lines = [shlex.split(line) for line in text.splitlines() if line.startswith("pywrkr ")]
    return [argv[1:] for argv in lines if argv[1] in ("har-import", "openapi-import")]


@pytest.mark.parametrize("argv", _readme_import_commands(), ids=lambda argv: Path(argv[-1]).name)
def test_an_imported_example_is_what_its_command_writes(argv, tmp_path):
    out = tmp_path / "out"
    assert argv[-2] == "-o"
    done = cli(*argv[:-1], str(out), cwd=EXAMPLES.parent)
    assert done.returncode == 0, done.stderr
    shipped = (EXAMPLES.parent / argv[-1]).read_text()
    assert shipped == out.read_text(), "run: python examples/regenerate.py imports"


def test_the_script_runs_the_import_commands_of_the_readme():
    spec = importlib.util.spec_from_file_location("regenerate", EXAMPLES / "regenerate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert len(module.IMPORTS) == 4
    assert module.IMPORTS == _readme_import_commands()


@pytest.mark.parametrize(
    "path",
    [*EXAMPLES.glob("*scenario*.json"), *EXAMPLES.parent.glob("infra/*/scenarios/*.json")],
    ids=lambda path: path.name,
)
def test_a_shipped_scenario_loads(path):
    assert load_scenario(str(path)).steps


def test_ci_threshold_example_matches_the_verdict_table():
    """Every rule in the manual's first SLO transcript must come from its command."""
    guide = (EXAMPLES.parent / "docs" / "ci.md").read_text(encoding="utf-8")
    section = guide.split("## Thresholds\n", 1)[1]
    command = section.split("```bash\n", 1)[1].split("```", 1)[0]
    args = shlex.split(command.replace("\\\n", " "))
    rules = [args[i + 1] for i, arg in enumerate(args) if arg in ("--th", "--threshold")]
    transcript = section.split("```text\n", 1)[1].split("```", 1)[0]
    rows = re.findall(r"^ +(.+?) {2,}\S+ +(PASS|FAIL) *$", transcript, re.M)
    assert rules
    assert f"SLO Threshold Results (GET {args[1]}):" in transcript
    assert [rule for rule, _ in rows] == rules
    assert any(status == "FAIL" for _, status in rows) == ("SOME FAILED" in transcript)
