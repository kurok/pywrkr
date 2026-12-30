"""Check the output paths of a pywrkr Action run before publishing results.

The Action reads ``baseline`` after the benchmark, when ``results-file`` and
``save-baseline`` already hold this run, and writes ``summary-file`` last. This
check runs before any request, so it also has to recognise files that the
benchmark has yet to create.
"""

from __future__ import annotations

import argparse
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


def _is_device(path: str) -> bool:
    """True for ``/dev/null`` and the like, which several reports may share."""
    return os.path.exists(path) and not os.path.isfile(path)


def validate_baseline_paths(
    baseline: str,
    save_baseline: str,
    results_file: str,
    *,
    summary_file: str = "",
    html_report: str = "",
    csv: str = "",
) -> str | None:
    """Check the Action's path inputs before the benchmark.

    Args:
        baseline: The ``baseline`` input, a path or a glob.
        save_baseline: The ``save-baseline`` input.
        results_file: The ``results-file`` input.
        summary_file: The ``summary-file`` input. The Markdown report goes there,
            and so does the short one that explains a failed summary.
        html_report: The ``html-report`` input.
        csv: The ``--csv`` file from the ``args`` input.

    Returns:
        An error message when two of the files are the same, or when *baseline*
        names or matches one of the files this run writes, otherwise None.
    """
    resolved_results = os.path.realpath(results_file) if results_file else ""
    if os.path.lexists(resolved_results) and not os.path.isfile(resolved_results):
        return f"results-file {results_file!r} must name a regular file."
    data = {"save-baseline": save_baseline, "results-file": results_file}
    reports = {"summary-file": summary_file, "html-report": html_report, "--csv": csv}
    outputs = {
        label: path
        for label, path in (data | reports).items()
        if path and not (label in reports and _is_device(path))
    }
    for (first, one), (second, other) in combinations(outputs.items(), 2):
        if _same_file(one, other):
            return f"{first} and {second} name the same file. Use different files."
    if not baseline:
        return None
    for label, target in outputs.items():
        if _baseline_reads(baseline, target):
            reason = (
                "so this run would be compared with itself"
                if label in data
                else "which is a report and not pywrkr results"
            )
            return (
                f"baseline {baseline!r} includes the {label} file {target!r}, {reason}. "
                f"Use a different {label} path."
            )
    return None


#: The path options of pywrkr that matter here, each with the shortest prefix
#: that argparse still accepts for it.
_PATH_OPTIONS = {
    "--baseline": "--base",
    "--save-baseline": "--sa",
    "--html-report": "--html-",
    "--csv": "--cs",
}


def _cli_paths(raw_args: str) -> dict[str, str]:
    """Read the path options in ``args``.

    pywrkr checks these against each other, but it cannot know the final path of
    the results, which the Action stages, or the Markdown report.
    """
    # Let the runner's argparse handle short clusters and '=' just as pywrkr does.
    # Only -k, -l, -R and -w can precede -e in a cluster. Other short options
    # consume their own value, which may itself start with "e".
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("-k", "-l", "-R", "-w", action="store_true")
    parser.add_argument("-c", "-d", "-n", "-t", "-m", "-H", "-b", "-p", "-A", "-C", "-v", "-u")
    parser.add_argument("-e", dest="--csv", default="")
    for option, shortest in _PATH_OPTIONS.items():
        aliases = [option[:n] for n in range(len(shortest), len(option) + 1)]
        parser.add_argument(*aliases, dest=option, default="")
    try:
        parsed, _ = parser.parse_known_args(shlex.split(raw_args))
    except (ValueError, argparse.ArgumentError):
        # The run step reports tokenization and usage errors.
        return dict.fromkeys(_PATH_OPTIONS, "")
    return {option: vars(parsed)[option] for option in _PATH_OPTIONS}


def main() -> int:
    """Check the inputs in the environment; return 64 (usage error) on an overlap."""
    cli = _cli_paths(os.environ.get("PYWRKR_ARGS", ""))
    results_file = os.environ.get("RESULTS_FILE", "")
    summary_file = os.environ.get("SUMMARY_FILE", "")
    # The input comes last on the command line, so it wins over the same option in `args`.
    error = validate_baseline_paths(
        os.environ.get("BASELINE", ""),
        os.environ.get("SAVE_BASELINE", "") or cli["--save-baseline"],
        results_file,
        summary_file=summary_file,
        html_report=os.environ.get("HTML_REPORT", "") or cli["--html-report"],
        csv=cli["--csv"],
    )
    # pywrkr reads a --baseline from `args` before it writes anything, so a glob
    # that matches an output is fine there. Only the same file is refused. The
    # Markdown report is no result: it would spoil the set for the next run.
    baseline = cli["--baseline"]
    if error is None and baseline:
        if results_file and _same_file(baseline, results_file):
            error = "--baseline in args and results-file name the same file. Use different files."
        elif summary_file and not _is_device(summary_file):
            if _baseline_reads(baseline, summary_file):
                error = "--baseline in args names or matches summary-file. Use a different file."
    if error:
        print(f"::error::{error}")
        return 64
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
