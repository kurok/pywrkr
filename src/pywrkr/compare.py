"""Baseline comparison and regression detection.

Absolute SLO gates (``--threshold p95 < 300ms``) rot: loose enough never to
fire, or tight enough to flake on infrastructure noise. What a CI gate usually
wants is relative — "fail if p95 got more than 10% worse than the last known-good
run" — which needs two result files and a delta, not a fixed number.

This module reads pywrkr's own ``--json`` output, computes per-metric deltas, and
evaluates ``--fail-on`` rules against them. It is deliberately arithmetic only:
no statistical significance testing, no trend storage. Averaging several baseline
runs is the one concession to noise.
"""

from __future__ import annotations

import glob
import json
import logging
import math
import os
import re
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any, Callable, Sequence, TextIO

from pywrkr.exit_codes import EXIT_FAILED, EXIT_USAGE
from pywrkr.exit_codes import EXIT_REGRESSION as _EXIT_REGRESSION
from pywrkr.formatting import format_bytes, format_duration
from pywrkr.input_files import read_input_text
from pywrkr.markdown import code_span, inline_text
from pywrkr.terminal import safe_text

logger = logging.getLogger(__name__)

__all__ = [
    "COMPARE_FORMATS",
    "EXIT_REGRESSION",
    "EXIT_USAGE",
    "SCHEMA_VERSION",
    "ComparisonReport",
    "FailOn",
    "MetricDelta",
    "Verdict",
    "average_results",
    "compare_results",
    "config_differences",
    "load_baseline",
    "load_results",
    "metric_value",
    "parse_fail_on",
    "render_report",
]

#: Bumped when the ``--json`` result shape changes incompatibly. Files without
#: the key predate it and are read as version 1.
SCHEMA_VERSION = 1

#: Exit code for "a --fail-on rule fired", distinct from 2 (absolute threshold).
#: Alias of :data:`pywrkr.exit_codes.EXIT_REGRESSION`.
EXIT_REGRESSION = _EXIT_REGRESSION


COMPARE_FORMATS = ("table", "markdown", "json")

# ---------------------------------------------------------------------------
# Metric registry
# ---------------------------------------------------------------------------

# Unit tags drive both display and how a bare --fail-on delta is read.
_SECONDS = "seconds"
_PERCENT = "percent"
_RATE = "rate"
_COUNT = "count"
_BYTES = "bytes"

#: Durations are shown so that values 10 ms apart differ: 1.234s, not 1.23s.
_SECONDS_STEP = 0.01


class _ExactFloat(float):
    """A computed number, such as a mean or a rate, with its exact value.

    Many of them have no float: 2 errors in 300 requests, or the mean of three
    runs. Rounding moves the exact limit of a rule (#671). It is an ordinary
    float everywhere else, JSON output included.
    """

    exact: Fraction

    @classmethod
    def of(cls, exact: Fraction) -> "_ExactFloat":
        number = cls(exact)
        number.exact = exact
        return number


def _exact(number: float) -> Fraction:
    """*number* as a results file spells it: 0.1 is one tenth, not the nearest binary value."""
    return number.exact if isinstance(number, _ExactFloat) else Fraction(Decimal(str(number)))


def _mean(numbers: Sequence[float]) -> float:
    return _ExactFloat.of(sum(map(_exact, numbers), Fraction(0)) / len(numbers))


def _percentage(part: float, whole: float) -> "float | None":
    """*part* of *whole* in percent; None when it is too large for a float."""
    try:
        return _ExactFloat.of(_exact(part) * 100 / _exact(whole))
    except OverflowError:
        return None


def _num(value: Any) -> "float | None":
    """*value* as a float when it is a finite number, else None.

    Python's ``json`` reads ``NaN``, ``Infinity`` and ``1e999``. Every comparison
    with NaN is false, so a rule on one would pass without comparing anything:
    such a value counts as not measured, like a missing one.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, _ExactFloat):
        return value
    try:
        number = float(value)
    except OverflowError:  # an integer too large for a float
        return None
    return number if math.isfinite(number) else None


def is_measurement(value: Any) -> bool:
    """Whether *value* is a finite number of at least 0."""
    number = _num(value)
    return number is not None and number >= 0


def _non_finite(value: Any) -> bool:
    """Whether *value* is a number that :func:`_num` refuses."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and _num(value) is None


def _dig(results: dict, *path: str) -> "float | None":
    """Follow a key path through the results dict, returning None if absent."""
    node: Any = results
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return _num(node)


def _error_rate(results: dict) -> "float | None":
    """Errors as a percentage of requests — derived, not stored in the JSON.

    None when no requests were made: a rate over nothing is undefined, not
    zero. Returning 0.0 there let ``error_rate < 1%`` pass on a run that never
    completed a request. See #213.

    For an averaged baseline both counts are means over the same runs, so this is
    the pooled rate: total errors over total requests, as for a step.
    """
    total = _dig(results, "total_requests")
    errors = _dig(results, "total_errors")
    if total is None or errors is None or not total:
        return None
    return _percentage(errors, total)


def _per_second(results: dict, key: str) -> "float | None":
    """A rate, or None for a run of no duration, whose file has 0 there."""
    rate = _dig(results, key)
    return None if rate == 0 and _dig(results, "duration_sec") == 0 else rate


#: metric name -> (accessor, unit, higher_is_better)
_METRICS: dict[str, tuple[Callable[[dict], "float | None"], str, bool]] = {
    "rps": (lambda r: _per_second(r, "requests_per_sec"), _RATE, True),
    "error_rate": (_error_rate, _PERCENT, False),
    "total_requests": (lambda r: _dig(r, "total_requests"), _COUNT, True),
    "total_errors": (lambda r: _dig(r, "total_errors"), _COUNT, False),
    "total_bytes": (lambda r: _dig(r, "total_bytes"), _BYTES, True),
    "transfer_rate": (lambda r: _per_second(r, "transfer_per_sec_bytes"), _BYTES, True),
    "duration": (lambda r: _dig(r, "duration_sec"), _SECONDS, False),
    "min_latency": (lambda r: _dig(r, "latency", "min"), _SECONDS, False),
    "max_latency": (lambda r: _dig(r, "latency", "max"), _SECONDS, False),
    "avg_latency": (lambda r: _dig(r, "latency", "mean"), _SECONDS, False),
    "median_latency": (lambda r: _dig(r, "latency", "median"), _SECONDS, False),
    "stdev_latency": (lambda r: _dig(r, "latency", "stdev"), _SECONDS, False),
}


