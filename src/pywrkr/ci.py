"""CI summaries: turn a results file into a job summary or PR comment.

The GitHub Action needs three things from a finished run — a markdown table, a
verdict, and a handful of machine-readable outputs. Doing that in inline YAML
bash would put the part most likely to be wrong in the part hardest to test, so
it lives here and the action just calls ``pywrkr summary``.

Thresholds are re-evaluated from the results file rather than re-run, using the
same metric vocabulary :mod:`pywrkr.compare` uses, so a summary and a gate can
never disagree about what ``p95`` means.
"""

from __future__ import annotations

import json
import sys
import urllib.error
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

from pywrkr.compare import (
    _PERCENT,
    _RATE,
    _SECONDS,
    RESULT_COUNTERS,
    ComparisonReport,
    _percentage,
    config_value,
    format_value,
    is_autofind_result,
    is_measurement,
    malformed_counter,
    malformed_result_field,
    metric_unit,
    metric_value,
    percentile_sample_note,
    schema_version_error,
    step_metric_value,
)
from pywrkr.config import Threshold
from pywrkr.input_files import read_input_text
from pywrkr.markdown import code_span, inline_text
from pywrkr.reporting import (
    CUT_OFF_LEGEND,
    STALLED_LEGEND,
    compare_threshold,
    unanswered_note,
)

__all__ = [
    "COMMENT_MARKER",
    "ThresholdOutcome",
    "evaluate_from_results",
    "find_marker_comment",
    "load_results",
    "render_markdown",
    "resolve_comment_author",
    "summary_outputs",
    "upsert_pr_comment",
]

#: Hidden marker that lets the action find and edit its own comment instead of
#: adding a new one on every push. Comment spam is the usual reason a bot like
#: this gets uninstalled.
COMMENT_MARKER = "<!-- pywrkr-performance-report -->"
# HTTP statuses that mean "this comment cannot be edited by this token".
_EDIT_REFUSED = (403, 404, 410)
# The identity of the workflow's own GITHUB_TOKEN (an installation token).
ACTIONS_BOT_LOGIN = "github-actions[bot]"

#: Rows shown in the headline table, as (label, metric name).
_SUMMARY_ROWS = (
    ("Requests", "total_requests"),
    ("Errors", "total_errors"),
    ("Error rate", "error_rate"),
    # The unit rides in the label: format_value renders a rate bare, which
    # reads as ambiguous next to a label that does not name the unit.
    ("Throughput (req/s)", "rps"),
    ("Latency p50", "p50"),
    ("Latency p95", "p95"),
    ("Latency p99", "p99"),
    ("Latency max", "max_latency"),
)


@dataclass(frozen=True)
class ThresholdOutcome:
    """One threshold re-evaluated against a results file."""

    threshold: Threshold
    actual: "float | None"
    passed: bool

    @property
    def expression(self) -> str:
        return self.threshold.raw_expr


def evaluate_from_results(
    results: dict, thresholds: "Iterable[Threshold] | None"
) -> list[ThresholdOutcome]:
    """Check thresholds against an already-written results file.

    A metric the run did not produce counts as a failure rather than a pass: a
    gate that silently succeeds because its metric is missing is worse than no
    gate. :func:`pywrkr.reporting.evaluate_thresholds` used to disagree, and
    substituted 0.0; it was fixed to match in #213, and
    ``TestBothPathsAgree`` fails if the two ever diverge again.
    """
    outcomes: list[ThresholdOutcome] = []
    for threshold in thresholds or ():
        # A step threshold has to read that step's block. Reading the aggregate
        # instead produced actual=None for every one of them, so per-step
        # gating failed closed in the summary path while passing in-run.
        if threshold.step is not None:
            actual = step_metric_value(results, threshold.step, threshold.metric)
        else:
            actual = metric_value(results, threshold.metric)
        passed = actual is not None and compare_threshold(
            actual, threshold.operator, threshold.value
        )
        outcomes.append(ThresholdOutcome(threshold=threshold, actual=actual, passed=passed))
    return outcomes


def _endpoint_label(index: int, endpoint: dict) -> str:
    """``#{index} {method} {url}``, as the terminal and the JSON name an endpoint.

    The URL in a ``--url-file`` result is already redacted; it is used as is.
    """
    position = endpoint.get("index") if isinstance(endpoint.get("index"), int) else index
    parts = [f"#{position}", endpoint.get("method"), endpoint.get("url") or f"endpoint {position}"]
    return " ".join(str(part) for part in parts if part)


