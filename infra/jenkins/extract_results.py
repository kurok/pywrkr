#!/usr/bin/env python3
"""Take one run's results and exit code out of the master's CloudWatch events.

Usage: extract_results.py [--run-id ID] EVENTS_JSON RESULTS_JSON EXIT_CODE_FILE

EVENTS_JSON is the output of ``aws logs filter-log-events --output json``. ECS
restarts a finished master, so the events can hold several runs. Each task has
its own log stream: the results and the exit code are read from one stream, the
first that holds a complete run.

The log group outlives a build, so the master of an earlier build can finish in
the same time window. With ``--run-id`` only the streams whose master printed
that id count. The pipelines always pass it.

An exit code that is not in the log is written as 1. An unknown result is not a
pass. The script itself exits 1 when there are no results.
"""

from __future__ import annotations

import argparse
import json
import re
import sys

_START = "---PYWRKR_JSON_START---"
_END = "---PYWRKR_JSON_END---"
_EXIT_CODE = re.compile(r"---PYWRKR_EXIT_CODE=(\d+)---")
UNKNOWN = 1


def extract(events: list[dict], run_id: str | None = None) -> tuple[dict | None, int]:
    """Return the results (None when there are none) and the exit code.

    With a ``run_id``, a stream of another run is ignored, complete or not.
    """
    streams: dict[str, list[str]] = {}
    for event in events:
        streams.setdefault(event.get("logStreamName", ""), []).append(event.get("message", ""))
    for messages in streams.values():
        # Only whole lines are markers. A response or JSON string may quote one.
        lines = "\n".join(messages).replace("\r\n", "\n").split("\n")
        if _END not in lines:
            continue
        if run_id is not None and f"---PYWRKR_RUN_ID={run_id}---" not in lines:
            continue
        exit_code = UNKNOWN
        for line in lines:
            if code := _EXIT_CODE.fullmatch(line):
                exit_code = int(code.group(1))
                break
        try:
            start = lines.index(_START) + 1
            end = lines.index(_END, start)
            results = json.loads("\n".join(lines[start:end]))
        except ValueError:
            results = None
        if not isinstance(results, dict):
            # The run wrote no usable results file, so it cannot have passed.
            return None, exit_code or UNKNOWN
        return results, exit_code
    return None, UNKNOWN


def _run_id(value: str) -> str:
    # A master that got no id prints an empty one, which identifies no run.
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise argparse.ArgumentTypeError(f"not a run id: {value!r}")
    return value


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Take one run out of the master's log events.")
    parser.add_argument("--run-id", type=_run_id, help="accept only the master of this run")
    parser.add_argument("events")
    parser.add_argument("results")
    parser.add_argument("exit_code")
    args = parser.parse_args(argv)
    with open(args.events) as handle:
        results, exit_code = extract(json.load(handle).get("events", []), args.run_id)
    with open(args.exit_code, "w") as handle:
        handle.write(f"{exit_code}\n")
    if results is None:
        of_run = f" of run {args.run_id}" if args.run_id else ""
        print(f"ERROR: no complete pywrkr results{of_run} in the master log", file=sys.stderr)
        return 1
    with open(args.results, "w") as handle:
        json.dump(results, handle, indent=2)
    print(f"Extracted the results; pywrkr exit code {exit_code}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
