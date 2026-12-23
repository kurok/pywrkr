"""The rules that pywrkr prints as examples work when they are copied (#725)."""

from __future__ import annotations

import re

import pytest

from pywrkr.compare import parse_fail_on
from pywrkr.reporting import parse_threshold
from tests.test_usage_exit_code import cli

RULE = re.compile(r"--(fail-on|threshold)\s+'([^']+)'")


def _check_rules(text: str) -> int:
    assert "%%" not in text
    # argparse wraps the text of an option, also inside a rule.
    rules = RULE.findall(re.sub(r"\s+", " ", text))
    for option, rule in rules:
        (parse_fail_on if option == "fail-on" else parse_threshold)(rule)
    return len(rules)


@pytest.mark.parametrize(
    ("command", "rules"),
    [("", 2), ("compare", 5), ("summary", 3), ("har-import", 0), ("openapi-import", 0)],
)
def test_the_rules_in_the_help_text_parse(command, rules):
    result = cli(*filter(None, [command]), "--help")
    assert result.returncode == 0
    assert _check_rules(result.stdout) >= rules


def test_the_rule_in_the_baseline_warning_parses(tmp_path):
    baseline = tmp_path / "base.json"
    run = ["http://127.0.0.1:1/", "-n", "1", "-c", "1"]
    cli(*run, "--json", str(baseline))
    result = cli(*run, "--baseline", str(baseline))
    assert "--baseline given without --fail-on" in result.stderr
    assert _check_rules(result.stderr) == 1