def _check_run(result: dict, label: str) -> None:
    """Refuse a single-run document whose fields could give a wrong verdict.

    Both a single-run file and each endpoint of a ``--url-file`` file go through
    here. Older reports may omit every counter but the request count, and the
    latency blocks.

    Raises:
        ValueError: The document is malformed. The message starts with *label*.
    """
    malformed = malformed_result_field(result)
    if malformed is not None:
        raise ValueError(f"{label}: has a malformed {malformed!r}")
    counter = malformed_counter(result)
    if counter is not None:
        raise ValueError(f"{label}: expected a non-negative integer for {counter}")
    for name in ("latency", "percentiles"):
        if name in result and not isinstance(result[name], dict):
            raise ValueError(f"{label}: expected a JSON object for {name}")


def endpoint_outcomes(
    results: dict, thresholds: "Iterable[Threshold] | None"
) -> "list[tuple[str, list[ThresholdOutcome]]]":
    """Evaluate *thresholds* against every endpoint of a ``--url-file`` file.

    The top-level document of a ``--url-file`` result has no latency fields on
    purpose (they differ per endpoint), so evaluating the thresholds there found
    nothing and every latency threshold reported "not measured" — a passing
    multi-URL run could never pass ``summary`` or the GitHub Action (#459).
    Each endpoint is a complete single-run document, so the same evaluator runs
    on it. Without thresholds every endpoint has no outcomes, and ``summary``
    only reports, as it does for a single run.
    """
    wanted = list(thresholds or ())
    rows: list[tuple[str, list[ThresholdOutcome]]] = []
    endpoints = results.get("endpoints")
    if not isinstance(endpoints, list):
        raise ValueError("expected an array of endpoints")
    for index, endpoint in enumerate(endpoints, 1):
        if not isinstance(endpoint, dict):
            raise ValueError(f"endpoint #{index}: expected a JSON object")
        unsupported = schema_version_error(endpoint)
        if unsupported is not None:
            raise ValueError(f"endpoint #{index}: {unsupported}")
        _check_run(endpoint, f"endpoint #{index}")
        rows.append((_endpoint_label(index, endpoint), evaluate_from_results(endpoint, wanted)))
    return rows


def _endpoint_table_lines(results: dict) -> list[str]:
    """One row per endpoint of a ``--url-file`` result, with its own numbers."""
    endpoints = [e for e in (results.get("endpoints") or ()) if isinstance(e, dict)]
    if not endpoints:
        return []

    def shown(endpoint: dict, metric: str) -> str:
        value = metric_value(endpoint, metric)
        return "n/a" if value is None else format_value(value, metric_unit(metric))

    lines = ["", "### Endpoints", ""]
    lines.append("| # | Method | URL | Requests | Error rate | Latency p95 | Throughput (req/s) |")
    lines.append("| ---: | --- | --- | ---: | ---: | ---: | ---: |")
    for position, endpoint in enumerate(endpoints, 1):
        index = endpoint.get("index") if isinstance(endpoint.get("index"), int) else position
        lines.append(
            f"| {index} | {inline_text(endpoint.get('method') or '')} "
            f"| {code_span(endpoint.get('url'), in_table=True)} "
            f"| {shown(endpoint, 'total_requests')} | {shown(endpoint, 'error_rate')} "
            f"| {shown(endpoint, 'p95')} | {shown(endpoint, 'rps')} |"
        )
    return lines


def _endpoint_threshold_lines(
    endpoint_rows: "Sequence[tuple[str, list[ThresholdOutcome]]]",
) -> list[str]:
    """The per-endpoint threshold table for a ``--url-file`` summary."""
    lines = ["", "### Thresholds per endpoint", ""]
    lines.append("| Endpoint | Threshold | Measured | Status |")
    lines.append("| --- | --- | ---: | --- |")
    notes: list[str] = []
    for label, outcomes in endpoint_rows:
        for outcome in outcomes:
            unit = metric_unit(outcome.threshold.metric)
            actual = (
                "not measured" if outcome.actual is None else format_value(outcome.actual, unit)
            )
            status = "✅ pass" if outcome.passed else "❌ **fail**"
            lines.append(
                f"| {code_span(label, in_table=True)} "
                f"| {code_span(outcome.expression, in_table=True)} | {actual} | {status} |"
            )
            note = (
                percentile_sample_note(outcome.threshold.metric)
                if outcome.actual is None and not outcome.passed and outcome.threshold.step is None
                else None
            )
            if note is not None and note not in notes:
                notes.append(note)
    for note in notes:
        lines.extend(["", f"Note: {note}."])
    return lines


