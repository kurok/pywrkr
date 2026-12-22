#!/usr/bin/env python3
"""Post or update the performance report on a pull request.

Deliberately a thin shim: the decision of whether to edit or create lives in
:func:`pywrkr.ci.upsert_pr_comment`, where the test suite can reach it.
"""

from __future__ import annotations

import os
import sys
import urllib.error
from contextlib import suppress

from pywrkr.ci import upsert_pr_comment


def main() -> int:
    # A secret set from a file can end in a newline; it is not part of the token.
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    number = os.environ.get("PR_NUMBER", "")
    body_file = os.environ.get("SUMMARY_FILE", "")

    if not (token and repo and number.isdigit() and body_file):
        print("pr_comment: not enough context to comment; skipping", file=sys.stderr)
        return 0

    try:
        with open(body_file, "r", encoding="utf-8", newline="") as handle:
            body = handle.read()
        action = upsert_pr_comment(
            repo,
            int(number),
            body,
            token=token,
            api_url=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
            author=os.environ.get("COMMENT_AUTHOR", "").strip() or None,
        )
    except Exception as exc:  # noqa: BLE001 - a failed comment must not fail the run
        if isinstance(exc, urllib.error.HTTPError):
            with suppress(Exception):
                exc.close()
        print(f"pr_comment: could not post the report: {exc}", file=sys.stderr)
        return 0
    print(f"pr_comment: {action} the performance report on #{number}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