def _percentile_getter(key: str) -> Callable[[dict], "float | None"]:
    """Build an accessor for one percentile, closing over its JSON key."""

    def get(results: dict) -> "float | None":
        return _dig(results, "percentiles", key)

    return get


# Percentiles are addressed by their JSON names (p50, p95, p99.9, ...).
_PERCENTILE_KEYS = ("p50", "p75", "p90", "p95", "p99", "p99.9", "p99.99")
for _name in _PERCENTILE_KEYS:
    _METRICS[_name] = (_percentile_getter(_name), _SECONDS, False)

#: Tail percentiles are recorded only when the run had enough latency samples
#: to resolve them; below the minimum they would collapse onto the maximum.
TAIL_PERCENTILE_MIN_SAMPLES = {"p99.9": 1000, "p99.99": 10000}


def percentile_sample_note(metric: str) -> "str | None":
    """Explain why a tail percentile can be absent from a run.

    Args:
        metric: A metric name such as ``p99.99``.

    Returns:
        A sentence fragment naming the sample-size requirement, or None when
        *metric* is not a sample-gated tail percentile.
    """
    name = _ALIASES.get(metric, metric)
    minimum = TAIL_PERCENTILE_MIN_SAMPLES.get(name)
    if minimum is None:
        return None
    return f"{name} is recorded only for runs with at least {minimum:,} latency samples"


# Aliases for the vocabulary --threshold already uses.
_ALIASES = {
    "mean_latency": "avg_latency",
    "p50_latency": "p50",
    "requests_per_sec": "rps",
}

_STEP_PREFIX = "step:"
_STEP_FIELDS = {
    "count": _COUNT,
    "errors": _COUNT,
    "requests_per_sec": _RATE,
    "min": _SECONDS,
    "max": _SECONDS,
    "mean": _SECONDS,
    "median": _SECONDS,
    "stdev": _SECONDS,
    "error_rate": _PERCENT,
    "p50": _SECONDS,
    "p75": _SECONDS,
    "p90": _SECONDS,
    "p95": _SECONDS,
    "p99": _SECONDS,
    "p99.9": _SECONDS,
    "p99.99": _SECONDS,
}

#: The step fields that match ``rps`` and ``total_requests``.
_HIGHER_IS_BETTER_STEP_FIELDS = frozenset({"requests_per_sec", "count"})

# Threshold metric name -> the field a step_stats block stores it under.
#
# Defined once so the two gates cannot drift: reporting evaluates thresholds
# against live WorkerStats during a run, ci.evaluate_from_results evaluates the
# same expressions against a written results file afterwards, and they are
# required to agree (TestBothPathsAgree).
_STEP_METRIC_FIELDS = {
    "p50": "p50",
    "p75": "p75",
    "p90": "p90",
    "p95": "p95",
    "p99": "p99",
    "p99.9": "p99.9",
    "p99.99": "p99.99",
    "avg_latency": "mean",
    "max_latency": "max",
    "min_latency": "min",
    "rps": "requests_per_sec",
    "error_rate": "error_rate",
}


def step_metric_value(results: dict, step: str, metric: str) -> "float | None":
    """One step's metric from a written results file, or None.

    None rather than 0.0 throughout, for the reason the aggregate path gives:
    a threshold on a step that never ran, or whose name is a typo, must not
    read as satisfied.
    """
    block = (results.get("step_stats") or {}).get(step)
    if not isinstance(block, dict):
        return None

    if metric == "error_rate":
        if "error_rate" in block:
            rate = _num(block["error_rate"])
            errors, count = _num(block.get("errors")), _num(block.get("count"))
            if rate is None or errors is None or not count:
                return rate
            # 6.0.0 and earlier rounded the rate to 8 places. Against a full one,
            # an equal run would look like a change.
            full = _percentage(errors, count)
            return full if full is not None and round(full, 8) == round(rate, 8) else rate
        # A file written before error_rate was recorded. Its count is the number
        # of samples, and a failed HTTP request has one, so errors / count.
        # Without errors either, nobody counted them. That is not 0%, unless the
        # whole run had none.
        block = _with_known_errors(block, results)
        errors, count = _num(block.get("errors")), _num(block.get("count", 0))
        if errors is None or count is None:
            return None
        attempts = max(count, errors)
        return _percentage(errors, attempts) if attempts else None

    field = _STEP_METRIC_FIELDS.get(metric)
    if field is None:
        return None
    return _num(block.get(field))


def _with_known_errors(block: dict, results: dict) -> dict:
    """*block* with ``errors: 0`` if it has no errors, and the whole run had none."""
    if "errors" in block or "error_rate" in block or _num(results.get("total_errors")) != 0:
        return block
    return {**block, "errors": 0}


def _split_step_metric(metric: str) -> "tuple[str, str] | None":
    """Split ``step:checkout.p95``-style names into (step name, field)."""
    if not metric.startswith(_STEP_PREFIX):
        return None
    rest = metric[len(_STEP_PREFIX) :]
    if "." not in rest:
        return None
    # Field names can contain a dot (p99.9), so prefer the longest known field
    # that ends the name; step names may contain dots too (GET /a.json).
    for known in sorted(_STEP_FIELDS, key=len, reverse=True):
        if rest.endswith("." + known) and len(rest) > len(known) + 1:
            return rest[: -len(known) - 1], known
    name, _, field_name = rest.rpartition(".")
    return (name, field_name) if name else None


def metric_unit(metric: str) -> str:
    """Return the unit tag for *metric*, defaulting to a plain count."""
    metric = _ALIASES.get(metric, metric)
    step = _split_step_metric(metric)
    if step is not None:
        return _STEP_FIELDS.get(step[1], _COUNT)
    entry = _METRICS.get(metric)
    return entry[1] if entry else _COUNT


def metric_value(results: dict, metric: str) -> "float | None":
    """Read one metric out of a results dict, or None when it is absent.

    Absent is not zero: a run without latency samples has no p95, and treating
    that as 0 would report a spectacular improvement.
    """
    metric = _ALIASES.get(metric, metric)
    step = _split_step_metric(metric)
    if step is not None:
        if step[1] == "error_rate":
            # Same fallback for old files as a --threshold on the results file.
            return step_metric_value(results, step[0], "error_rate")
        return _dig(results, "step_stats", step[0], step[1])
    entry = _METRICS.get(metric)
    return entry[0](results) if entry else None


