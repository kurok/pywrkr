#!/usr/bin/env python3
"""Exit 0 if CloudWatch JSON on stdin contains a whole-line marker for this run."""

import argparse
import json
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    args = parser.parse_args()
    if not args.run_id:
        return 1

    try:
        response = json.load(sys.stdin)
    except ValueError:
        return 1
    events = response.get("events") if isinstance(response, dict) else None
    if not isinstance(events, list) or not all(
        isinstance(event, dict) and isinstance(event.get("message"), str) for event in events
    ):
        return 1

    # Match the extractor's LF and CRLF line rule within each complete message.
    marker = f"---PYWRKR_RUN_ID={args.run_id}---"
    found = any(marker in event["message"].replace("\r\n", "\n").split("\n") for event in events)
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main())
