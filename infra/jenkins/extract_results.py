#!/usr/bin/env python3
"""Take one run's results and exit code out of the master's CloudWatch events.

Usage: extract_results.py EVENTS_JSON RESULTS_JSON EXIT_CODE_FILE

EVENTS_JSON is the output of ``aws logs filter-log-events --output json``. ECS
restarts a finished master, so the events can hold several runs. Each task has
its own log stream: the results and the exit code are read from one stream, the
first that holds a complete run.

An exit code that is not in the log is written as 1. An unknown result is not a
pass. The script itself exits 1 when there are no results.
"""

from __future__ import annotations

import json
import re
import sys

_END = "---PYWRKR_JSON_END---"
_RESULTS = re.compile(r"---PYWRKR_JSON_START---\s*(.+?)\s*---PYWRKR_JSON_END---", re.DOTALL)
_EXIT_CODE = re.compile(r"---PYWRKR_EXIT_CODE=(\d+)---")
UNKNOWN = 1


def extract(events: list[dict]) -> tuple[dict | None, int]:
    """Return the results (None when there are none) and the exit code."""
    streams: dict[str, list[str]] = {}
    for event in events:
        streams.setdefault(event.get("logStreamName", ""), []).append(event.get("message", ""))
    for messages in streams.values():
        text = "\n".join(messages)
        if _END not in text:
            continue
        code = _EXIT_CODE.search(text)
        exit_code = int(code.group(1)) if code else UNKNOWN
        found = _RESULTS.search(text)
        try:
            return json.loads(found.group(1) if found else ""), exit_code
        except ValueError:
            # The run wrote no usable results file, so it cannot have passed.
            return None, exit_code or UNKNOWN
    return None, UNKNOWN


def main(argv: list[str]) -> int:
    events_path, results_path, exit_code_path = argv
    with open(events_path) as handle:
        results, exit_code = extract(json.load(handle).get("events", []))
    with open(exit_code_path, "w") as handle:
        handle.write(f"{exit_code}\n")
    if results is None:
        print("ERROR: no complete pywrkr results in the master log", file=sys.stderr)
        return 1
    with open(results_path, "w") as handle:
        json.dump(results, handle, indent=2)
    print(f"Extracted the results; pywrkr exit code {exit_code}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