def known_metrics(results: dict) -> list[str]:
    """List the metrics present in *results*, top-level ones first."""
    names = [name for name in _METRICS if metric_value(results, name) is not None]
    for step_name, fields in (results.get("step_stats") or {}).items():
        names.extend(f"{_STEP_PREFIX}{step_name}.{f}" for f in fields if f in _STEP_FIELDS)
    return names


def is_known_metric(metric: str) -> bool:
    """True if *metric* is addressable, regardless of any particular run."""
    metric = _ALIASES.get(metric, metric)
    step = _split_step_metric(metric)
    if step is not None:
        return step[1] in _STEP_FIELDS
    return metric in _METRICS


# ---------------------------------------------------------------------------
# --fail-on expressions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FailOn:
    """One regression rule: the condition under which the gate fails.

    ``p95 > +10%`` means "fail when p95's delta versus the baseline exceeds
    +10%". The comparison is always against the *delta*, never the raw value —
    that is what ``--threshold`` is for.
    """

    metric: str
    operator: str  # "<" or ">"
    amount: float
    relative: bool
    raw: str

    def describe(self) -> str:
        suffix = "%" if self.relative else ""
        return f"{self.metric} {self.operator} {self.amount:+g}{suffix}"


_FAIL_ON_TAIL = (
    r"\s*(?P<op>[<>])\s*"
    r"(?P<sign>[+-])?(?P<value>[0-9]*\.?[0-9]+)\s*"
    r"(?P<unit>%|ms|us|s)?\s*$"
)
_FAIL_ON_PATTERN = re.compile(r"^\s*(?P<metric>[A-Za-z_][A-Za-z0-9_.:]*)" + _FAIL_ON_TAIL)

# ``step:<name>.<field>`` or ``step:<name> <field>``. As in --threshold, the step
# name is non-greedy and the field list anchors where it ends, so a default
# name such as ``Step 1: GET /a`` parses.
_FAIL_ON_STEP_FIELDS = "|".join(
    re.escape(f) for f in sorted({*_STEP_FIELDS, *_STEP_METRIC_FIELDS}, key=len, reverse=True)
)
_FAIL_ON_STEP_PATTERN = re.compile(
    rf"^\s*step:\s*(?P<step>.+?)(?:\.|\s+)(?P<field>{_FAIL_ON_STEP_FIELDS})" + _FAIL_ON_TAIL
)


def _parse_metric_amount(raw: str, unit: str | None) -> float:
    """Scale the decimal literal before rounding once to a float.

    Both gate grammars accept plain decimals. Adding the exponent here avoids
    the double rounding of e.g. float("4.1") / 1000 for a 4.1ms limit.
    """
    if unit == "ms":
        return float(raw + "e-3")
    if unit == "us":
        return float(raw + "e-6")
    return float(raw)


def parse_fail_on(expr: str) -> FailOn:
    """Parse a ``--fail-on`` expression such as ``"p95 > +10%"``.

    A ``%`` suffix makes the rule relative to the baseline value; anything else
    is an absolute delta in the metric's own unit (seconds for latency, with
    ``ms``/``us`` accepted and converted).

    Raises:
        ValueError: The expression is malformed, names an unknown metric, or
            has a non-finite amount.
    """
    match = _FAIL_ON_STEP_PATTERN.match(expr) or _FAIL_ON_PATTERN.match(expr)
    if not match:
        raise ValueError(
            f"Invalid --fail-on expression: {expr!r}. "
            f"Expected something like 'p95 > +10%' or 'rps < -5%' or 'p99 > +50ms' "
            "or 'step:<name> p95 > +10%'"
        )
    if "step" in match.re.groupindex:
        field = match.group("field")
        name = f"{_STEP_PREFIX}{match.group('step')}.{_STEP_METRIC_FIELDS.get(field, field)}"
    else:
        name = match.group("metric")
    metric = _ALIASES.get(name, name)
    if not is_known_metric(metric):
        raise ValueError(
            f"Unknown metric {name!r} in --fail-on {expr!r}. "
            f"Known metrics: {', '.join(sorted(_METRICS))}; aliases: {', '.join(_ALIASES)}, "
            "or step:<name>.<field>"
        )

    unit = match.group("unit")
    amount = _parse_metric_amount(match.group("value"), unit)
    if match.group("sign") == "-":
        amount = -amount
    if not math.isfinite(amount):
        raise ValueError(f"Expected a finite amount in --fail-on {expr!r}")
    relative = unit == "%"

    if not relative:
        unit_kind = metric_unit(metric)
        if unit in ("ms", "us", "s") and unit_kind != _SECONDS:
            raise ValueError(f"Invalid unit {unit!r} for {metric!r} in --fail-on {expr!r}")
        if unit is None and unit_kind == _SECONDS:
            logger.warning(
                "--fail-on %r has no unit; reading %s as seconds. "
                "Add 'ms' if that is what you meant.",
                expr.strip(),
                match.group("value"),
            )

    return FailOn(
        metric=metric,
        operator=match.group("op"),
        amount=amount,
        relative=relative,
        raw=expr.strip(),
    )


# ---------------------------------------------------------------------------
# Loading result files
# ---------------------------------------------------------------------------


class ResultsError(Exception):
    """Raised when a results file cannot be read or is the wrong shape."""


def malformed_result_field(result: dict) -> "str | None":
    """The name of a field whose type would crash a comparison, or ``None``.

    ``step_stats`` must be an object of objects, ``baseline_runs`` an integer of at
    least 1. Absent and ``null`` are fine.
    """
    steps = result.get("step_stats")
    if steps is not None and not (
        isinstance(steps, dict) and all(isinstance(block, dict) for block in steps.values())
    ):
        return "step_stats"
    runs = result.get("baseline_runs")
    if runs is not None and (isinstance(runs, bool) or not isinstance(runs, int) or runs < 1):
        return "baseline_runs"
    return None


#: Counters that every single-run result holds at the top level.
RESULT_COUNTERS = ("total_requests", "total_errors", "total_bytes")


