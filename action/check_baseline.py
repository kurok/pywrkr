"""Check the output paths of a pywrkr Action run before publishing results.

The Action reads ``baseline`` after the benchmark, when ``results-file`` and
``save-baseline`` already hold this run. This check runs before any request, so
it also has to recognise files that the benchmark has yet to create.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import shlex
from itertools import combinations


def _same_file(first: str, second: str) -> bool:
    """True for one real path or, when both files exist, one inode (a hard link)."""
    if os.path.realpath(first) == os.path.realpath(second):
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _pattern_will_match(pattern: str, path: str) -> bool:
    """True when ``glob.glob(pattern)`` would return *path* once the file exists.

    The directory part is expanded by ``glob`` itself, so symlinks, ``..`` and a
    non-recursive ``**`` behave as they do when pywrkr expands the baseline.
    """
    pattern_dir, pattern_name = os.path.split(pattern)
    path_dir, name = os.path.split(path)
    if name.startswith(".") and not pattern_name.startswith("."):
        return False  # glob skips hidden files
    if not fnmatch.fnmatch(name, pattern_name):
        return False
    directories = glob.glob(pattern_dir) if pattern_dir else [os.curdir]
    return any(_same_file(directory, path_dir or os.curdir) for directory in directories)


def _baseline_reads(baseline: str, target: str) -> bool:
    """True when *baseline* (a path or a glob) will read *target* after the run."""
    if _same_file(baseline, target):
        return True
    # As in pywrkr: the name of an existing file is a path, whatever characters it has.
    if not any(ch in baseline for ch in "*?[") or os.path.isfile(baseline):
        return False
    if any(_same_file(path, target) for path in glob.glob(baseline)):
        return True
    # A symlink whose target does not exist yet creates the file it points to.
    return any(_pattern_will_match(baseline, path) for path in {target, os.path.realpath(target)})


def validate_baseline_paths(
    baseline: str,
    save_baseline: str,
    results_file: str,
    summary_file: str = "",
    html_report: str = "",
) -> str | None:
    """Check the Action's path inputs before the benchmark.

    Args:
        baseline: The ``baseline`` input, a path or a glob.
        save_baseline: The ``save-baseline`` input.
        results_file: The results-file input.
        summary_file: Markdown destination for both normal and fallback reports.
        html_report: The HTML report destination.

    Returns:
        An error message when *baseline* names or matches one of the files this
        run writes, otherwise None.
    """
    resolved_results = os.path.realpath(results_file) if results_file else ""
    if os.path.lexists(resolved_results) and not os.path.isfile(resolved_results):
        return f"results-file {results_file!r} must name a regular file."
    outputs = {
        "save-baseline": save_baseline,
        "results-file": results_file,
        "summary-file": summary_file,
        "html-report": html_report,
    }
    for (left, a), (right, b) in combinations(outputs.items(), 2):
        if a and b and _same_file(a, b):
            return f"{left} and {right} name the same file. Use different files."
    if not baseline:
        return None
    for label, target in outputs.items():
        if target and _baseline_reads(baseline, target):
            return (
                f"baseline {baseline!r} includes the {label} file {target!r}, so this run "
                f"would be compared with itself. Use a different {label} path."
            )
    return None


def _cli_baseline_paths(raw_args: str) -> tuple[str, str]:
    """Read the path options the Action's staged --json would hide from pywrkr."""
    try:
        tokens = iter(shlex.split(raw_args))
    except ValueError:
        # The run step reports tokenization errors.
        return "", ""

    baseline = save_baseline = ""
    for token in tokens:
        if token == "--":
            break
        flag, separator, value = token.partition("=")
        if flag.startswith("--base") and "--baseline".startswith(flag):
            baseline = value if separator else next(tokens, "")
        elif flag.startswith("--sa") and "--save-baseline".startswith(flag):
            save_baseline = value if separator else next(tokens, "")
    return baseline, save_baseline


def main() -> int:
    """Check the inputs in the environment; return 64 (usage error) on an overlap."""
    baseline, save_baseline = _cli_baseline_paths(os.environ.get("PYWRKR_ARGS", ""))
    save_baseline = os.environ.get("SAVE_BASELINE", "") or save_baseline
    results_file = os.environ.get("RESULTS_FILE", "")
    summary_file = os.environ.get("SUMMARY_FILE", "")
    error = validate_baseline_paths(
        os.environ.get("BASELINE", ""),
        save_baseline,
        results_file,
        summary_file,
        os.environ.get("HTML_REPORT", ""),
    )
    # pywrkr reads a --baseline from `args` before it writes anything, so a glob
    # that matches an output is fine there. Only the same file is refused.
    for label, target in (("results-file", results_file), ("summary-file", summary_file)):
        if error is None and baseline and target and _same_file(baseline, target):
            error = f"--baseline in args and {label} name the same file. Use different files."
    if error:
        print(f"::error::{error}")
        return 64
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
