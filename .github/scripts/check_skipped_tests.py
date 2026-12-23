#!/usr/bin/env python3
"""Fail when a test was skipped for a reason that is not expected in CI.

A test that needs an optional package skips itself without it, and the job stays
green. The job that runs this check installs every such package, so a skip that
is not listed here means that the test is not a gate.

Usage: check_skipped_tests.py JUNIT_XML
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ElementTree

#: Skips that are fine on a Linux runner with all optional packages.
EXPECTED = (
    # A workflow that no pull request starts has nothing to check.
    r"not triggered by pull_request",
    # The runner image has no terraform.
    r"terraform is not installed",
    # Two halves of one test; the Python version decides which one applies.
    r"this interpreter (can|cannot) ",
    # Needs a case-insensitive file system, such as the default one on macOS.
    r"case-sensitive filesystem",
)


def unexpected_skips(path: str) -> list[str]:
    """One line for each skipped test in the report whose reason is not in EXPECTED.

    Raises:
        ValueError: The report holds no test.
    """
    cases = list(ElementTree.parse(path).iter("testcase"))
    if not cases:
        raise ValueError(f"{path} holds no test")
    found = []
    for case in cases:
        for skip in case.iter("skipped"):
            # A module that skips itself has its reason in the text only.
            reason = f"{skip.get('message') or ''} {skip.text or ''}"
            if not any(re.search(pattern, reason) for pattern in EXPECTED):
                name = f"{case.get('classname') or ''} {case.get('name') or ''}".strip()
                found.append(f"{name}: {' '.join(reason.split())}")
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        found = unexpected_skips(argv[0])
    except (OSError, ValueError, ElementTree.ParseError) as exc:
        print(f"::error::{exc}")
        return 1
    for line in found:
        print(f"::error::Skipped test: {line}")
    if found:
        print("Install what these tests need in this job, or add the reason to EXPECTED.")
        return 1
    print("No unexpected skips.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