def malformed_counter(result: dict, *, comparison: bool = False) -> "str | None":
    """The name of a counter that is not a whole number of at least 0, or ``None``.

    A negative count passes every ``error_rate < X`` gate, so such a file must not
    reach one. ``total_requests`` is required. Older files can lack the others and
    the ``count`` and ``errors`` of a step, which may also be ``null``.

    Args:
        result: A single-run result, or one endpoint of a ``--url-file`` result.
        comparison: Check for ``compare`` and ``--baseline``, which already report
            a number such as NaN as unknown and fail its rules. Only a negative or
            fractional counter of the run is malformed there, not one of a step.
    """

    def bad(value: Any) -> bool:
        number = _num(value)
        if number is None:
            is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
            return not (comparison and is_number)
        return number < 0 or not number.is_integer()

    for name in RESULT_COUNTERS:
        if (name in result or name == "total_requests") and bad(result.get(name)):
            return name
    steps = None if comparison else result.get("step_stats")
    for block in steps.values() if isinstance(steps, dict) else ():
        for name in ("count", "errors") if isinstance(block, dict) else ():
            if block.get(name) is not None and bad(block[name]):
                # Without the step's name: a hand-edited file must not print any text.
                return f"step_stats {name}"
    return None


def schema_version_error(data: dict) -> "str | None":
    """Why this pywrkr cannot read *data*'s ``schema_version``, or ``None`` when it can.

    Files written before ``schema_version`` existed have today's shape.
    """
    version = data.get("schema_version", SCHEMA_VERSION)
    if type(version) is int and 1 <= version <= SCHEMA_VERSION:
        return None
    if type(version) is int and version > SCHEMA_VERSION:
        return (
            f"schema_version {version} is newer than this pywrkr understands "
            f"(supported: {SCHEMA_VERSION}). Upgrade pywrkr or regenerate the file."
        )
    return (
        f"schema_version {version!r} is not a version of the results format "
        f"(supported: {SCHEMA_VERSION}). Regenerate the file."
    )


def _read_document(path: str) -> dict:
    """Read one results file: it exists, is a JSON object, and has a known schema."""
    try:
        data = json.loads(read_input_text(path, "Results file"))
    except json.JSONDecodeError as exc:
        raise ResultsError(f"{path}: not valid JSON: {exc}") from None
    except (OSError, ValueError) as exc:
        raise ResultsError(str(exc)) from None
    if not isinstance(data, dict):
        raise ResultsError(f"{path}: expected a JSON object, got {type(data).__name__}")

    unsupported = schema_version_error(data)
    if unsupported is not None:
        raise ResultsError(f"{path}: {unsupported}")
    return data


def is_autofind_result(data: dict) -> bool:
    """Whether *data* is an ``--autofind`` result file, of any pywrkr version."""
    return "max_sustainable_users" in data and "steps" in data


def _read_one(path: str, glob_spec: "str | None" = None) -> dict:
    data = _read_document(path)
    if data.get("mode") == "multi_url" and glob_spec is not None:
        raise ResultsError(
            f"baseline glob {glob_spec!r} matched a --url-file result {path}; "
            "narrow the glob or move it out"
        )
    if data.get("mode") == "multi_url":
        endpoints = data.get("endpoints")
        count = len(endpoints) if isinstance(endpoints, list) else data.get("endpoint_count", "?")
        noun = "endpoint" if count == 1 else "endpoints"
        raise ResultsError(
            f"{path}: is a --url-file result ({count} {noun}); compare and --baseline "
            f"take a single-run file. Extract one endpoint, e.g. jq '.endpoints[0]' {path}, "
            "or use it as --baseline of a --url-file run"
        )
    if is_autofind_result(data):
        raise ResultsError(
            f"{path}: is an --autofind result; compare and --baseline take a single-run file. "
            "Save a normal run at the user count you chose (-u N, without --autofind) instead."
        )
    if "total_requests" not in data:
        raise ResultsError(
            f"{path}: does not look like pywrkr --json output (no 'total_requests' key)"
        )
    malformed = malformed_result_field(data) or malformed_counter(data, comparison=True)
    if malformed is not None:
        raise ResultsError(f"{path}: has a malformed {malformed!r}")
    return data


def load_results(spec: str) -> dict:
    """Load a single results file."""
    return _read_one(spec)


def load_baseline(spec: str) -> tuple[dict, list[str]]:
    """Load a baseline, averaging when *spec* is a glob matching several files.

    Averaging several runs is the cheap defence against single-run noise: one
    unlucky baseline otherwise makes every later run look like a regression.

    Returns:
        ``(results, source_paths)`` — the averaged results and the files used.

    Raises:
        ResultsError: The glob matches nothing, or a file is unreadable.
    """
    glob_spec: "str | None" = None
    if any(ch in spec for ch in "*?[") and not os.path.isfile(spec):
        paths = sorted(glob.glob(spec))
        if not paths:
            raise ResultsError(f"Baseline pattern matched no files: {spec}")
        glob_spec = spec
    else:
        paths = [spec]

    runs = [_read_one(path, glob_spec) for path in paths]
    if len(runs) == 1:
        return runs[0], paths
    merged = average_results(runs)
    # Averaging runs that were not the same test produces a number that describes
    # neither, so the files' configs are checked against each other.
    differing = _baseline_config_differences(runs, paths)
    if differing:
        merged["baseline_config_warnings"] = differing
    return merged, paths


def _recorded(cfg: Any, name: str) -> bool:
    """Whether *cfg* holds a comparable value for the config field *name*."""
    if not isinstance(cfg, dict) or name not in cfg:
        return False
    return not (name in _MODE_FIELDS and cfg[name] is None)


def config_value(cfg: dict, name: str) -> Any:
    """The config field *name*, fit to compare and to print.

    pywrkr 1.6.0 recorded ``url_host`` with the target's ``user:password@``, so
    everything before the last ``@`` is dropped, as later versions do on writing.
    The value is cut to ``host[:port]`` here rather than with ``loggable_url``,
    which would make this module and ``pywrkr.config`` import each other.
    """
    value = cfg.get(name)
    if name != "url_host" or value is None:
        return value
    if not isinstance(value, str):
        return "<redacted>"
    host = value.rpartition("@")[2]
    scheme, sep, rest = host.partition("://")
    if sep and scheme.isalpha():
        host = rest
    # url_host is host[:port]: whatever follows is a path, query or parameter.
    return re.split(r"[/?#;]", host, maxsplit=1)[0]


def _differ_prefix(name: str) -> str:
    """Start of the line saying the baseline files disagree on *name*."""
    return f"baseline files differ in {name}:"


