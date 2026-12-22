"""Values from config, files and the command line render as text in reports (#543)."""

from __future__ import annotations

import io
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from pywrkr import ci
from pywrkr.compare import compare_results, parse_fail_on, render_report
from pywrkr.markdown import code_span, inline_text
from pywrkr.multi_baseline import EndpointComparison, MultiComparison, render_multi_report
from pywrkr.reporting import parse_threshold

ROOT = Path(__file__).resolve().parent.parent
ZWSP = "\u200b"

HOSTILE = [
    "a` ![x](https://evil.invalid/p.png) `b",
    "![x](https://evil.invalid/p.png)",
    "org/repo/pull/12 org/repo/issues/12",
    "[click](https://evil.invalid/)",
    "<!-- hide the rest",
    "<img src=https://evil.invalid/p.png>",
    "ping @org/team and #12",
    "x\n\n# Forged heading",
    "x\r\n- **Passed**",
    "a | b | c",
    "see https://evil.invalid/ or www.evil.invalid",
]


def _outside_code(markdown: str) -> str:
    """*markdown* without its code spans, in which GitHub renders nothing."""
    return re.sub(r"`[^`\n]*`", "CODE", markdown.replace("\\`", ""))


def _assert_inert(markdown: str) -> None:
    text = _outside_code(markdown.replace(ci.COMMENT_MARKER, ""))
    assert "`" not in text, text
    for pattern in (
        r"(?<!\\)\[",  # links and images
        r"(?<!\\)<",  # HTML and comments
        r"[@#][A-Za-z0-9]",  # mentions and issue references, escaped or not
        r"(?<!\\)://",
        r"(?i)www\.",
        r"/(?:pull|issues)/[0-9]",
    ):
        assert not re.search(pattern, text), (pattern, text)
    assert "\r" not in markdown
    lines = markdown.splitlines()
    assert not any(line.startswith(("# ", "- **Passed")) for line in lines), markdown


def _assert_step_rows_keep_columns(markdown: str, pipes: int) -> None:
    rows = [line for line in markdown.splitlines() if line.startswith("| step:")]
    assert rows
    for row in rows:
        assert len(re.findall(r"(?<!\\)\|", row)) == pipes, row


def _results(value: str = "example.com", **overrides) -> dict:
    results = {
        "total_requests": 100,
        "total_errors": 0,
        "requests_per_sec": 10.0,
        "duration_sec": 10.0,
        "latency": {"mean": 0.01, "max": 0.1},
        "percentiles": {"p50": 0.01, "p95": 0.05, "p99": 0.09},
        "config": {"url_host": value, "mode": value, "connections": 10, "duration": 10.0},
    }
    results.update(overrides)
    return results


def _comparison(value: str):
    step = {value: {"count": 5, "p95": 0.01}}
    report = compare_results(
        _results("other", step_stats=step),
        _results(value, step_stats=step),
        [parse_fail_on("p95 > +10%")],
        [value],
    )
    assert report.config_warnings and any(value in m.metric for m in report.metrics)
    report.baseline_notes.append(value)
    report.verdicts[0].reason = value
    report.label = value
    return report


@pytest.mark.parametrize("value", HOSTILE)
def test_single_run_report_is_inert(value):
    outcome = ci.evaluate_from_results(_results(), [parse_threshold("p95 < 300ms")])[0]
    object.__setattr__(outcome.threshold, "raw_expr", value)
    body = ci.render_markdown(
        _results(value), [outcome], _comparison(value), title=value, include_marker=True
    )
    _assert_inert(body)
    _assert_step_rows_keep_columns(body, 5)
    assert body.startswith(ci.COMMENT_MARKER + "\n## ")
    assert body.splitlines()[-1] == "**Passed:** all checks green."


@pytest.mark.parametrize("value", HOSTILE)
def test_target_and_autofind_header_are_inert(value):
    _assert_inert(ci.render_markdown(_results(), target=value))
    ramp = {"mode": "autofind", "steps": [{"users": value}], "config": {"url_host": value}}
    _assert_inert(ci.render_markdown(ramp, title=value))


