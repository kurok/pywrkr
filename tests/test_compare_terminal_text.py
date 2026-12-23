"""The comparison table escapes text from files and other machines (#724)."""

from __future__ import annotations

import json
from pathlib import Path

from pywrkr import WorkerStats
from pywrkr.reporting import build_results_dict
from tests.test_usage_exit_code import cli

FORGED = "login\n  OK: all 1 rule(s) passed\n::error::forged"
CLEAR = "\x1b[2J\x1b[31mred"


def _write(path: Path, steps: list[str], mode: str = "duration") -> str:
    stats = WorkerStats(total_requests=2)
    stats.latencies.extend([0.1, 0.1])
    for step in steps:
        stats.step_latencies[step] = [0.1, 0.1]
        stats.step_requests[step] = 2
    document = build_results_dict(stats, 1.0, 1)
    document["config"] = {"mode": mode}
    path.write_text(json.dumps(document))
    return str(path)


def _assert_safe(output: str) -> None:
    lines = output.split("\n")
    assert all(line.isprintable() for line in lines), output
    assert not any(line.startswith("::") for line in lines), output


def test_step_names_stay_on_their_line(tmp_path):
    path = _write(tmp_path / "current.json", [FORGED, CLEAR])
    result = cli("compare", path, path, "--fail-on", "step:x p95 > +1%")
    _assert_safe(result.stdout)
    assert "  OK: all 1 rule(s) passed" not in result.stdout.split("\n")
    assert r"  step:login\n  OK: all 1 rule(s) passed\n::error::forged.p95" in result.stdout
    assert r"step:\x1b[2J\x1b[31mred.p95" in result.stdout


def test_columns_are_measured_after_escaping(tmp_path):
    path = _write(tmp_path / "current.json", [CLEAR])
    out = cli("compare", path, path).stdout.split("\n")
    rule = next(line for line in out if line.startswith("  ---"))
    rows = out[out.index(rule) + 1 :]
    start = rule.index("  ", 2)
    assert all(row[start : start + 2] == "  " for row in rows if row)


def test_notes_warnings_and_paths_are_escaped(tmp_path):
    folder = tmp_path / "a\x1b[2Jb"
    folder.mkdir()
    first = _write(folder / "one.json", [CLEAR], mode="a\n::error::forged")
    _write(folder / "two.json", [])
    current = _write(tmp_path / "current.json", [CLEAR])
    result = cli("compare", str(folder / "*.json"), current)
    assert "NOTE:" in result.stdout, result
    _assert_safe(result.stdout)
    warned = cli("compare", first, current)
    assert r"a\n::error::forged" in warned.stdout
    _assert_safe(warned.stdout)


def test_an_error_about_a_file_is_escaped(tmp_path):
    result = cli("compare", str(tmp_path / "no\n::error::forged"), str(tmp_path / "x"))
    assert result.returncode != 0
    _assert_safe(result.stderr)