def _merge_config(runs: Sequence[dict]) -> "dict | None":
    """The first run's config, with fields it did not record taken from later runs."""
    first = runs[0].get("config")
    merged = dict(first) if isinstance(first, dict) else {}  # copy: never mutate the input
    for name in _CONFIG_FIELDS:
        if _recorded(merged, name):
            continue
        for run in runs[1:]:
            cfg = run.get("config")
            if isinstance(cfg, dict) and _recorded(cfg, name):
                merged[name] = cfg[name]
                break
    return merged or None


def _baseline_config_differences(runs: Sequence[dict], paths: Sequence[str]) -> list[str]:
    """One line per config field on which the baseline files disagree.

    Each line lists every distinct value with the files that have it, so the
    odd file out is named whichever position it has in the glob.
    """
    lines = []
    for name in _CONFIG_FIELDS:
        groups: list[tuple[Any, list[str]]] = []
        for path, run in zip(paths, runs):
            cfg = run.get("config")
            if not isinstance(cfg, dict) or not _recorded(cfg, name):
                continue  # unrecorded cannot differ
            value = config_value(cfg, name)
            for seen, files in groups:
                if seen == value:
                    files.append(path)
                    break
            else:
                groups.append((value, [path]))
        if len(groups) > 1:
            parts = ", ".join(f"{value!r} ({', '.join(files)})" for value, files in groups)
            lines.append(f"{_differ_prefix(name)} {parts}")
    return lines


#: Top-level keys whose numeric leaves are averaged across baseline runs.
_AVERAGED_KEYS = (
    "duration_sec",
    "requests_per_sec",
    "total_requests",
    "total_errors",
    "total_bytes",
    "transfer_per_sec_bytes",
    "latency",
    "percentiles",
    "step_stats",
)


def _average_node(nodes: Sequence[Any]) -> Any:
    """Average matching numeric leaves, walking nested dicts in step.

    The keys of a dict are the union over every node, in order of first
    appearance, and each leaf is averaged over the nodes that have it. Taking
    them from the first node alone made the file order decide which steps and
    percentiles a baseline had (#414). A null is missing data, so it cannot
    determine how the other values are combined.
    """
    first = next((node for node in nodes if node is not None), None)
    if isinstance(first, bool):
        return first
    if isinstance(first, (int, float)):
        if any(_non_finite(n) for n in nodes):
            return None  # the mean of a run that was not measured is not measured
        numbers = [n for n in map(_num, nodes) if n is not None]
        return _mean(numbers)
    if isinstance(first, dict):
        dicts = [n for n in nodes if isinstance(n, dict)]
        keys = list(dict.fromkeys(key for node in dicts for key in node))
        return {key: _average_node([node[key] for node in dicts if key in node]) for key in keys}
    return first


def _step_attempts(block: dict) -> float:
    """Attempts behind one step block: ``count``, which older files hold as samples.

    A failed HTTP request has a latency sample, so for those files the larger of
    count and errors is the attempts, as in :func:`step_metric_value`.
    """
    count = _num(block.get("count")) or 0.0
    errors = _num(block.get("errors")) or 0.0
    return max(count, errors)


def _step_errors(block: dict) -> "float | None":
    """Errors behind one step block.

    Taken from ``errors``; when that is missing or not a number, the stored
    ``error_rate`` weighted by ``count``; otherwise None if they were not
    recorded, and 0 for a value that is not a number.
    """
    errors = _num(block.get("errors"))
    if errors is not None:
        return errors
    rate, count = _num(block.get("error_rate")), _num(block.get("count"))
    if rate is not None and count is not None:
        return rate / 100 * count
    return None if block.get("errors") is None else 0.0


def _average_step_stats(runs: Sequence[dict]) -> dict:
    """Average ``step_stats`` over the union of steps, noting who contributed.

    ``count``, ``errors`` and ``requests_per_sec`` are means per contributing
    run. ``error_rate`` is pooled (total errors over total attempts) rather than
    a mean of per-run rates, which would let a run with 10 attempts weigh as
    much as one with 10,000. Each step records ``baseline_runs``, the number of
    runs it was averaged over.
    """
    per_run = [
        {k: _with_known_errors(v, run) for k, v in blocks.items() if isinstance(v, dict)}
        for run in runs
        if isinstance(blocks := run.get("step_stats"), dict)
    ]
    if not per_run:
        return {}
    averaged = _average_node(per_run)
    for name, block in averaged.items():
        blocks = [b[name] for b in per_run if name in b]
        attempts = sum(_step_attempts(b) for b in blocks)
        if any(_non_finite(b.get(k)) for b in blocks for k in ("count", "errors", "error_rate")):
            block["error_rate"] = None  # not measured: the pool would be wrong
        elif attempts > 0:
            errors = [_step_errors(b) for b in blocks if _step_attempts(b)]
            # One run that did not record them makes the pooled rate unknown.
            known = [e for e in errors if e is not None]
            block["error_rate"] = (
                _percentage(sum(known), attempts) if len(known) == len(errors) else None
            )
        else:
            block.pop("error_rate", None)
        block["baseline_runs"] = len(blocks)
    return averaged


def _average_total_errors(runs: Sequence[dict]) -> "float | None":
    """Average errors over the same runs as requests for the pooled rate."""
    counts = []
    for run in runs:
        count = _dig(run, "total_errors")
        if count is None:
            if "total_errors" in run or _dig(run, "total_requests") != 0:
                return None
            count = 0.0  # An idle legacy run can omit the counter.
        counts.append(count)
    return _mean(counts)


def average_results(runs: Sequence[dict]) -> dict:
    """Average several result docs into one synthetic baseline.

    Only the numeric metrics comparison can address are averaged, over the union
    of the keys the runs recorded: a step or percentile that only some runs have
    is averaged over those runs. Total errors are averaged over all runs when
    known, so the error rate can be pooled. Everything else (timeline, status
    codes) is taken from the first run, which is enough to describe the baseline. The
    config snapshot is the first run's, with fields it did not record filled in
    from later runs. Fields on which the runs disagree are listed in
    ``baseline_config_warnings``.
    """
    if not runs:
        raise ResultsError("Cannot average an empty set of baseline runs")
    merged = dict(runs[0])
    # Left over from a saved averaged file; this average has its own.
    merged.pop("baseline_config_warnings", None)
    merged.pop("baseline_notes", None)
    for key in _AVERAGED_KEYS:
        present = [run[key] for run in runs if key in run]
        if not present:
            continue
        if key == "total_errors":
            merged[key] = _average_total_errors(runs)
            continue
        if key == "step_stats":
            step_stats = _average_step_stats(runs)
            if step_stats:
                merged[key] = step_stats
            continue
        merged[key] = _average_node(present)
    config = _merge_config(runs)
    if config is not None:
        merged["config"] = config
    differing = _baseline_config_differences(runs, [f"run {i}" for i in range(1, len(runs) + 1)])
    if differing:
        merged["baseline_config_warnings"] = differing
    merged["baseline_runs"] = len(runs)
    return merged


