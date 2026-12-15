"""Per-endpoint baselines for ``--url-file`` runs (#425).

A baseline for a URL-file run is the same document ``--json`` writes for one
(``mode: "multi_url"``, one entry per endpoint). Each endpoint of the current
run is paired with the baseline endpoint that has the same *key* (``METHOD`` plus
the redacted URL, see :func:`endpoint_key`) and gets its own verdict from the
single-run comparison in :mod:`pywrkr.compare`.

Endpoints that are only in the current run (NEW) or only in the baseline
(REMOVED) cannot be compared. They are reported, and they fail the run only
under ``--strict-config``.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from typing import Sequence, TextIO

from pywrkr.compare import (
    SCHEMA_VERSION,
    ComparisonReport,
    FailOn,
    ResultsError,
    _json_payload,
    _read_document,
    compare_results,
    render_report,
)
from pywrkr.config import BenchmarkConfig, loggable_url
from pywrkr.exit_codes import EXIT_FAILED, EXIT_REGRESSION, combine_exit_codes
from pywrkr.multi_types import HTTP_METHODS, MultiUrlResult, UrlEntry
from pywrkr.reporting import all_requests_failed, build_multi_url_json

_GLOB_CHARS = "*?["


def endpoint_key(method: str, url: str) -> str:
    """The identity of an endpoint: its method and its redacted URL.

    ``loggable_url`` drops userinfo, path parameters, the fragment and every query
    value, so a rotated token still matches and no credential reaches a key, the
    saved file or any output. The price is that URLs differing only in those parts
    share a key; :func:`check_multi_url_baseline` rejects such a URL file.
    """
    return f"{method.upper()} {loggable_url(url, keep_query_names=True)}"


def _entry_keys(entries: Sequence[UrlEntry]) -> list[str]:
    return [endpoint_key(e.method, e.url) for e in entries]


def check_multi_url_baseline(
    entries: Sequence[UrlEntry],
    baseline: "str | None",
    save_baseline: "str | None",
) -> None:
    """Refuse a ``--url-file`` baseline setup that cannot work, before any request.

    A no-op when neither ``baseline`` nor ``save_baseline`` is set.

    Raises:
        ValueError: ``baseline`` is a glob (averaging per endpoint is not
            supported), both flags name the same file, or two entries share a key.
    """
    if not baseline and not save_baseline:
        return
    if baseline and any(ch in baseline for ch in _GLOB_CHARS) and not os.path.isfile(baseline):
        raise ValueError(
            f"--baseline {baseline!r} is a glob; with --url-file it must name one file "
            "saved by a --url-file run (averaging several runs per endpoint is not supported)"
        )
    if baseline and save_baseline and os.path.realpath(baseline) == os.path.realpath(save_baseline):
        raise ValueError(
            "--baseline and --save-baseline name the same file; the run would overwrite "
            "the baseline it is compared with. Save to a different file"
        )
    seen: dict[str, int] = {}
    for number, key in enumerate(_entry_keys(entries), 1):
        if key in seen:
            raise ValueError(
                "--save-baseline/--baseline need distinct endpoints, but entries "
                f"{seen[key]} and {number} are both {key!r} (query values are redacted); "
                "use separate URL files"
            )
        seen[key] = number


def load_multi_baseline(path: str) -> dict:
    """Load a baseline saved by a ``--url-file`` run.

    Raises:
        ResultsError: The file is unreadable, is a single-run result, is not shaped
            like a ``--url-file`` result, or has two endpoints with one key.
    """
    data = _read_document(path)
    if data.get("mode") != "multi_url":
        raise ResultsError(
            f"{path}: is a single-run result; --url-file needs a baseline saved by a --url-file run"
        )
    endpoints = data.get("endpoints")
    if not isinstance(endpoints, list) or not endpoints:
        raise ResultsError(f"{path}: a --url-file result must list at least one endpoint")
    seen: dict[str, int] = {}
    for number, entry in enumerate(endpoints, 1):
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("method"), str)
            or not isinstance(entry.get("url"), str)
            or "total_requests" not in entry
        ):
            raise ResultsError(
                f"{path}: endpoint #{number} lacks 'method', 'url' or 'total_requests'; "
                "it does not look like pywrkr --url-file output"
            )
        if entry["method"].upper() not in HTTP_METHODS:
            # The value is not echoed: a hand-edited file must not print arbitrary text.
            raise ResultsError(f"{path}: endpoint #{number} has an unknown HTTP method")
        steps = entry.get("step_stats")
        runs = entry.get("baseline_runs")
        if (steps is not None and not isinstance(steps, dict)) or (
            runs is not None and (isinstance(runs, bool) or not isinstance(runs, int) or runs < 1)
        ):
            raise ResultsError(
                f"{path}: endpoint #{number} has a malformed 'step_stats' or 'baseline_runs'"
            )
        version = entry.get("schema_version", SCHEMA_VERSION)
        if not isinstance(version, int) or version > SCHEMA_VERSION:
            raise ResultsError(
                f"{path}: endpoint #{number} has schema_version {version!r}, newer than this "
                f"pywrkr understands (supported: {SCHEMA_VERSION}). Upgrade pywrkr or "
                "regenerate the file."
            )
        key = endpoint_key(entry["method"], entry["url"])
        if key in seen:
            raise ResultsError(
                f"{path}: endpoints #{seen[key]} and #{number} are both {key!r}; "
                "a baseline needs distinct endpoints"
            )
        seen[key] = number
    return data


@dataclass
class EndpointComparison:
    """One endpoint present in both the baseline and the current run."""

    index: int
    method: str
    url: str
    report: ComparisonReport
    #: This endpoint's own gate code: 3 for a regression, 1 for a config
    #: mismatch under ``--strict-config``, else 0.
    exit_code: int = 0
    interrupted: bool = False


@dataclass
class MultiComparison:
    """The per-endpoint verdicts of a ``--url-file`` run, and what could not be compared."""

    endpoints: list[EndpointComparison] = field(default_factory=list)
    #: ``(index, key)`` of endpoints that ran but have no baseline entry.
    new: list[tuple[int, str]] = field(default_factory=list)
    #: Keys that are in the baseline but not in the URL file.
    removed: list[str] = field(default_factory=list)
    #: ``(index, key)`` of URL-file entries an interrupt kept from running.
    not_run: list[tuple[int, str]] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    rules: list[FailOn] = field(default_factory=list)
    strict: bool = False
    #: The gate's code for each result of the current run, in order.
    result_codes: list[int] = field(default_factory=list)
    #: The gate's code for the removed endpoints (they have no result to carry it).
    removed_code: int = 0

    @property
    def exit_code(self) -> int:
        """The gate's own code, before it is combined with the runs' codes."""
        return combine_exit_codes(*self.result_codes, self.removed_code)

    @property
    def regressed(self) -> bool:
        return any(c.report.regressed for c in self.endpoints)

    @property
    def failed(self) -> list[EndpointComparison]:
        return [c for c in self.endpoints if c.exit_code != 0]


def _split_key(key: str) -> tuple[str, str]:
    method, _, url = key.partition(" ")
    return method, url


def compare_multi_results(
    baseline_doc: dict,
    current_doc: dict,
    entry_keys: Sequence[str],
    rules: "Sequence[FailOn] | None" = None,
    sources: "Sequence[str] | None" = None,
    strict: bool = False,
) -> MultiComparison:
    """Compare every endpoint of *current_doc* with the baseline endpoint of its key.

    Args:
        baseline_doc: A document accepted by :func:`load_multi_baseline`.
        current_doc: The ``build_multi_url_json`` document of this run.
        entry_keys: The key of every URL-file entry, in file order. Entries past
            the end of ``current_doc["endpoints"]`` did not run.
        rules: The ``--fail-on`` rules, applied to each matched endpoint.
        sources: The baseline path(s), shown in each comparison.
        strict: ``--strict-config``: a config mismatch, a NEW or a REMOVED
            endpoint gives 1.
    """
    rules = list(rules or [])
    base_by_key = {
        endpoint_key(e["method"], e["url"]): e for e in baseline_doc.get("endpoints", [])
    }
    current = current_doc.get("endpoints", [])
    codes = [0] * len(current)
    result = MultiComparison(sources=list(sources or []), rules=rules, strict=strict)

    for index, (key, endpoint) in enumerate(zip(entry_keys, current), 1):
        base = base_by_key.get(key)
        if base is None:
            result.new.append((index, key))
            if strict:
                codes[index - 1] = EXIT_FAILED
            continue
        report = compare_results(base, endpoint, rules, result.sources)
        interrupted = bool(endpoint.get("interrupted"))
        report.label = f"#{index} {key}" + (" (interrupted, partial)" if interrupted else "")
        gate = EXIT_FAILED if strict and report.config_warnings else report.exit_code
        method, url = _split_key(key)
        result.endpoints.append(EndpointComparison(index, method, url, report, gate, interrupted))
        codes[index - 1] = gate

    result.not_run = [(i, k) for i, k in enumerate(entry_keys, 1) if i > len(current)]
    wanted = set(entry_keys)
    result.removed = [k for k in base_by_key if k not in wanted]
    if result.removed and strict:
        result.removed_code = EXIT_FAILED
        if codes:
            codes[-1] = combine_exit_codes(codes[-1], EXIT_FAILED)
    if not result.endpoints and rules and not strict and codes:
        # Nothing was evaluated, and an unchecked rule fails.
        codes = [EXIT_REGRESSION] * len(codes)
    result.result_codes = codes
    return result


def _closing_line(comparison: MultiComparison) -> str:
    n = len(comparison.endpoints)
    if not n:
        if comparison.rules:
            line = "no endpoint matched the baseline; the --fail-on rules were not evaluated"
        else:
            line = "no endpoint matched the baseline"
    else:
        noun = "endpoint" if n == 1 else "endpoints"
        failed = comparison.failed
        if not comparison.rules and not comparison.strict:
            line = f"{n} {noun} compared, no --fail-on rules"
        elif not failed:
            line = f"all {n} compared {noun} passed the gate"
        else:
            names = ", ".join(f"#{c.index} {c.method} {c.url}" for c in failed)
            line = f"{len(failed)} of {n} compared {noun} failed the gate ({names})"
    unmatched = len(comparison.new) + len(comparison.removed)
    if unmatched:
        # A reader must not take the line above for an all-clear.
        line += f"; {unmatched} NEW/REMOVED endpoint(s) not compared"
        if comparison.strict:
            line += ", fail under --strict-config"
        elif n or not comparison.rules:  # with rules and no match, the run itself fails
            line += ", not gated"
    return line


def _json_document(comparison: MultiComparison) -> dict:
    def ref(index: "int | None", key: str) -> dict:
        method, url = _split_key(key)
        out: dict = {} if index is None else {"index": index}
        out.update(method=method, url=url)
        return out

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "multi_url",
        "regressed": comparison.regressed,
        "exit_code": comparison.exit_code,
        "baseline_sources": comparison.sources,
        "endpoints": [
            {"index": c.index, "method": c.method, "url": c.url, **_json_payload(c.report)}
            for c in comparison.endpoints
        ],
        "new_endpoints": [ref(i, k) for i, k in comparison.new],
        "removed_endpoints": [ref(None, k) for k in comparison.removed],
        "not_run_endpoints": [ref(i, k) for i, k in comparison.not_run],
    }


def render_multi_report(
    comparison: MultiComparison, fmt: str = "table", file: "TextIO | None" = None
) -> None:
    """Write the per-endpoint comparisons and the NEW/REMOVED/NOT RUN lines."""
    out = file if file is not None else sys.stdout
    if fmt == "json":
        json.dump(_json_document(comparison), out, indent=2, allow_nan=False)
        print(file=out)
        return
    markdown = fmt == "markdown"
    for item in comparison.endpoints:
        render_report(item.report, fmt, out)

    def shown(key: str) -> str:
        # A raw "<redacted>" would be read as an HTML tag in markdown.
        return f"`{key}`" if markdown else key

    new_note = (
        "(no baseline, fails --strict-config)"
        if comparison.strict
        else ("(no baseline, not gated)")
    )
    removed_note = (
        "(in the baseline only, fails --strict-config)"
        if comparison.strict
        else ("(in the baseline only)")
    )
    lines = (
        [("NEW", new_note, key) for _, key in comparison.new]
        + [("REMOVED", removed_note, key) for key in comparison.removed]
        + [("NOT RUN", "(interrupted)", key) for _, key in comparison.not_run]
    )
    closing = _closing_line(comparison)
    print(file=out)
    if markdown:
        for tag, note, key in lines:
            print(f"- **{tag}** {note}: {shown(key)}", file=out)
        print(f"- **BASELINE:** {closing}", file=out)
    else:
        for tag, note, key in lines:
            print(f"  {tag} {note}: {key}", file=out)
        print(f"  BASELINE: {closing}", file=out)


def _save_skip_reason(results: list[MultiUrlResult], interrupted: bool) -> "str | None":
    """Why this run must not replace a baseline file, or ``None`` when it may.

    Judged on the runs' own codes, before the gate adds its own: a regression
    (3) or a threshold breach (2) still has complete numbers worth saving.
    """
    if interrupted or any(r.interrupted for r in results):
        return "the run was interrupted"
    for index, r in enumerate(results, 1):
        if all_requests_failed(r.stats) or r.exit_code == EXIT_FAILED:
            return f"endpoint #{index} failed"
    return None


def _write_baseline(path: str, document: dict) -> None:
    """Write *document* to *path* like ``--json`` does: a plain open and write.

    The text is built first, so a non-finite number (``allow_nan=False``) raises
    before the file is touched and an existing baseline stays as it was. The
    path is opened as given, so a symlink, ``/dev/stdout`` or a file in a
    directory that cannot take new files behaves as it does for a single run.
    """
    text = json.dumps(document, indent=2, allow_nan=False)
    with open(path, "w") as handle:
        handle.write(text)


def _fail(results: list[MultiUrlResult], everything: bool) -> None:
    targets = results if everything else results[-1:]
    for r in targets:
        r.exit_code = combine_exit_codes(r.exit_code, EXIT_FAILED)


def run_multi_baseline_gate(
    results: list[MultiUrlResult],
    entries: Sequence[UrlEntry],
    config: BenchmarkConfig,
    interrupted: bool,
    file: "TextIO | None" = None,
) -> None:
    """Apply ``--baseline`` per endpoint, then write ``--save-baseline``.

    The results' ``exit_code`` is updated in place with each gate code, so the
    combined summary file and the process exit code carry the gate's verdict.

    A baseline file is only replaced by a run that completed: not when it was
    interrupted and not when an endpoint failed (see :func:`_save_skip_reason`).
    """
    if not results or not (config.baseline or config.save_baseline):
        return
    out = file if file is not None else sys.stdout
    # Judged first: the gate's codes below must not change the decision.
    skip_reason = _save_skip_reason(results, interrupted)

    if config.baseline:
        try:
            baseline_doc = load_multi_baseline(config.baseline)
        except ResultsError as exc:
            print(f"\n  ERROR: {exc}", file=sys.stderr)
            _fail(results, everything=True)
        else:
            current = build_multi_url_json(results, interrupted=interrupted, config=config)
            comparison = compare_multi_results(
                baseline_doc,
                current,
                _entry_keys(entries),
                config.fail_on,
                [config.baseline],
                config.strict_config,
            )
            render_multi_report(comparison, config.compare_format, out)
            _announce(comparison)
            for r, code in zip(results, comparison.result_codes):
                r.exit_code = combine_exit_codes(r.exit_code, code)
            if comparison.removed_code:
                _fail(results, everything=False)

    if not config.save_baseline:
        return
    if skip_reason is not None:
        print(f"\n  Baseline not saved to {config.save_baseline}: {skip_reason}", file=sys.stderr)
        return
    document = build_multi_url_json(results, interrupted=interrupted, config=config)
    try:
        _write_baseline(config.save_baseline, document)
    except (OSError, ValueError) as exc:
        print(f"\n  ERROR: could not write baseline: {exc}", file=sys.stderr)
        _fail(results, everything=False)
        return
    print(f"\n  Baseline written to: {config.save_baseline}", file=out)


def _announce(comparison: MultiComparison) -> None:
    """Say on stderr what the gate left out (or failed on), whatever the stdout format."""
    names = [f"NEW {k}" for _, k in comparison.new] + [f"REMOVED {k}" for k in comparison.removed]
    if comparison.strict:
        mismatched = [
            f"#{c.index} {c.method} {c.url}"
            for c in comparison.endpoints
            if c.report.config_warnings
        ]
        if mismatched:
            print(
                "\n  ERROR: --strict-config is set and the run configurations differ "
                f"({', '.join(mismatched)})",
                file=sys.stderr,
            )
        if names:
            print(
                "\n  ERROR: --strict-config is set and the endpoints differ from the "
                f"baseline ({'; '.join(names)})",
                file=sys.stderr,
            )
    elif names and comparison.rules and not comparison.endpoints:
        # Nothing was compared, so the rules fail the run: do not call it unaffected.
        print(
            f"\n  WARNING: no endpoint matched the baseline ({'; '.join(names)})",
            file=sys.stderr,
        )
    elif names:
        print(
            f"\n  WARNING: {len(names)} endpoint(s) not gated, run exit code unaffected "
            f"({'; '.join(names)}); --strict-config makes this exit 1",
            file=sys.stderr,
        )
