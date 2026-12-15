"""Guard against comparing a pywrkr Action run against its own output."""

from __future__ import annotations

import glob
import os
import sys


def _has_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[")


def validate_baseline_paths(
    baseline: str,
    save_baseline: str,
    results_file: str,
) -> str | None:
    """Return an error message if baseline overlaps save-baseline or results-file."""
    baseline = baseline.strip()
    if not baseline:
        return None

    targets: list[tuple[str, str]] = []
    if save_baseline.strip():
        targets.append(("save-baseline", os.path.realpath(save_baseline.strip())))
    if results_file.strip():
        targets.append(("results-file", os.path.realpath(results_file.strip())))
    if not targets:
        return None

    candidates = (
        glob.glob(baseline, recursive=True)
        if _has_glob(baseline)
        else [baseline]
    )
    resolved_candidates = {os.path.realpath(p) for p in candidates}

    for label, target_real in targets:
        if target_real in resolved_candidates:
            return (
                f"baseline ({baseline!r}) must not match {label} "
                f"({target_real}); the run would compare against itself."
            )
    return None


def main() -> int:
    err = validate_baseline_paths(
        os.environ.get("BASELINE", ""),
        os.environ.get("SAVE_BASELINE", ""),
        os.environ.get("RESULTS_FILE", ""),
    )
    if err:
        print(f"::error::{err}", file=sys.stderr)
        return 64
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