# ---------------------------------------------------------------------------
# Config comparability
# ---------------------------------------------------------------------------

#: Config-snapshot fields that must match for a comparison to mean anything.
#: ``threads`` is recorded but not listed: it does not change the load.
_CONFIG_FIELDS = (
    "mode",
    "connections",
    "users",
    "pool_size",
    "duration",
    "num_requests",
    "rate",
    "url_host",
    # A run that read bodies and one that did not are not measuring the same
    # thing: total_bytes counts only what was read, and a released response's
    # latency excludes receiving it.
    "read_body",
    "max_response_bytes",
    # Load shape recorded since #359. Older files lack these and are skipped
    # (see config_differences), so existing baselines still compare cleanly.
    "keep_alive",
    "timeout_sec",
    # Recorded since #722; older files lack these too.
    "rate_ramp",
    "traffic_profile",
    "ramp_up",
    "think_time",
    "think_time_jitter",
    "message_interval",
    "http2",
)

#: Fields whose null means "does not apply to this mode", not a value to compare.
_MODE_FIELDS = frozenset(
    {"ramp_up", "think_time", "think_time_jitter", "message_interval", "max_response_bytes"}
)


def _config_field_differences(baseline: dict, current: dict) -> "list[tuple[str, Any, Any]]":
    """The comparable config fields whose values differ, as (name, before, after)."""
    base_cfg = baseline.get("config")
    cur_cfg = current.get("config")
    if not isinstance(base_cfg, dict) or not isinstance(cur_cfg, dict):
        return []  # a pre-snapshot file; nothing to compare

    differences = []
    for name in _CONFIG_FIELDS:
        # A field absent from either side was not recorded, and an unrecorded
        # value cannot differ from anything. Without this, every field added to
        # the snapshot would make older baselines warn about themselves.
        if not _recorded(base_cfg, name) or not _recorded(cur_cfg, name):
            continue
        before, after = config_value(base_cfg, name), config_value(cur_cfg, name)
        if before != after:
            differences.append((name, before, after))
    return differences


def config_differences(baseline: dict, current: dict) -> list[str]:
    """Describe how the two runs' configurations differ.

    Comparing a 10-user run against a 1000-user baseline produces arithmetic
    that is perfectly correct and completely meaningless, so the difference is
    surfaced rather than left for the reader to notice.
    """
    saved = baseline.get("baseline_config_warnings")
    notes = [w for w in saved if isinstance(w, str)] if isinstance(saved, list) else []
    # A field the baseline files disagree on is described by their own line, so the
    # comparison with whichever value the merged config happens to hold is dropped.
    disputed = [n for n in _CONFIG_FIELDS if any(w.startswith(_differ_prefix(n)) for w in notes)]
    lines = [
        f"{name}: baseline {before!r} vs current {after!r}"
        for name, before, after in _config_field_differences(baseline, current)
        if name not in disputed
    ]
    cur_cfg = current.get("config")
    for note in notes:
        name = next((n for n in disputed if note.startswith(_differ_prefix(n))), None)
        if name is not None and isinstance(cur_cfg, dict) and _recorded(cur_cfg, name):
            note += f"; current run has {config_value(cur_cfg, name)!r}"
        lines.append(note)
    return lines


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


@dataclass
class MetricDelta:
    """One metric's before/after and the change between them."""

    metric: str
    unit: str
    baseline: "float | None"
    current: "float | None"
    #: Which direction is an improvement, for callers. No rule uses it: a
    #: ``--fail-on`` rule names its own direction.
    higher_is_better: bool

    @property
    def delta(self) -> "float | None":
        if self.baseline is None or self.current is None:
            return None
        return self.current - self.baseline

    @property
    def delta_pct(self) -> "float | None":
        """Percentage change, or None when the baseline is zero."""
        delta = self.delta
        if delta is None or self.baseline is None or self.baseline == 0:
            return None
        return delta / abs(self.baseline) * 100


@dataclass
class Verdict:
    """The outcome of one --fail-on rule."""

    rule: FailOn
    delta: MetricDelta
    regressed: bool
    reason: str
    #: False when the rule could not be checked because a run lacks the metric.
    #: Such a verdict has ``regressed=True`` too: an unchecked gate fails.
    evaluated: bool = True

    @property
    def status(self) -> str:
        """``"pass"``, ``"fail"`` or ``"unknown"`` (could not be evaluated)."""
        if not self.evaluated:
            return "unknown"
        return "fail" if self.regressed else "pass"


@dataclass
class ComparisonReport:
    """Everything a comparison produced: the table, the verdicts, the caveats."""

    metrics: list[MetricDelta] = field(default_factory=list)
    verdicts: list[Verdict] = field(default_factory=list)
    config_warnings: list[str] = field(default_factory=list)
    #: Caveats about the baseline that do not make it incomparable, so they never
    #: trip ``--strict-config``: steps averaged over fewer runs than the glob matched.
    baseline_notes: list[str] = field(default_factory=list)
    baseline_sources: list[str] = field(default_factory=list)
    baseline_runs: int = 1
    #: Names what was compared in the heading (one endpoint of a ``--url-file``
    #: run). Empty for a single run, whose output is unchanged.
    label: str = ""
    strict_config: bool = False

    @property
    def regressed(self) -> bool:
        return any(v.regressed for v in self.verdicts)

    @property
    def unevaluated(self) -> int:
        """How many rules could not be evaluated."""
        return sum(1 for v in self.verdicts if not v.evaluated)

    @property
    def exit_code(self) -> int:
        # A strict mismatch takes precedence even when a rule also fired.
        if self.strict_config and self.config_warnings:
            return EXIT_FAILED
        return EXIT_REGRESSION if self.regressed else 0