def summary_outputs(results: dict, outcomes: "Sequence[ThresholdOutcome]") -> dict[str, str]:
    """Machine-readable values for downstream workflow steps."""

    multi = results.get("mode") == "multi_url"
    if is_autofind_result(results):
        # A ramp has no single p95: report the verdict, and the step at the
        # sustainable user count, which is what a workflow branches on (#473).
        sustainable = results.get("max_sustainable_users")
        steps = [s for s in (results.get("steps") or ()) if isinstance(s, dict)]
        found = next((s for s in steps if sustainable and s.get("users") == sustainable), {})

        def _step(key: str, digits: int = 4) -> str:
            value = found.get(key)
            return "" if value is None else f"{value:.{digits}f}"

        return {
            "p50": _step("p50"),
            "p95": _step("p95"),
            "p99": _step("p99"),
            "rps": _step("rps", 2),
            "error_rate": _step("error_rate"),
            "total_requests": str(sum(int(s.get("total_requests") or 0) for s in steps)),
            "max_sustainable_users": "" if sustainable is None else str(sustainable),
            "passed": "false" if sustainable is None else "true",
        }

    def _value(metric: str) -> "float | None":
        return _multi_url_metric(results, metric) if multi else metric_value(results, metric)

    def _fmt(metric: str, digits: int = 4) -> str:
        value = _value(metric)
        return "" if value is None else f"{value:.{digits}f}"

    return {
        "p50": _fmt("p50"),
        "p95": _fmt("p95"),
        "p99": _fmt("p99"),
        "rps": _fmt("rps", 2),
        "error_rate": _fmt("error_rate", 4),
        "total_requests": str(int(_value("total_requests") or 0)),
        "passed": "true" if all(o.passed for o in outcomes) else "false",
    }


#: Counters that add up across the endpoints of a --url-file run.
_SUMMED_METRICS = frozenset(RESULT_COUNTERS)

#: Rates of a --url-file run, as the counter they divide by the summed duration.
_RATE_NUMERATORS = {"rps": "total_requests", "transfer_rate": "total_bytes"}


def _multi_url_metric(results: dict, metric: str) -> "float | None":
    """One number for a --url-file run.

    The top-level document has no latency fields on purpose (they differ per
    endpoint), so a summary that only read the top level left `p50`/`p95`/`rps`
    empty (#459). Counters are summed. Endpoints run one after another, so a
    rate is the summed count over the summed endpoint durations; adding the
    per-endpoint rates would overstate it by the number of endpoints. The error
    rate is total errors over total requests. A latency has no sum: the worst
    endpoint is the number that decides whether the run met its SLO.
    """
    endpoints = [e for e in (results.get("endpoints") or ()) if isinstance(e, dict)]
    values = [metric_value(endpoint, metric) for endpoint in endpoints]
    if metric in _SUMMED_METRICS:
        present = [v for v in values if v is not None]
        return sum(present) if present else None
    if metric in _RATE_NUMERATORS:
        counts = [metric_value(e, _RATE_NUMERATORS[metric]) for e in endpoints]
        durations = [metric_value(e, "duration") for e in endpoints]
        if not endpoints or None in counts or None in durations:
            return None
        seconds = sum(d for d in durations if d is not None)
        return sum(c for c in counts if c is not None) / seconds if seconds > 0 else None
    if metric == "error_rate":
        requests = _multi_url_metric(results, "total_requests")
        errors = _multi_url_metric(results, "total_errors")
        return None if not requests or errors is None else _percentage(errors, requests)
    worst = [v for v in values if v is not None]
    return max(worst) if worst else None