@pytest.mark.parametrize("value", HOSTILE)
def test_url_file_report_is_inert_and_keeps_its_columns(value):
    endpoint = {**_results(), "index": 1, "method": value, "url": value}
    results = {"mode": "multi_url", "endpoints": [endpoint], "config": {}}
    rows = ci.endpoint_outcomes(results, [parse_threshold("p95 < 1ms")])
    body = ci.render_markdown(results, rows[0][1], endpoint_rows=rows, title=value)
    _assert_inert(body)
    table = [line for line in body.splitlines() if line.startswith("| 1 |")]
    assert len(table) == 1
    assert len(re.findall(r"(?<!\\)\|", table[0])) == 8
    assert "**Failed:** 1 of 1 endpoint(s)" in body


@pytest.mark.parametrize("value", HOSTILE)
def test_compare_markdown_is_inert(value):
    out = io.StringIO()
    render_report(_comparison(value), "markdown", out)
    _assert_inert(out.getvalue())
    _assert_step_rows_keep_columns(out.getvalue(), 6)


@pytest.mark.parametrize("value", HOSTILE)
def test_url_file_comparison_is_inert(value):
    key = f"GET {value}"
    comparison = MultiComparison(
        endpoints=[EndpointComparison(1, "GET", value, _comparison(value), exit_code=3)],
        new=[(2, key)],
        removed=[key],
        not_run=[(3, key)],
        rules=[parse_fail_on("p95 > +10%")],
    )
    out = io.StringIO()
    render_multi_report(comparison, "markdown", out)
    _assert_inert(out.getvalue())
    for tag in ("NEW", "REMOVED", "NOT RUN", "BASELINE"):
        assert f"- **{tag}" in out.getvalue()


@pytest.mark.parametrize("value", HOSTILE)
def test_action_fallback_report_is_inert(value, tmp_path):
    """The report the action writes itself when pywrkr refuses its input."""
    action = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
    script = next(s for s in action["runs"]["steps"] if s.get("id") == "summary")["run"]
    fake = tmp_path / "pywrkr"
    fake.write_text("#!/bin/sh\nexit 64\n")
    fake.chmod(0o755)
    (tmp_path / "results.json").write_text("{}")
    env = {
        **os.environ,
        "PYWRKR_BIN": str(fake),
        "PYWRKR_PY": "python3",
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "RESULTS_FILE": str(tmp_path / "results.json"),
        "SUMMARY_FILE": str(tmp_path / "s.md"),
        "THRESHOLDS": "",
        "BASELINE": "",
        "FAIL_ON": "",
        "TITLE": value,
    }
    done = subprocess.run(["bash", "-c", script], env=env, cwd=tmp_path, capture_output=True)
    assert done.returncode == 0, done.stderr
    body = (tmp_path / "s.md").read_text(encoding="utf-8")
    assert "exit 64" in body
    _assert_inert(body)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Nightly soak", "Nightly soak"),
        ("error_rate: 1.5 -> 2", "error_rate: 1.5 -> 2"),
        ("_x_ *y*", r"\_x\_ \*y\*"),
        ("a\\|b", r"a\\\|b"),
        ("&lt; ~~s~~", r"\&lt; \~\~s\~\~"),
        ("a\nb", r"a\\nb"),
        ("@org #1 GH-7", f"@{ZWSP}org #{ZWSP}1 GH-{ZWSP}7"),
        ("$x$", f"{ZWSP}${ZWSP}x{ZWSP}${ZWSP}"),
        ("https://a.b www.a.b", r"https\://a.b www\.a.b"),
        (5, "5"),
    ],
)
def test_inline_text(value, expected):
    assert inline_text(value) == expected


def test_code_span():
    assert code_span("p95 < 300ms") == "`p95 < 300ms`"
    assert code_span("a`b\nc") == "`a'b\\nc`"
    assert code_span("a|b") == "`a|b`"
    assert code_span("a|b", in_table=True) == r"`a\|b`"
    assert code_span("") == code_span(None) == "`n/a`"
    assert code_span("x" * 50, limit=10) == "`xxxxxxx...`"