def _build_delta(baseline: dict, current: dict, metric: str) -> MetricDelta:
    canonical = _ALIASES.get(metric, metric)
    step = _split_step_metric(canonical)
    if step is None:
        entry = _METRICS.get(canonical)
        higher_is_better = entry[2] if entry else False
    else:
        higher_is_better = step[1] in _HIGHER_IS_BETTER_STEP_FIELDS
    return MetricDelta(
        metric=canonical,
        unit=metric_unit(canonical),
        baseline=metric_value(baseline, canonical),
        current=metric_value(current, canonical),
        higher_is_better=higher_is_better,
    )


def _evaluate(
    rule: FailOn, delta: MetricDelta, side_doc: "dict[str, dict] | None" = None
) -> Verdict:
    before, after = delta.baseline, delta.current
    if before is None or after is None:
        side = "baseline" if before is None else "current"
        reason = f"not evaluated: {rule.metric} missing from the {side} run"
        split = _split_step_metric(rule.metric)
        if split is not None and side_doc is not None:
            step_name, field_name = split
            stats = (side_doc[side].get("step_stats") or {}).get(step_name)
            if isinstance(stats, dict):
                fields = sorted(
                    f for f in stats if f in _STEP_FIELDS and _num(stats[f]) is not None
                )
                reason = (
                    f"not evaluated: step {step_name} has no {field_name} field in the "
                    f"{side} run (fields: {', '.join(fields) if fields else 'none'})"
                )
            else:
                steps = [m for m in known_metrics(side_doc[side]) if m.startswith(_STEP_PREFIX)]
                names = sorted(
                    {parts[0] for m in steps if (parts := _split_step_metric(m)) is not None}
                )
                reason += f" (steps in that run: {', '.join(names) if names else 'none'})"
        elif (note := percentile_sample_note(rule.metric)) is not None:
            reason += f" ({note})"
        return Verdict(rule, delta, True, reason, evaluated=False)

    # Compare the decimal values from the reports. Subtracting binary floats
    # first can turn an exact +50ms into a breach. A tolerance would also
    # swallow real changes just beyond the limit.
    baseline = _exact(before)
    absolute = _exact(after) - baseline
    observed: "Fraction | float" = absolute
    if rule.relative:
        if baseline:
            observed = absolute * 100 / abs(baseline)
        elif absolute:
            # 0 -> 0 is no change; 0 -> n is an unbounded change in n's direction.
            observed = math.inf if absolute > 0 else -math.inf
    try:
        shown = float(observed)
    except OverflowError:  # a change too large for a float
        shown = math.inf if observed > 0 else -math.inf
    if rule.relative:
        rendered = f"{shown:+.2f}%"
    elif delta.unit == _BYTES:
        # Exact: the limit next to it is in bytes, and the JSON output has this text.
        rendered = f"{shown:+,.0f}B"
    else:
        rendered = format_value(shown, delta.unit, signed=True)

    amount = _exact(rule.amount)
    regressed = observed > amount if rule.operator == ">" else observed < amount
    verb = "exceeded" if regressed else "within"
    return Verdict(rule, delta, regressed, f"{rendered} {verb} {rule.describe()}")


def _partial_steps(baseline: dict) -> "dict[str, tuple[int, int]]":
    """Steps of an averaged baseline that fewer runs than the glob matched recorded."""
    total = int(baseline.get("baseline_runs", 1) or 1)
    partial: dict[str, tuple[int, int]] = {}
    for name, block in (baseline.get("step_stats") or {}).items():
        used = block.get("baseline_runs") if isinstance(block, dict) else None
        if isinstance(used, int) and not isinstance(used, bool) and used < total:
            partial[name] = (used, total)
    return partial


def compare_results(
    baseline: dict,
    current: dict,
    rules: "Sequence[FailOn] | None" = None,
    baseline_sources: "Sequence[str] | None" = None,
    *,
    strict_config: bool = False,
) -> ComparisonReport:
    """Diff two result docs and evaluate the regression rules against it."""
    names = list(dict.fromkeys(known_metrics(baseline) + known_metrics(current)))
    partial = _partial_steps(baseline)
    report = ComparisonReport(
        metrics=[_build_delta(baseline, current, name) for name in names],
        config_warnings=config_differences(baseline, current),
        strict_config=strict_config,
        baseline_notes=(
            [
                "steps averaged over fewer baseline runs than the "
                f"{int(baseline.get('baseline_runs', 1) or 1)} matched: "
                + ", ".join(f"{name} ({n} of {total})" for name, (n, total) in partial.items())
            ]
            if partial
            else []
        ),
        baseline_sources=list(baseline_sources or []),
        baseline_runs=int(baseline.get("baseline_runs", 1) or 1),
    )
    for rule in rules or []:
        verdict = _evaluate(
            rule,
            _build_delta(baseline, current, rule.metric),
            {"baseline": baseline, "current": current},
        )
        split = _split_step_metric(verdict.rule.metric)
        if split is not None and split[0] in partial:
            n, total = partial[split[0]]
            verdict.reason += f" (baseline from {n} of {total} runs)"
        report.verdicts.append(verdict)
    return report


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def format_value(value: "float | None", unit: str, signed: bool = False) -> str:
    """Render a value of *unit* for people, compactly and stably.

    :func:`format_metric` does the same for a metric and also knows the byte rate.
    """
    if value is None:
        return "-"
    sign = "-" if value < 0 else "+" if signed else ""
    size = abs(value)
    if unit == _SECONDS:
        return f"{sign}{format_duration(size, _SECONDS_STEP)}"
    if unit == _PERCENT:
        return f"{sign}{size:.2f}%"
    if unit == _BYTES:
        return f"{sign}{format_bytes(size)}"
    if unit == _RATE:
        return f"{sign}{size:,.2f}"
    if float(size).is_integer():
        return f"{sign}{int(size):,}"
    return f"{sign}{size:,.2f}"


def format_metric(metric: str, value: "float | None", signed: bool = False) -> str:
    """Render a value of *metric* in the metric's own unit, or ``-`` for None."""
    text = format_value(value, metric_unit(metric), signed)
    return f"{text}/s" if metric == "transfer_rate" and value is not None else text


def _pct_cell(delta: MetricDelta) -> str:
    pct = delta.delta_pct
    return "-" if pct is None else f"{pct:+.2f}%"