def _multi_url_label(label: str, metric: str) -> str:
    """Say in the row's label how a --url-file run's single number is made."""
    if metric in _SUMMED_METRICS:
        return label
    if metric == "error_rate":
        return f"{label} (errors / requests, all endpoints)"
    if metric in _RATE_NUMERATORS:
        return label.replace(")", ", all endpoints)") if label.endswith(")") else label
    return f"{label} (worst endpoint)"


def _row(label: str, results: dict, metric: str) -> "tuple[str, str] | None":
    value = (
        _multi_url_metric(results, metric)
        if results.get("mode") == "multi_url"
        else metric_value(results, metric)
    )
    if value is None:
        return None
    return label, format_value(value, metric_unit(metric))


def _inline_code(text: object, limit: int = 300) -> str:
    """Render *text* as one markdown code span of at most *limit* characters."""
    return code_span(text, limit=limit)


def _export_error_lines(results: dict) -> list[str]:
    """One warning per failed metrics export.

    The exporter, endpoint and error text come from the metrics endpoint, so
    each goes through :func:`_inline_code`.
    """
    lines: list[str] = []
    for err in results.get("export_errors") or ():
        lines.append("")
        lines.append(
            f"> :warning: metrics export failed ({_inline_code(err.get('exporter'))} "
            f"{_inline_code(err.get('endpoint'))}): {_inline_code(err.get('error'))}"
        )
    return lines


def _autofind_header(results: dict, target: str | None) -> list[str]:
    """The descriptor line: the ramp, not the offered pool size (#473)."""
    config = results.get("config") or {}
    descriptors = [d for d in (target or config_value(config, "url_host"),) if d]
    descriptors.append("autofind")
    start, top = config.get("start_users"), config.get("max_users")
    if isinstance(start, int) and isinstance(top, int):
        descriptors.append(f"{start}-{top} users")
    step_duration = results.get("step_duration")
    if isinstance(step_duration, (int, float)):
        descriptors.append(f"{step_duration:g}s per step")
    return descriptors