def _rows(report: ComparisonReport) -> list[tuple[str, str, str, str, str]]:
    rows = []
    for delta in report.metrics:
        rows.append(
            (
                delta.metric,
                format_metric(delta.metric, delta.baseline),
                format_metric(delta.metric, delta.current),
                format_metric(delta.metric, delta.delta, signed=True),
                _pct_cell(delta),
            )
        )
    return rows


def _render_table(report: ComparisonReport, file: TextIO) -> None:
    headers = ("Metric", "Baseline", "Current", "Delta", "Change")
    # Step names, paths and rules can come from a file or another machine. Escaped
    # before the columns are measured, and again as whole lines below.
    rows = [[safe_text(cell) for cell in row] for row in _rows(report)]
    widths = [
        max(len(headers[i]), max((len(r[i]) for r in rows), default=0)) for i in range(len(headers))
    ]

    def line(text: str = "") -> None:
        print(safe_text(text), file=file)

    line()
    line("=" * 70)
    line(f"  BASELINE COMPARISON: {report.label}" if report.label else "  BASELINE COMPARISON")
    line("=" * 70)
    if report.baseline_sources:
        label = ", ".join(report.baseline_sources)
        if report.baseline_runs > 1:
            label = f"{label} (mean of {report.baseline_runs} runs)"
        line(f"  Baseline: {label}")
    for warning in report.config_warnings:
        line(f"  WARNING: config differs -- {warning}")
    for note in report.baseline_notes:
        line(f"  NOTE: {note}")
    line()

    header_line = "  " + "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    line(header_line)
    line("  " + "  ".join("-" * w for w in widths))
    for row in rows:
        line("  " + "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))

    if report.verdicts:
        line()
        for verdict in report.verdicts:
            mark = "UNKNOWN" if not verdict.evaluated else ("FAIL" if verdict.regressed else "PASS")
            line(f"  [{mark}] {verdict.rule.raw}: {verdict.reason}")
        line()
        if report.regressed:
            total = len(report.verdicts)
            unknown = report.unevaluated
            fired = sum(1 for v in report.verdicts if v.regressed) - unknown
            if fired:
                summary = f"{fired} of {total} rule(s) fired"
                if unknown:
                    summary += f", {unknown} could not be evaluated"
            else:
                summary = f"{unknown} of {total} rule(s) could not be evaluated"
            line(f"  REGRESSION: {summary}")
        else:
            line(f"  OK: all {len(report.verdicts)} rule(s) passed")


def comparison_markdown(report: ComparisonReport, delta_column: bool = True) -> list[str]:
    """The lines from the baseline's name to the verdict of each rule, without a heading.

    ``pywrkr summary`` leaves the ``Delta`` column out to keep its report narrow.
    """
    lines: list[str] = []
    if report.baseline_sources:
        label = ", ".join(code_span(s) for s in report.baseline_sources)
        if report.baseline_runs > 1:
            label = f"{label} (mean of {report.baseline_runs} runs)"
        lines += [f"Baseline: {label}", ""]
    for warning in report.config_warnings:
        lines += [f"> **Warning:** config differs — {inline_text(warning)}", ""]
    for note in report.baseline_notes:
        lines += [f"> **Note:** {inline_text(note)}", ""]

    header = ("Metric", "Baseline", "Current", "Delta", "Change")
    for row in (header, ("---", "---:", "---:", "---:", "---:"), *_rows(report)):
        cells = row if delta_column else (*row[:3], row[4])
        lines.append("| " + " | ".join(inline_text(cell) for cell in cells) + " |")

    if report.verdicts:
        lines.append("")
        for verdict in report.verdicts:
            mark = "⚠️" if not verdict.evaluated else ("❌" if verdict.regressed else "✅")
            lines.append(f"- {mark} {code_span(verdict.rule.raw)} — {inline_text(verdict.reason)}")
    return lines


def _render_markdown(report: ComparisonReport, file: TextIO) -> None:
    heading = "### pywrkr baseline comparison"
    print(f"{heading}: {code_span(report.label)}\n" if report.label else f"{heading}\n", file=file)
    for line in comparison_markdown(report):
        print(line, file=file)

    if report.verdicts:
        print(file=file)
        if report.unevaluated:
            print(
                f"**Regression detected.** {report.unevaluated} rule(s) could not be evaluated.",
                file=file,
            )
        else:
            print(
                "**Regression detected.**" if report.regressed else "**No regression detected.**",
                file=file,
            )


def _round(value: "float | None") -> "float | None":
    # A finite pair can still overflow when subtracted or divided; JSON has no
    # Infinity, so an overflowed value is written as null, like a zero baseline's %.
    return None if value is None or not math.isfinite(value) else round(value, 9)


def _json_payload(report: ComparisonReport) -> dict:
    """The ``--compare-format json`` document for *report*."""
    return {
        "schema_version": SCHEMA_VERSION,
        "regressed": report.regressed,
        "exit_code": report.exit_code,
        "baseline_sources": report.baseline_sources,
        "baseline_runs": report.baseline_runs,
        "config_warnings": report.config_warnings,
        "baseline_notes": report.baseline_notes,
        "metrics": [
            {
                "metric": d.metric,
                "unit": d.unit,
                # Rounded so subtraction noise (0.19999999999999998) does not
                # leak into machine-readable output or golden-file tests. Nine
                # places still resolves nanoseconds.
                "baseline": _round(d.baseline),
                "current": _round(d.current),
                "delta": _round(d.delta),
                "delta_pct": (
                    None
                    if d.delta_pct is None or not math.isfinite(d.delta_pct)
                    else round(d.delta_pct, 6)
                ),
            }
            for d in report.metrics
        ],
        "rules": [
            {
                "expression": v.rule.raw,
                "metric": v.rule.metric,
                "regressed": v.regressed,
                "status": v.status,
                "reason": v.reason,
            }
            for v in report.verdicts
        ],
    }


def _render_json(report: ComparisonReport, file: TextIO) -> None:
    json.dump(_json_payload(report), file, indent=2, allow_nan=False)
    print(file=file)


def render_report(report: ComparisonReport, fmt: str = "table", file: TextIO | None = None) -> None:
    """Write *report* in one of :data:`COMPARE_FORMATS`."""
    out = file if file is not None else sys.stdout
    if fmt == "markdown":
        _render_markdown(report, out)
    elif fmt == "json":
        _render_json(report, out)
    else:
        _render_table(report, out)