def _autofind_lines(results: dict) -> list[str]:
    """The steps table and the verdict for an ``--autofind`` result."""
    steps = [s for s in (results.get("steps") or ()) if isinstance(s, dict)]
    lines = [
        "",
        "| Users | req/s | p50 | p95 | p99 | Error rate | Step |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    notes = ""
    for step in steps:
        users = step.get("users")
        if step.get("interrupted"):
            verdict = "interrupted"
        elif step.get("measured") is False:
            verdict = "not measured"
        else:
            verdict = "pass" if step.get("passed") else "**fail**"
        note = unanswered_note(step.get("cut_off"), step.get("stalled"))
        notes += note
        # A step with no latency samples carries placeholder zeros, not
        # measurements: show a dash rather than "0.00us".
        measured = step.get("measured") is not False

        def _latency(key: str) -> str:
            return format_value(step.get(key) if measured else None, _SECONDS)

        lines.append(
            "| {users} | {rps} | {p50} | {p95} | {p99} | {err} | {verdict} |".format(
                users=inline_text(users),
                rps=format_value(step.get("rps"), _RATE),
                p50=_latency("p50"),
                p95=_latency("p95"),
                p99=_latency("p99"),
                err=format_value(step.get("error_rate"), _PERCENT),
                verdict=verdict + note,
            )
        )
    sustainable = results.get("max_sustainable_users")
    lines.append("")
    legend = [CUT_OFF_LEGEND] if "cut off" in notes else []
    if "stalled" in notes:
        legend.append(STALLED_LEGEND)
    if legend:
        lines += [f"_{' '.join(legend)}_", ""]
    if results.get("interrupted"):
        lines.append("**Max sustainable users:** inconclusive — the ramp was interrupted.")
    elif isinstance(sustainable, int):
        # Files from 6.0.0 and older have no limit_found; their steps say the same.
        if results.get("limit_found", any(not s.get("passed") for s in steps)):
            lines.append(f"**Max sustainable users:** {sustainable}")
        else:
            top = (results.get("config") or {}).get("max_users")
            limit = f" up to --max-users {top}" if isinstance(top, int) else ""
            lines.append(
                f"**Max sustainable users:** at least {sustainable} (no step failed{limit})"
            )
    else:
        lines.append("**Max sustainable users:** none found within the ramp.")
    return lines


def render_markdown(
    results: dict,
    outcomes: "Sequence[ThresholdOutcome]" = (),
    comparison: "ComparisonReport | None" = None,
    *,
    title: str = "pywrkr performance report",
    target: "str | None" = None,
    include_marker: bool = False,
    endpoint_rows: "Sequence[tuple[str, list[ThresholdOutcome]]] | None" = None,
) -> str:
    """Render the job summary / PR comment body.

    *include_marker* prepends the hidden marker the action looks for when it
    decides whether to edit its previous comment.
    """
    lines: list[str] = []
    if include_marker:
        lines.append(COMMENT_MARKER)
    lines.append(f"## {inline_text(title)}")
    lines.append("")

    multi = results.get("mode") == "multi_url"
    autofind = is_autofind_result(results)
    config = results.get("config") or {}
    if multi:
        # The mode key ("duration") says nothing about a --url-file run; name
        # the endpoints and the requests instead.
        count = results.get("endpoint_count")
        if not isinstance(count, int):
            count = len([e for e in (results.get("endpoints") or ()) if isinstance(e, dict)])
        total = _multi_url_metric(results, "total_requests")
        descriptors = [target] if target else []
        descriptors.append(f"{count} endpoint{'' if count == 1 else 's'}")
        if total is not None:
            descriptors.append(f"{int(total):,} requests")
    else:
        descriptors = [
            d for d in (target or config_value(config, "url_host"), config.get("mode")) if d
        ]
    if config.get("users"):
        descriptors.append(f"{config['users']} users")
    elif config.get("connections"):
        descriptors.append(f"{config['connections']} connections")
    if config.get("duration"):
        descriptors.append(f"{config['duration']:g}s" + (" per endpoint" if multi else ""))
    if autofind:
        # --autofind has no single run to summarise: a ramp of steps and a
        # verdict, not an empty metrics table with the pool size as the load.
        header = _autofind_header(results, target)
        lines.append(" · ".join(code_span(d) for d in header))
        lines.extend(_autofind_lines(results))
        lines.extend(_export_error_lines(results))
        return "\n".join(lines) + "\n"

    if descriptors:
        lines.append(" · ".join(code_span(d) for d in descriptors))
        lines.append("")

    lines.append("| Metric | Value |")
    lines.append("| --- | ---: |")
    for label, metric in _SUMMARY_ROWS:
        row = _row(_multi_url_label(label, metric) if multi else label, results, metric)
        if row is not None:
            lines.append(f"| {row[0]} | {row[1]} |")

    if multi:
        lines.extend(_endpoint_table_lines(results))

    if endpoint_rows and any(rows for _, rows in endpoint_rows):
        lines.extend(_endpoint_threshold_lines(endpoint_rows))

    # The per-endpoint table above already names every expression and its
    # measured value; a flat list next to it repeated each one without saying
    # which endpoint it belonged to.
    if outcomes and not endpoint_rows:
        lines.append("")
        lines.append("### Thresholds")
        lines.append("")
        seen_notes: list[str] = []
        for outcome in outcomes:
            mark = "✅" if outcome.passed else "❌"
            unit = metric_unit(outcome.threshold.metric)
            actual = (
                "not measured" if outcome.actual is None else format_value(outcome.actual, unit)
            )
            lines.append(f"- {mark} {code_span(outcome.expression)} — actual {actual}")
            step = outcome.threshold.step
            applies = step is None or isinstance((results.get("step_stats") or {}).get(step), dict)
            note = (
                percentile_sample_note(outcome.threshold.metric)
                if outcome.actual is None and not outcome.passed and applies
                else None
            )
            if note is not None and note not in seen_notes:
                seen_notes.append(note)
                lines.append(f"  Note: {note}.")

    if comparison is not None:
        lines.append("")
        lines.append("### Compared to baseline")
        lines.append("")
        if comparison.baseline_sources:
            label = ", ".join(code_span(s) for s in comparison.baseline_sources)
            if comparison.baseline_runs > 1:
                label += f" (mean of {comparison.baseline_runs} runs)"
            lines.append(f"Baseline: {label}")
            lines.append("")
        for warning in comparison.config_warnings:
            lines.append(f"> **Warning:** config differs — {inline_text(warning)}")
            lines.append("")
        for note in comparison.baseline_notes:
            lines.append(f"> **Note:** {inline_text(note)}")
            lines.append("")
        lines.append("| Metric | Baseline | Current | Change |")
        lines.append("| --- | ---: | ---: | ---: |")
        for delta in comparison.metrics:
            pct = delta.delta_pct
            lines.append(
                f"| {inline_text(delta.metric)} "
                f"| {format_value(delta.baseline, delta.unit)} "
                f"| {format_value(delta.current, delta.unit)} "
                f"| {'-' if pct is None else f'{pct:+.2f}%'} |"
            )
        if comparison.verdicts:
            lines.append("")
            for verdict in comparison.verdicts:
                mark = "⚠️" if not verdict.evaluated else ("❌" if verdict.regressed else "✅")
                lines.append(
                    f"- {mark} {code_span(verdict.rule.raw)} — {inline_text(verdict.reason)}"
                )

    lines.extend(_export_error_lines(results))
    final_line = _verdict_line(outcomes, comparison, endpoint_rows)
    if results.get("export_errors") and not final_line.startswith("**Failed:**"):
        final_line = "**Export failed:** no gate fired, but the metrics could not be exported."
    lines.append("")
    lines.append(final_line)
    lines.append("")
    return "\n".join(lines)


def _verdict_line(
    outcomes: "Sequence[ThresholdOutcome]",
    comparison: "ComparisonReport | None",
    endpoint_rows: "Sequence[tuple[str, list[ThresholdOutcome]]] | None" = None,
) -> str:
    """The one line a reviewer actually reads.

    For a --url-file result (*endpoint_rows* given) it names the endpoints that
    breached a threshold.
    """
    if endpoint_rows is not None and comparison is None:
        if not endpoint_rows and outcomes:
            return "**Failed:** no endpoints were available to evaluate the thresholds."
        failed = [label for label, rows in endpoint_rows if any(not o.passed for o in rows)]
        if failed:
            return (
                f"**Failed:** {len(failed)} of {len(endpoint_rows)} endpoint(s) breached a "
                f"threshold — {', '.join(code_span(label) for label in failed)}."
            )
        if outcomes:
            return f"**Passed:** all checks green on {len(endpoint_rows)} endpoint(s)."
        return "_No thresholds or baseline configured — reporting only._"
    breached = [o for o in outcomes if not o.passed]
    unknown = comparison.unevaluated if comparison is not None else 0
    fired = (
        sum(1 for v in comparison.verdicts if v.regressed) - unknown
        if comparison is not None
        else 0
    )
    parts = []
    if breached:
        parts.append(f"{len(breached)} threshold(s) breached")
    if fired:
        parts.append(f"{fired} baseline rule(s) fired")
    if unknown:
        parts.append(
            f"{unknown} baseline rule(s) could not be evaluated (metric missing from a run)"
        )
    if fired and not breached and not unknown:
        return "**Failed:** performance regressed against the baseline."
    if breached and fired and not unknown:
        return f"**Failed:** {len(breached)} threshold(s) breached and a regression was detected."
    if parts:
        return "**Failed:** " + ", ".join(parts) + "."
    if outcomes or comparison is not None:
        return "**Passed:** all checks green."
    return "_No thresholds or baseline configured — reporting only._"


def _check_autofind(result: dict, label: str) -> None:
    """Refuse an ``--autofind`` document that would give a wrong verdict or a crash.

    Keys that older versions did not write may be missing: all but the step list,
    the result, and ``users``, ``total_requests`` and ``passed`` of each step.

    Raises:
        ValueError: The document is malformed. The message starts with *label*.
    """

    def need(ok: bool, where: str, what: str) -> None:
        if not ok:
            raise ValueError(f"{label}: {where} must be {what}")

    def is_count(value: Any, least: int = 0) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= least

    steps = result["steps"]
    need(isinstance(steps, list), "steps", "an array")
    need(isinstance(result.get("config") or {}, dict), "config", "an object")
    for key in ("interrupted", "limit_found"):
        need(isinstance(result.get(key, False), bool), key, "true or false")
    step_duration = result.get("step_duration")
    need(step_duration is None or is_measurement(step_duration), "step_duration", "a number >= 0")
    errors = result.get("export_errors") or []
    need(
        isinstance(errors, list) and all(isinstance(error, dict) for error in errors),
        "export_errors",
        "an array of objects",
    )

    passed = set()
    for i, step in enumerate(steps):
        at = f"steps[{i}]"
        need(isinstance(step, dict), at, "an object")
        need(is_count(step.get("users"), 1), f"{at}.users", "a whole number >= 1")
        need(is_count(step.get("total_requests")), f"{at}.total_requests", "a whole number >= 0")
        need(isinstance(step.get("passed"), bool), f"{at}.passed", "true or false")
        for key in ("interrupted", "measured"):
            need(isinstance(step.get(key, False), bool), f"{at}.{key}", "true or false")
        for key in ("rps", "p50", "p95", "p99", "error_rate"):
            value = step.get(key)
            need(value is None or is_measurement(value), f"{at}.{key}", "a number >= 0")
        if step["passed"] and not step.get("interrupted") and step.get("measured", True):
            passed.add(step["users"])

    found = result["max_sustainable_users"]
    if found is not None:
        need(is_count(found, 1), "max_sustainable_users", "a whole number >= 1 or null")
        need(
            not result.get("interrupted"), "max_sustainable_users", "null after an interrupted ramp"
        )
        need(found in passed, "max_sustainable_users", "the users of a step that passed")


def load_results(path: str) -> dict:
    """Read a results file written by ``--json``.

    Raises:
        OSError: The file cannot be read.
        ValueError: It is not JSON, has an unsupported ``schema_version`` or a
            malformed field. The endpoints of a ``--url-file`` file are checked
            by :func:`endpoint_outcomes`.
    """
    data: Any = json.loads(read_input_text(path, "Results file"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object, got {type(data).__name__}")
    unsupported = schema_version_error(data)
    if unsupported is not None:
        raise ValueError(f"{path}: {unsupported}")
    if data.get("mode") != "multi_url" and not is_autofind_result(data):
        _check_run(data, path)
        return data
    malformed = malformed_result_field(data)
    if malformed is not None:
        raise ValueError(f"{path}: has a malformed {malformed!r}")
    if is_autofind_result(data):
        _check_autofind(data, path)
    return data


# -- PR comments -----------------------------------------------------------
#
# Lives here rather than in the action's shell so the part that decides
# "edit or create" is unit-testable. The HTTP call is injected, so the
# decision can be tested without a network or a token.


def find_marker_comment(
    comments: "Iterable[dict]", marker: str = COMMENT_MARKER, *, author: str
) -> "int | None":
    """Return the id of the newest comment by *author* that starts with *marker*.

    The marker is a public string, so anyone who can comment can copy it. Only
    a comment written by *author* (compared case-insensitively) counts, and the
    marker must open the body, as it does in every body this action posts.

    Newest rather than first: if an earlier run's comment was manually
    deleted-and-reposted, or two comments somehow both carry the marker, the
    most recent one is the one a reader is looking at.
    """
    wanted = author.strip().casefold()
    found: "int | None" = None
    for comment in comments:
        user = comment.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str) or login.strip().casefold() != wanted:
            continue
        body = comment.get("body")
        if isinstance(body, str) and body.lstrip().startswith(marker):
            comment_id = comment.get("id")
            if isinstance(comment_id, int):
                found = comment_id
    return found


def _open_without_redirects(request: Any, timeout: float) -> Any:
    """Open *request* and refuse every redirect.

    urllib's redirect handler copies the request headers, the token included,
    to whatever host ``Location`` names.
    """
    import urllib.request
    from email.message import Message

    class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
        # Not redirect_request(): for a Location with another scheme urllib
        # raises before calling it, with the Location in the message.
        def http_error_302(self, req, fp, code, msg, headers):
            fp.close()
            # Neither the Location nor the server's reason phrase is kept.
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "redirect refused: GitHub API requests do not follow redirects "
                "(check GITHUB_API_URL and the repository name)",
                Message(),
                None,
            )

        http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    # The caller enforces https://, so the audit_url_open finding (an
    # attacker-supplied file:// or custom scheme) cannot apply here.
    opener = urllib.request.build_opener(_RefuseRedirects)
    return opener.open(request, timeout=timeout)  # nosec B310


def _github_request(
    method: str, url: str, token: str, payload: "dict | None" = None
) -> "list | dict":
    """Minimal GitHub REST call. No third-party dependency on purpose.

    Redirects are not followed: a 3xx raises :class:`urllib.error.HTTPError`.
    """
    import urllib.request

    if not url.startswith("https://"):
        raise ValueError(f"refusing a non-HTTPS GitHub API URL: {url}")
    # http.client repeats a header value it rejects, so check the token first.
    if not all(" " <= char <= "~" for char in token):
        raise ValueError("the GitHub token contains a control or non-ASCII character")
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with _open_without_redirects(request, timeout=30) as response:
        body = response.read().decode("utf-8")
    return json.loads(body) if body else {}


def resolve_comment_author(
    api_url: str, token: str, request: Callable[..., Any] = _github_request
) -> str:
    """Return the login whose comments this token writes.

    A personal access token can read ``GET /user``. The workflow's own
    ``GITHUB_TOKEN`` is an installation token and gets 403, so on any error or
    unexpected answer this returns ``github-actions[bot]``. A transient error
    with a personal access token therefore also falls back, which can leave a
    duplicate comment for that run.
    """
    try:
        answer = request("GET", f"{api_url.rstrip('/')}/user", token, None)
    except urllib.error.HTTPError as exc:
        with suppress(Exception):
            exc.close()
        return ACTIONS_BOT_LOGIN
    except Exception:  # noqa: BLE001 - any failure means "use the Actions bot"
        return ACTIONS_BOT_LOGIN
    if isinstance(answer, dict):
        login = answer.get("login")
        if isinstance(login, str) and login.strip():
            return login.strip()
    return ACTIONS_BOT_LOGIN


def upsert_pr_comment(
    repo: str,
    issue_number: int,
    body: str,
    *,
    token: str,
    api_url: str = "https://api.github.com",
    marker: str = COMMENT_MARKER,
    author: "str | None" = None,
    request: Callable[..., Any] = _github_request,
) -> str:
    """Edit this action's previous comment, or post the first one.

    Only a comment written by *author* is edited; when it is empty the login
    is looked up once with :func:`resolve_comment_author`. If GitHub refuses
    the edit, a new comment is posted instead.

    Returns ``"updated"`` or ``"created"``. Editing in place is not a nicety:
    a bot that appends a fresh comment on every push is the usual reason a
    performance action gets uninstalled.
    """
    # The injection point defaults to the real function rather than to None.
    #
    # It used to be `request: Any = None` with a `None`-check here, which meant
    # a None was genuinely reachable at every call site as far as any analysis
    # could tell -- CodeQL reported py/call-to-non-callable on all three once
    # the GET moved into a loop. Defaulting to the function removes the None
    # instead of explaining it away, and no caller ever passed one.
    call = request
    base = f"{api_url.rstrip('/')}/repos/{repo}/issues/{issue_number}/comments"
    if not body.lstrip().startswith(marker):
        body = f"{marker}\n{body}"
    if author is None or not author.strip():
        author = resolve_comment_author(api_url, token, call)

    # Every page, not just the first.
    #
    # GitHub caps per_page at 100 and returns comments oldest-first, so on a PR
    # with more than 100 comments the action's own comment -- posted early and
    # edited since -- sits on a later page and was never found. Every push then
    # posted a fresh one, which is precisely the comment spam this function
    # exists to avoid, and it only started once a PR got busy enough for anyone
    # to mind.
    existing: list = []
    # Bounded: an API that keeps returning a full page would otherwise spin
    # here forever, and this runs inside CI where that is a hung job rather
    # than a visible error. 100 pages is 10,000 comments.
    for page in range(1, 101):
        batch = call("GET", f"{base}?per_page=100&page={page}", token, None)
        if not isinstance(batch, list) or not batch:
            break
        existing.extend(batch)
        if len(batch) < 100:
            break

    comment_id = find_marker_comment(existing, marker, author=author)
    if comment_id is not None:
        try:
            call(
                "PATCH",
                f"{api_url.rstrip('/')}/repos/{repo}/issues/comments/{comment_id}",
                token,
                {"body": body},
            )
            return "updated"
        except urllib.error.HTTPError as exc:
            # A refused edit must not drop the report: post a new comment.
            if exc.code not in _EDIT_REFUSED:
                raise
            with suppress(Exception):
                exc.close()
            print(
                f"pr_comment: edit refused ({exc.code}), posting a new comment",
                file=sys.stderr,
            )
    call("POST", base, token, {"body": body})
    return "created"
