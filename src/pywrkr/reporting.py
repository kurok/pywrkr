"""Output formatting, reporting, and observability exports for pywrkr."""

import base64
import contextvars
import csv
import glob
import importlib.resources
import importlib.util
import json
import logging
import math
import os
import re
import stat
import statistics
import sys
import textwrap
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime
from functools import cached_property
from itertools import accumulate
from string import Template
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Collection,
    Iterable,
    Mapping,
    NamedTuple,
    Sequence,
    TextIO,
)
from urllib.parse import parse_qsl, unquote, urlparse, urlsplit, urlunparse, urlunsplit

from pywrkr.compare import (
    _ALIASES,
    _BYTES,
    _COUNT,
    _METRICS,
    _PERCENT,
    _PERCENTILE_KEYS,
    _RATE,
    _SECONDS,
    SCHEMA_VERSION,
    TAIL_PERCENTILE_MIN_SAMPLES,
    ResultsError,
    _parse_metric_amount,
    compare_results,
    load_baseline,
    metric_unit,
    metric_value,
    percentile_sample_note,
    render_report,
    step_metric_value,
)
from pywrkr.config import (
    LATENCY_PHASES,
    BenchmarkConfig,
    BreakdownSampler,
    LatencyBreakdown,
    LatencySampler,
    LatencyTotals,
    StepResult,
    Threshold,
    WorkerStats,
    _query_name_is_safe,
    breakdown_phase_values,
    error_percentage,
    loggable_url,
)
from pywrkr.exit_codes import EXIT_FAILED, combine_exit_codes
from pywrkr.status_keys import status_code_name
from pywrkr.svg_charts import bar_chart, donut_chart, line_chart
from pywrkr.terminal import safe_text
from pywrkr.traffic_profiles import RateLimiter

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pywrkr.config import WsStats

_logger = logging.getLogger(__name__)

# Optional third-party availability flags
RICH_AVAILABLE = importlib.util.find_spec("rich") is not None

try:
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import (
        MetricExportResult,
        PeriodicExportingMetricReader,
    )
    from opentelemetry.sdk.resources import Resource

    OTEL_AVAILABLE = True
except ImportError:
    OTEL_AVAILABLE = False

# ---------------------------------------------------------------------------
# Chart color constants
# ---------------------------------------------------------------------------

COLOR_GREEN = "rgba(76, 175, 80, 0.8)"
COLOR_YELLOW = "rgba(255, 193, 7, 0.8)"
COLOR_RED = "rgba(244, 67, 54, 0.8)"
COLOR_BLUE = "rgba(33, 150, 243, 0.8)"
COLOR_ORANGE = "rgba(255, 152, 0, 0.8)"
COLOR_PURPLE = "rgba(156, 39, 176, 0.8)"
COLOR_CYAN = "rgba(0, 188, 212, 0.8)"

# Status code colors (slightly higher opacity for pie chart)
STATUS_COLOR_2XX = "rgba(76, 175, 80, 0.85)"
STATUS_COLOR_3XX = "rgba(33, 150, 243, 0.85)"
STATUS_COLOR_4XX = "rgba(255, 152, 0, 0.85)"
STATUS_COLOR_5XX = "rgba(244, 67, 54, 0.85)"
STATUS_COLOR_NONE = "rgba(158, 158, 158, 0.85)"

# ---------------------------------------------------------------------------
# Values that a reservoir keeps beside its sample
# ---------------------------------------------------------------------------


def _seen(samples: Sequence) -> int:
    """How many values *samples* stands for: a full reservoir saw more than it kept."""
    return max(getattr(samples, "total_seen", 0), len(samples))


def _is_sampled(samples: Sequence) -> bool:
    """Whether *samples* holds only a part of the values it stands for."""
    return _seen(samples) > len(samples)


def _mean(values: Sequence[float]) -> float:
    """The mean of finite *values*: exact to the last digits, in a tenth of the time."""
    try:
        mean = math.fsum(values) / len(values)
    except OverflowError:
        return statistics.mean(values)
    # Rounding must not push the mean of equal values past them.
    return min(max(mean, min(values)), max(values))


def _stdev(values: Sequence[float], mean: float) -> float:
    """The sample standard deviation of finite *values*, 0.0 for a single one."""
    if len(values) < 2:
        return 0.0
    try:
        return math.sqrt(math.fsum((x - mean) ** 2 for x in values) / (len(values) - 1))
    except OverflowError:
        return statistics.stdev(values)


class LatencySummary:
    """The statistics of latencies that a sample alone cannot give reliably.

    Up to the size of the reservoir they are computed from the values. Above it
    they come from the totals of the :class:`~pywrkr.config.LatencySampler`, which
    cover every request (#697): one request of 1.5 s among 400,000 of 2 ms
    is otherwise not in the sample at all, or stands for four such requests.

    Attributes:
        finite: The finite values in the sample, in ascending order. Percentiles
            come from these.
        count: Latencies that the statistics cover; 0 when there is none, and
            the other statistics then do not exist.
    """

    def __init__(self, samples: Sequence[float]) -> None:
        self.finite = sorted(x for x in samples if math.isfinite(x))
        self.sampled = bool(self.finite) and _is_sampled(samples)
        self.count = _seen(samples) if self.sampled else len(self.finite)
        self._samples = samples

    @cached_property
    def _totals(self) -> LatencyTotals | None:
        if self.sampled and isinstance(self._samples, LatencySampler):
            return self._samples.totals()
        return None

    @cached_property
    def min(self) -> float:
        return self.finite[0] if self._totals is None else self._totals.low

    @cached_property
    def max(self) -> float:
        return self.finite[-1] if self._totals is None else self._totals.high

    @cached_property
    def mean(self) -> float:
        if self._totals is None or not math.isfinite(self._totals.total):
            return _mean(self.finite)
        # Rounding must not push the mean of equal values past them.
        return min(max(self._totals.total / self.count, self.min), self.max)

    @cached_property
    def stdev(self) -> float:
        """The sample standard deviation, 0.0 for a single latency."""
        if self._totals is None or not math.isfinite(self._totals.squares):
            return _stdev(self.finite, _mean(self.finite))
        total, squares = self._totals.total, self._totals.squares
        return math.sqrt(max(squares - total * total / self.count, 0.0) / (self.count - 1))

    @cached_property
    def percentiles(self) -> dict[float, float]:
        """The pairs of :func:`compute_percentiles`, by percentile."""
        return dict(compute_percentiles(self.finite))


class RunStatistics:
    """The statistics of a finished run, each computed once, when first read.

    The export, the gates and every report need the same numbers. Whoever ends a
    run makes one of these and hands it to all of them (#723). *stats* must not
    change after that.
    """

    def __init__(self, stats: WorkerStats, duration: float) -> None:
        self._stats = stats
        self._duration = duration

    @cached_property
    def latency(self) -> LatencySummary:
        return LatencySummary(self._stats.latencies)

    @cached_property
    def steps(self) -> dict[str, dict]:
        """The blocks of :func:`build_step_stats`."""
        return build_step_stats(self._stats, self._duration)

    @cached_property
    def breakdown(self) -> dict:
        """The unrounded result of :func:`aggregate_breakdowns`."""
        return aggregate_breakdowns(self._stats.breakdowns)


# ---------------------------------------------------------------------------
# Latency breakdown aggregation
# ---------------------------------------------------------------------------


def aggregate_breakdowns(breakdowns: list[LatencyBreakdown]) -> dict:
    """Compute aggregate statistics for a list of LatencyBreakdown objects.

    Returns a dict with keys: dns, connect, tls, ttfb, transfer, total.
    Each has: avg, min, max, p50, p95, count.
    Also includes: new_connections, reused_connections.

    The averages and percentiles of a full reservoir are estimates. The counts
    and the extremes come from its totals and cover every request.
    """
    if not breakdowns:
        return {}
    seen = _seen(breakdowns)
    columns = list(zip(*(breakdown_phase_values(b) for b in breakdowns)))
    if isinstance(breakdowns, BreakdownSampler) and _is_sampled(breakdowns):
        new_connections, lows, highs = breakdowns.totals()
    else:
        new_connections = sum(1 for b in breakdowns if not b.is_reused)
        lows, highs = [min(c) for c in columns], [max(c) for c in columns]

    # Only report phases every sample actually measured. The httpx backend has
    # no hooks for DNS/TCP/TLS, and averaging in zeros for those would invent a
    # suspiciously fast connection phase rather than admitting it is unknown.
    measurable = set(getattr(breakdowns[0], "available", None) or ())
    for b in breakdowns[1:]:
        measurable &= set(getattr(b, "available", None) or ())

    phases = {
        name: (values, low, high)
        for name, values, low, high in zip(LATENCY_PHASES, columns, lows, highs)
        if name in measurable
    }

    result: dict = {}
    # Connection reuse is only knowable from the connection-level hooks. Under
    # HTTP/2 in particular, "200 new connections" would be flatly wrong: that is
    # one connection carrying 200 streams.
    if "connect" in measurable:
        result["new_connections"] = new_connections
        result["reused_connections"] = seen - new_connections

    for name, (values, low, high) in phases.items():
        sorted_vals = sorted(values)
        n = len(sorted_vals)
        result[name] = {
            "avg": _mean(values),
            "min": low,
            "max": high,
            "p50": sorted_vals[_nearest_rank_idx(50, n)],
            "p95": sorted_vals[_nearest_rank_idx(95, n)],
            "count": seen,
        }

    return result


#: The breakdown phases, in display order, with their labels. The terminal and
#: the HTML report both read this, so the two cannot name them differently.
BREAKDOWN_PHASES: "tuple[tuple[str, str], ...]" = (
    ("dns", "DNS Lookup"),
    ("connect", "TCP Connect"),
    ("tls", "TLS Handshake"),
    ("ttfb", "TTFB"),
    ("transfer", "Transfer"),
    ("total", "Total"),
)
#: Phases that exist only on a request that opened a connection.
_CONNECTION_PHASES = ("dns", "connect", "tls")
BREAKDOWN_NA = "n/a"
BREAKDOWN_NO_REUSE_TEXT = "not observable on this backend"
BREAKDOWN_TLS_NOTE = "TCP Connect includes the TLS handshake."


class BreakdownRow(NamedTuple):
    """One phase of the latency breakdown, as the strings both reports show."""

    phase: str
    label: str
    measured: bool
    avg: str
    min: str
    p50: str
    p95: str
    max: str


def breakdown_phase_measured(agg: dict, phase: str) -> bool:
    """True when *phase* has data in the aggregate.

    A phase missing from *agg* was not observable (HTTP/2, no body read). A DNS,
    connect or TLS phase whose maximum is 0 was seen by no sampled request, as
    on a run that only reused connections; a ``0.00us`` there would read as a
    measured, instant phase.
    """
    data = agg.get(phase)
    if not data:
        return False
    return not (phase in _CONNECTION_PHASES and data["max"] == 0)


def breakdown_rows(agg: dict, include_missing: bool = False) -> list[BreakdownRow]:
    """The breakdown phases of an :func:`aggregate_breakdowns` result, formatted.

    Values come from the unrounded aggregate (the ``--json`` file rounds to six
    places, which can change the formatted unit). A phase that was not measured
    has ``n/a`` in every column. Phases missing from *agg* are left out unless
    *include_missing* is set.
    """
    rows: list[BreakdownRow] = []
    for phase, label in BREAKDOWN_PHASES:
        if phase not in agg and not include_missing:
            continue
        if not breakdown_phase_measured(agg, phase):
            rows.append(BreakdownRow(phase, label, False, *([BREAKDOWN_NA] * 5)))
            continue
        d = agg[phase]
        rows.append(
            BreakdownRow(
                phase,
                label,
                True,
                format_duration(d["avg"]),
                format_duration(d["min"]),
                format_duration(d["p50"]),
                format_duration(d["p95"]),
                format_duration(d["max"]),
            )
        )
    return rows


def breakdown_notes(agg: dict, url: str) -> list[str]:
    """Notes that explain a reading of the breakdown.

    aiohttp reports TCP connect and TLS as one step, so ``tls`` is always zero
    and, on an https or wss target, the connect time includes the handshake.
    """
    if (
        breakdown_phase_measured(agg, "connect")
        and not breakdown_phase_measured(agg, "tls")
        and urlparse(url).scheme.lower() in ("https", "wss")
    ):
        return [BREAKDOWN_TLS_NOTE]
    return []


# ---------------------------------------------------------------------------
# Template loader
# ---------------------------------------------------------------------------


def _load_template(name: str) -> Template:
    """Load an HTML template from the templates package."""
    ref = importlib.resources.files("pywrkr.templates").joinpath(name)
    return Template(ref.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def format_bytes(n: float) -> str:
    """Format byte count to human-readable string (B/KB/MB/GB/TB)."""
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:.2f}{unit}"
        n /= 1024
    return f"{n:.2f}TB"


def _step_decimals(step: float) -> int:
    """Decimals (at most 9) that show a tenth of *step*, so values one step apart differ."""
    return min(9, max(0, 1 - math.floor(math.log10(step)))) if step > 0 else 0


def format_duration(secs: float, step: float = 0.0) -> str:
    """Format seconds to human-readable duration string (us/ms/s).

    There are two decimals, or more where values *step* seconds apart need them.
    """
    if secs < 0.001:
        scale, unit = 1_000_000, "us"
    elif secs < 1:
        scale, unit = 1000, "ms"
    else:
        scale, unit = 1, "s"
    return f"{secs * scale:.{max(2, _step_decimals(step * scale))}f}{unit}"


def describe_session_mode(config: BenchmarkConfig) -> str:
    """Describe how cookies are scoped for this run, for banners and summaries."""
    if not config.session_cookies:
        return "off (static -C cookies only)"
    if config.scenario is not None and config.scenario.session == "fresh_per_iteration":
        return "cookie jar per user, cleared each iteration"
    return "cookie jar per user"


def describe_run_mode(config: BenchmarkConfig) -> str:
    """Describe the run mode for the terminal summary and the HTML report.

    One function feeds both, so the two cannot drift apart again.
    """
    if config.websocket is not None:
        return f"websocket, {config.duration}s duration"
    if config.scenario:
        mode = f"scenario '{safe_text(config.scenario.name)}'"
        if config.users:
            mode += f", {config.users} virtual users, {config.duration}s"
        elif config.duration:
            mode += f", {config.duration}s duration"
        return mode
    if config.users:
        return f"{config.users} virtual users, {config.duration}s"
    if config.num_requests:
        return f"{config.num_requests} requests"
    return f"{config.duration}s duration"


def _format_success_rate(stats: "WorkerStats") -> str | None:
    """``99.50% (1,990/2,000)``, or None when no request was made."""
    if stats.total_requests <= 0:
        return None
    ok = max(stats.total_requests - stats.errors, 0)
    return f"{ok / stats.total_requests * 100:.2f}% ({ok:,}/{stats.total_requests:,})"


def _format_http_versions(http_versions: "Mapping[str, int]") -> str:
    """``1.1: 1,990, 2: 10``, in version order."""
    return ", ".join(f"{safe_text(ver)}: {n:,}" for ver, n in sorted(http_versions.items()))


def _format_wire_bytes(stats: WorkerStats) -> str:
    """The compressed body bytes and their coverage, e.g. ``7.65KB (144 of 144 responses)``."""
    if not stats.wire_bytes_responses:
        if stats.encoding_unknown_responses:
            return "unknown (a worker that does not report it)"
        return "not measurable (no Content-Length on any response)"
    coverage = (
        f"{stats.wire_bytes_responses:,} of {stats.total_requests:,} responses"
        if stats.wire_bytes_responses != stats.total_requests
        else f"{stats.wire_bytes_responses:,} responses"
    )
    return f"{format_bytes(stats.total_wire_bytes)} ({coverage}, headers excluded)"


def _format_content_encodings(stats: WorkerStats) -> str:
    """``gzip: 1,990``, plus what it means for the byte counters (#450).

    Responses from a worker that does not report the encoding are listed as
    unknown: they are not known to be uncompressed.
    """
    parts = [f"{safe_text(enc)}: {n:,}" for enc, n in sorted(stats.content_encodings.items())]
    if stats.encoding_unknown_responses:
        parts.append(f"unknown: {stats.encoding_unknown_responses:,}")
    # Nothing was counted when the bodies were not read (--no-read-body).
    note = "transfer counts the decoded body" if stats.total_bytes else "bodies not read"
    return f"{', '.join(parts)} ({note})"


# ---------------------------------------------------------------------------
# Report printers
# ---------------------------------------------------------------------------


def latency_histogram(
    summary: LatencySummary, buckets: int
) -> tuple[float, float, list[int]] | None:
    """``(low, bucket width, requests per bucket)``, or None without a finite sample.

    A single bucket of width 0 means that every latency is the same. The counts
    add up to the number of requests: those of a sampled run are scaled up, with
    the fastest and the slowest request, which are known, in the outer buckets.
    """
    if not summary.count:
        return None
    low, high = summary.min, summary.max
    if low == high:
        return low, 0.0, [summary.count]
    width = (high - low) / buckets
    if not math.isfinite(width) or width <= 0:
        return None
    counts = [0] * buckets
    for x in summary.finite:
        counts[min(int((x - low) / width), buckets - 1)] += 1
    if summary.sampled:
        # Rounding the running sum keeps the sum of the counts exact.
        scale = (summary.count - 2) / len(summary.finite)
        edges = [round(kept * scale) for kept in accumulate(counts, initial=0)]
        counts = [hi - lo for lo, hi in zip(edges, edges[1:])]
        counts[0] += 1
        counts[-1] += 1
    return low, width, counts


def print_latency_histogram(
    latencies: list[float], buckets: int = 20, file: TextIO = sys.stdout
) -> None:
    """Print an ASCII histogram of latency distribution."""
    _print_histogram(LatencySummary(latencies), buckets, file)


def _print_histogram(summary: LatencySummary, buckets: int = 20, file: TextIO = sys.stdout) -> None:
    histogram = latency_histogram(summary, buckets)
    if histogram is None:
        return
    mn, width, counts = histogram
    if width == 0:
        print(f"  All requests: {format_duration(mn)}", file=file)
        return
    max_count = max(counts)
    bar_max = 40
    note = f", estimated from {len(summary.finite):,} samples" if summary.sampled else ""
    print(f"  Latency Distribution (histogram{note}):", file=file)
    for i, count in enumerate(counts):
        lo = mn + i * width
        hi = lo + width
        bar_len = int(count / max_count * bar_max) if max_count else 0
        bar = "#" * bar_len
        pct = count / summary.count * 100
        print(
            f"    {format_duration(lo, width):>10} - {format_duration(hi, width):>10} "
            f"| {bar:<{bar_max}} | {count:>6} ({pct:5.1f}%)",
            file=file,
        )


def _nearest_rank_idx(percentile: float, n: int) -> int:
    """Return the nearest-rank index for *percentile* in a sorted list of length *n*."""
    # All supported percentiles have at most two decimal places. Compute
    # ceil(rank) - 1 in basis points so p99.9 of 1000 stays at index 998.
    basis_points = round(percentile * 100)
    return min((basis_points * n - 1) // 10_000, n - 1)


def compute_percentiles(latencies: list[float]) -> list[tuple[float, float]]:
    """Return list of (percentile, value) pairs.

    Non-finite samples (inf/NaN) are dropped before sorting so they cannot
    poison the nearest-rank result. High tail percentiles are only reported
    when the sample size can actually resolve them: p99.9 requires n >= 1000
    and p99.99 requires n >= 10000. For smaller samples these collapse to the
    max (and to each other / p99), so they are omitted rather than implying
    tail resolution the data does not support.
    """
    finite = [x for x in latencies if math.isfinite(x)]
    if not finite:
        return []
    sorted_lat = sorted(finite)
    n = len(sorted_lat)
    percentiles = [50, 75, 90, 95, 99]
    for name, minimum in TAIL_PERCENTILE_MIN_SAMPLES.items():
        if n >= minimum:
            percentiles.append(float(name[1:]))
    result = []
    for p in percentiles:
        result.append((p, sorted_lat[_nearest_rank_idx(p, n)]))
    return result


# ---------------------------------------------------------------------------
# Threshold support (SLO pass/fail)
# ---------------------------------------------------------------------------

#: Metric names the ``step:`` form accepts: the fields a step block records,
#: plus error_rate. The aggregate form accepts every ``--fail-on`` metric.
_STEP_THRESHOLD_NAMES = (
    "p50",
    "p75",
    "p90",
    "p95",
    "p99",
    "p99.9",
    "p99.99",
    "avg_latency",
    "max_latency",
    "min_latency",
    "error_rate",
    "rps",
)

_STEP_THRESHOLD_ALTERNATION = "|".join(
    re.escape(m) for m in sorted(_STEP_THRESHOLD_NAMES, key=len, reverse=True)
)

#: The aggregate form takes any name; it is validated against the shared
#: `compare` vocabulary so --threshold and --fail-on cannot drift apart.
_THRESHOLD_PATTERN = re.compile(
    r"^\s*(?P<metric>[A-Za-z_][A-Za-z0-9_.]*)"
    r"\s*(?P<op><=|>=|==|<|>)\s*"
    r"(?P<value>[0-9]*\.?[0-9]+)\s*(?P<unit>ms|s|us|%)?\s*$"
)

#: ``step:<name> <metric> <op> <value>``. The step name is non-greedy and the
#: metric alternation anchors where it ends, so a name containing spaces --
#: which the default `METHOD /path` naming produces -- still parses.
_STEP_THRESHOLD_PATTERN = re.compile(
    rf"^\s*step:\s*(?P<step>.+?)\s+(?P<metric>{_STEP_THRESHOLD_ALTERNATION})"
    r"\s*(?P<op><=?|>=?)\s*"
    r"(?P<value>[0-9]*\.?[0-9]+)\s*(?P<unit>ms|s|us|%)?\s*$"
)

_PERCENTILE_MAP = {
    "p50": 50,
    "p75": 75,
    "p90": 90,
    "p95": 95,
    "p99": 99,
    "p99.9": 99.9,
    "p99.99": 99.99,
}

#: ``==`` is exact, which only means something for integers and a rate that is
#: derived from them; on a measured latency it would never hold.
_EQUALITY_METRICS = frozenset({"total_requests", "total_errors", "total_bytes", "error_rate"})

_ALIAS_LIST = ", ".join(_ALIASES)


def parse_threshold(expr: str) -> "Threshold":
    """Parse a threshold expression into a Threshold.

    Accepts an aggregate form, ``p95 < 300ms``, and a per-step form,
    ``step:checkout p95 < 800ms``. For a scenario the aggregate is a blend of
    every step, so adding fast steps improves it while the step that matters
    stays out of budget; the per-step form is the one that expresses the SLO.

    The aggregate form accepts every ``--fail-on`` metric and its aliases; the
    canonical name is stored in ``Threshold.metric`` and the user's text in
    ``raw_expr``.

    Raises:
        ValueError: The expression is malformed, names an unknown metric, or
            uses a unit or operator the metric does not take.
    """
    step: "str | None" = None
    m = _STEP_THRESHOLD_PATTERN.match(expr)
    if m:
        step = m.group("step").strip()
        if not step:
            raise ValueError(f"Invalid threshold expression, empty step name: {expr!r}")
        metric = m.group("metric")
        operator = m.group("op")
        raw_value = m.group("value")
        unit = m.group("unit")
        return _finish_threshold(expr, metric, operator, raw_value, unit, step)

    if expr.lstrip().startswith("step:"):
        # Only reached when the step pattern did not match.
        names = ", ".join(_STEP_THRESHOLD_NAMES)
        raise ValueError(
            f"Invalid per-step threshold: {expr!r}. "
            f"Expected 'step:<name> <metric> <op> <value>[unit]' with a metric from: {names}; "
            "the step form supports <, <=, > and >= only"
        )

    m = _THRESHOLD_PATTERN.match(expr)
    if not m:
        raise ValueError(
            f"Invalid threshold expression: {expr!r}. "
            "Expected '<metric> <op> <value>[unit]', e.g. 'p95 < 300ms' or 'error_rate < 1%'"
        )
    name, operator, raw_value, unit = m.group("metric", "op", "value", "unit")
    metric = _ALIASES.get(name, name)
    if metric not in _METRICS:
        raise ValueError(
            f"Unknown metric {name!r} in --threshold {expr.strip()!r}. "
            f"Known metrics: {', '.join(sorted(_METRICS))}; aliases: {_ALIAS_LIST}. "
            "Operators: <, <=, >, >=, ==. "
            "Per step: step:<name> <metric> <op> <value>"
        )
    if operator == "==" and metric not in _EQUALITY_METRICS:
        raise ValueError(
            f"Invalid operator '==' for {metric!r} in: {expr!r}. "
            "'==' applies to counts and error_rate; use <= or >="
        )
    value = _parse_metric_amount(raw_value, unit)
    kind = metric_unit(metric)

    if kind == _SECONDS:
        if unit == "%":
            raise ValueError(f"Invalid unit '%' for latency metric {metric!r} in: {expr!r}")
        elif unit is None:
            # A bare latency number is interpreted as seconds, which silently
            # turns a misremembered 'p99<5' (meant as 5ms) into a green gate.
            # Keep the seconds semantics for backward compatibility, but warn.
            _logger.warning(
                "Threshold %r has no time unit; interpreting %s as %s seconds. "
                "Add an explicit unit (e.g. '%sms') to avoid silently gating in seconds.",
                expr.strip(),
                raw_value,
                raw_value,
                raw_value,
            )
    elif kind == _PERCENT:
        # '%' is optional; value is always a percentage number
        if unit in ("ms", "s", "us"):
            raise ValueError(f"Invalid unit {unit!r} for {metric!r} in: {expr!r}")
    elif unit is not None:
        # Rates, counts and byte totals take a bare number.
        raise ValueError(
            f"Invalid unit {unit!r} for {metric!r} in: {expr!r}. "
            "Use a bare number (bytes for total_bytes and transfer_rate)"
        )

    return Threshold(metric=metric, operator=operator, value=value, raw_expr=expr.strip())


def _finish_threshold(expr, metric, operator, raw_value, unit, step):
    """Convert units and build a Threshold, sharing the aggregate form's rules."""
    parsed = parse_threshold(f"{metric} {operator} {raw_value}{unit or ''}")
    return Threshold(
        metric=metric,
        operator=operator,
        value=parsed.value,
        raw_expr=expr.strip(),
        step=step,
    )


def _status_total(stats: "WorkerStats") -> int:
    """How many attempts could have got a status code: the whole of the status shares.

    A request gets one each. In a WebSocket run a request is a message, and only
    the handshakes get a status code.
    """
    if stats.ws is not None and stats.ws.primary_metric != "steps":
        return stats.ws.connections_opened + stats.ws.connections_failed
    return stats.total_requests


def all_requests_failed(stats: "WorkerStats") -> bool:
    """True when the run made requests and every one of them counted as an error.

    ``stats.errors`` already covers transport errors, HTTP >= 400, failed
    assertions and extract failures, so this is the no-threshold counterpart of
    the "measured nothing" failure: the target was never successfully reached.
    """
    return stats.errors > 0 and stats.errors >= stats.total_requests


def evaluate_thresholds(
    thresholds: "list[Threshold]",
    stats: "WorkerStats",
    duration: float,
    measured: "RunStatistics | None" = None,
) -> "list[tuple[Threshold, float | None, bool]]":
    """Evaluate thresholds against benchmark results.

    Returns a list of ``(threshold, actual_value, passed)`` tuples, where
    *actual_value* is None for a metric this run could not produce.

    A metric that could not be measured **fails** its threshold. It used to be
    substituted with 0.0, which made ``p95 < 500ms`` pass on a run that never
    recorded a latency -- a gate reporting success on a run where the service
    was never exercised. A gate that is silent and a gate that is satisfied
    must not look the same. This matches
    :func:`pywrkr.ci.evaluate_from_results`, which reads the same metrics out
    of a results file.

    A genuine zero is still a zero: a run with requests and no failures really
    does have ``error_rate == 0.0`` and keeps passing ``error_rate < 1%``.

    *measured* holds statistics of the run that the caller already has.
    """
    results: list[tuple[Threshold, "float | None", bool]] = []
    if not thresholds:
        return results
    # The same document and readers as `pywrkr summary`, so the two gates agree
    # by construction.
    document = build_results_dict(stats, duration, 0, measured=measured)
    for th in thresholds:
        if th.step is not None:
            actual = step_metric_value(document, th.step, th.metric)
        else:
            actual = metric_value(document, th.metric)
        if actual is not None and not math.isfinite(actual):
            # A NaN/inf latency is not a measurement; it must not satisfy a
            # threshold (NaN compares false, -inf < x compares true).
            actual = None
        if actual is not None:
            actual = float(actual)
        passed = actual is not None and compare_threshold(actual, th.operator, th.value)
        results.append((th, actual, passed))
    return results


def compare_threshold(actual: float, operator: str, threshold: float) -> bool:
    """Compare actual value against threshold using the given operator."""
    if operator == "<":
        return actual < threshold
    if operator == ">":
        return actual > threshold
    if operator == "<=":
        return actual <= threshold
    if operator == ">=":
        return actual >= threshold
    if operator == "==":
        return actual == threshold
    return False


def format_threshold_actual(metric: str, actual: "float | None") -> str:
    """Render a measured threshold value in its metric's own unit.

    None prints as ``not measured`` rather than as a zero: the number does not
    exist, and printing one would be the same lie the gate used to tell.
    """
    if actual is None:
        return "not measured"
    kind = metric_unit(metric)
    if kind == _SECONDS:
        return format_duration(actual)
    if kind == _PERCENT:
        return f"{actual:.2f}%"
    if kind == _BYTES:
        return format_bytes(actual) + ("/s" if metric == "transfer_rate" else "")
    if kind == _COUNT:
        return f"{actual:.0f}"
    if kind == _RATE:
        return f"{actual:.2f}"
    return f"{actual:.4f}"


def threshold_sample_notes(
    verdicts: "Iterable[tuple[str, str | None, float | None, bool]]",
    known_steps: "Collection[str] | None" = None,
) -> list[str]:
    """The percentile-sample notes for thresholds that could not be measured.

    Shared by the terminal table and the HTML report so both explain an
    unmeasured tail percentile in the same words.

    Args:
        verdicts: ``(metric, step, actual, passed)`` per threshold.
        known_steps: Names of the steps that ran. A note for a ``step:``
            threshold is given only when its step is listed.
    """
    notes: list[str] = []
    for metric, step, actual, passed in verdicts:
        applies = step is None or (known_steps is not None and step in known_steps)
        note = percentile_sample_note(metric) if actual is None and not passed and applies else None
        if note is not None and note not in notes:
            notes.append(note)
    return notes


def print_threshold_results(
    results: "list[tuple[Threshold, float | None, bool]]",
    file: TextIO = sys.stdout,
    known_steps: "Collection[str] | None" = None,
    target: "str | None" = None,
) -> None:
    """Print a summary table of threshold evaluation results.

    Args:
        results: ``(threshold, actual, passed)`` triples.
        file: Output stream.
        known_steps: Names of the steps that ran. A sample-size note for a
            ``step:`` threshold is printed only when its step is listed.
        target: Already-redacted ``"GET <url>"`` the thresholds were applied
            to; named in the heading so each ``--url-file`` endpoint's table is
            attributable.
    """
    if not results:
        return
    print(file=file)
    heading = "SLO Threshold Results" if target is None else f"SLO Threshold Results ({target})"
    print(f"  {heading}:", file=file)
    width = max(30, max(len(th.raw_expr) for th, _, _ in results))
    print(f"  {'Expression':<{width}} {'Actual':>12}   {'Status':>6}", file=file)
    print(f"  {'-' * width} {'-' * 12}   {'-' * 6}", file=file)
    for th, actual, passed in results:
        status = "PASS" if passed else "FAIL"
        actual_str = format_threshold_actual(th.metric, actual)
        print(f"  {th.raw_expr:<{width}} {actual_str:>12}   {status:>6}", file=file)

    for note in threshold_sample_notes(
        ((th.metric, th.step, actual, passed) for th, actual, passed in results), known_steps
    ):
        print(f"  Note: {note}.", file=file)

    all_passed = all(passed for _, _, passed in results)
    summary = "ALL PASSED" if all_passed else "SOME FAILED"
    print(f"\n  Thresholds: {summary}", file=file)


def print_percentiles(latencies: list[float], file: TextIO = sys.stdout) -> None:
    """Print latency percentiles table."""
    pairs = compute_percentiles(latencies)
    if not pairs:
        return
    print("  Latency Percentiles:", file=file)
    for p, val in pairs:
        print(f"    p{p:<6} {format_duration(val):>12}", file=file)


def _bucket_timeline(timeline: list[tuple[float, int]], bucket_size: int) -> dict[int, int]:
    """Bucket an rps_timeline into ``{bucket_index: summed_count}``.

    Timestamps are bucketed relative to the timeline's own earliest entry, not
    an external clock. ``merge_stats`` already rebases each worker's timeline
    onto a ``[0, duration)`` axis (see ``normalize_timeline``), so subtracting a
    monotonic ``start_time`` again would push every bucket index far negative —
    which empties the console timeline and produces negative HTML x-axis labels.
    """
    buckets: dict[int, int] = defaultdict(int)
    if not timeline:
        return buckets
    origin = min(ts for ts, _ in timeline)
    for ts, count in timeline:
        buckets[int((ts - origin) / bucket_size)] += count
    return buckets


def _bucket_per_second(per_second: "Sequence[int]", bucket_size: int) -> dict[int, int]:
    """Sum ``rps_per_second`` into ``{bucket_index: summed_count}``.

    Index *i* of *per_second* is whole second *i* since the run start, so bucket
    *b* holds seconds ``[b * bucket_size, (b + 1) * bucket_size)``.
    """
    buckets: dict[int, int] = defaultdict(int)
    for second, count in enumerate(per_second):
        buckets[second // bucket_size] += count
    return buckets


def _timeline_buckets(
    rps_per_second: "Sequence[int] | None",
    timeline: list[tuple[float, int]],
    bucket_size: int,
) -> dict[int, int]:
    """Bucket the per-second counts, or the interval timeline when they are absent.

    The fallback covers results with no ``rps_per_second`` (a distributed run
    with a node that predates it) and callers that only have a timeline.
    """
    if rps_per_second:
        return _bucket_per_second(rps_per_second, bucket_size)
    return _bucket_timeline(timeline, bucket_size)


def _bucket_span(index: int, bucket_size: float, duration: float) -> float:
    """Real time covered by one timeline bucket.

    The final bucket is usually partial, so dividing by the whole bucket_size
    would understate its throughput. But workers flush their last interval
    after the stop signal, so that bucket's timestamp routinely lands at or
    past duration and the remaining span comes out zero or negative. Falling
    back to the full bucket is the only sane reading of it -- the samples did
    happen, and one bucket's width is the closest thing to a real span.

    Clamping to a tiny epsilon instead, which the HTML report used to do, turns
    the same bucket into count/1e-9: a five-billion-req/s bar that rescales the
    y-axis and flattens the entire timeline into the baseline.
    """
    span = bucket_size
    if duration > 0:
        span = min(bucket_size, duration - index * bucket_size)
    return span if span > 0 else bucket_size


def print_rps_timeline(
    timeline: list[tuple[float, int]],
    start: float,
    duration: float,
    file: TextIO = sys.stdout,
    rps_per_second: "Sequence[int] | None" = None,
) -> None:
    """Print requests-per-second timeline.

    With *rps_per_second* (completed requests per whole second from run start)
    the buckets are sums of it. Without it, falls back to bucketing *timeline*
    via :func:`_bucket_timeline`, which stamps each worker interval at its start.
    ``start`` is accepted for backward compatibility.
    """
    if not timeline and not rps_per_second:
        return
    usable = math.isfinite(duration) and duration > 0
    bucket_size = max(1, int(duration / 20)) if math.isfinite(duration) else 1
    # A non-empty series always yields at least one bucket.
    buckets = _timeline_buckets(rps_per_second, timeline, bucket_size)
    # The row count must not depend on the data alone: fold everything past the
    # run's end (plus the one bucket a worker flushes just after the stop
    # signal) into the last row. Without a usable duration, cap at 40 rows.
    limit = max(1, math.ceil(duration / bucket_size)) if usable else 40
    last = min(max(buckets), limit)
    for i in [i for i in buckets if i > last]:
        buckets[last] = buckets.get(last, 0) + buckets.pop(i)

    def _span(i: int) -> float:
        return _bucket_span(i, bucket_size, duration)

    max_rps = max(count / _span(i) for i, count in buckets.items())
    bar_max = 40
    print(f"  Requests/sec Timeline ({bucket_size}s buckets):", file=file)
    for i in range(last + 1):
        rps = buckets.get(i, 0) / _span(i)
        bar_len = int(rps / max_rps * bar_max) if max_rps else 0
        bar = "#" * bar_len
        t_start = i * bucket_size
        print(f"    {t_start:>4}s | {bar:<{bar_max}} | {rps:>8.1f} req/s", file=file)


def step_block(samples: Sequence[float], errors: int, attempts: int, duration: float) -> dict:
    """One step's ``step_stats`` block, the single place its numbers are made.

    *attempts* is every try at the step, successful or not, and is what ``count``,
    ``requests_per_sec`` and ``error_rate`` are taken over: an HTTP error has a
    latency sample and a WebSocket or header-injection failure has none, so
    neither the sample count nor ``samples + errors`` is the number of attempts.

    Latency fields come from the finite samples only and are left out when there
    are none (the step then reports "not measured" for a latency rule, not 0).
    Every percentile the vocabulary knows is written, with p99.9 and p99.99 only
    when the sample count resolves them. Keep full precision for both live
    and saved thresholds. Round only when displaying the metrics.
    """
    block: dict = {
        "count": attempts,
        "errors": errors,
        "requests_per_sec": attempts / duration if duration > 0 else 0.0,
        "error_rate": errors * 100 / attempts if attempts > 0 else 0.0,
    }
    summary = LatencySummary(samples)
    if not summary.count:
        return block
    pct_map = summary.percentiles
    block["min"] = summary.min
    block["max"] = summary.max
    block["mean"] = summary.mean
    block["median"] = pct_map[50]
    for pct, value in pct_map.items():
        block[f"p{pct:g}"] = value
    if summary.count > 1:
        block["stdev"] = summary.stdev
    return block


def build_step_stats(stats: WorkerStats, duration: float) -> dict:
    """Summarize each scenario step on its own.

    A scenario's aggregate p95 blends every step together: if login is 40ms and
    checkout is 2s, the headline number describes neither. Every step with at
    least one attempt gets a block, including one whose attempts all failed
    before a response (it has no latency fields). Attempts come from
    ``step_requests``; a worker that predates it supplies none, and that step
    falls back to its larger of sample and error count.
    """
    names = list(dict.fromkeys([*stats.step_requests, *stats.step_latencies, *stats.step_errors]))
    step_stats: dict[str, dict] = {}
    for step_name in names:
        samples = stats.step_latencies.get(step_name) or []
        errors = int(stats.step_errors.get(step_name, 0))
        attempts = max(int(stats.step_requests.get(step_name, 0)), _seen(samples), errors)
        if attempts <= 0:
            continue
        step_stats[step_name] = step_block(samples, errors, attempts, duration)
    return step_stats


def _step_latency_cell(block: dict, key: str) -> str:
    """A step block's latency field formatted, or ``-`` for a step with no samples."""
    value = block.get(key)
    return format_duration(value) if isinstance(value, (int, float)) else "-"


def print_step_table(step_stats: dict, file: TextIO = sys.stdout) -> None:
    """Print the per-step table used by scenario runs."""
    if not step_stats:
        return
    # Names come from scenario files and workers: escape them before measuring.
    rows = [(safe_text(name), block) for name, block in step_stats.items()]
    name_width = max(len("Step"), max(len(name) for name, _ in rows))
    header = (
        f"    {'Step'.ljust(name_width)}  {'Count':>8}  {'Errors':>7}  "
        f"{'Req/s':>9}  {'p50':>10}  {'p95':>10}  {'p99':>10}  {'Max':>10}"
    )
    print(header, file=file)
    print(
        f"    {'-' * name_width}  {'-' * 8}  {'-' * 7}  {'-' * 9}  " + "  ".join(["-" * 10] * 4),
        file=file,
    )
    for name, block in rows:
        print(
            f"    {name.ljust(name_width)}  {block['count']:>8,}  {block['errors']:>7,}  "
            f"{block['requests_per_sec']:>9,.1f}  "
            f"{_step_latency_cell(block, 'p50'):>10}  "
            f"{_step_latency_cell(block, 'p95'):>10}  "
            f"{_step_latency_cell(block, 'p99'):>10}  "
            f"{_step_latency_cell(block, 'max'):>10}",
            file=file,
        )


def started_at_now() -> str:
    """The current local time as ISO-8601 with a UTC offset, to the second.

    Captured next to the monotonic ``start_time`` when a run starts, so a result
    file can be tied to a build or an incident window.
    """
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _pywrkr_version() -> str:
    """The installed pywrkr version (imported lazily: the package imports this module)."""
    from pywrkr import __version__

    return __version__


def _url_host(url: str) -> str | None:
    """The ``host[:port]`` of *url* as written, without userinfo; ``None`` if absent.

    Shared by the single-run and ``--autofind`` writers so ``compare`` and
    ``summary`` read the same ``url_host`` from both.
    """
    return urlparse(url).netloc.rpartition("@")[2] or None


def _config_snapshot(config: BenchmarkConfig, connections: int) -> dict:
    """Capture the load shape a run was asked for.

    Only the fields that make two runs comparable — comparing a 10-user run to a
    1000-user baseline is arithmetically fine and completely meaningless. The
    host is recorded but not the full URL, so query-string noise does not make
    every run look incomparable.
    """
    if config.users is not None:
        mode = "users"
    elif config.num_requests is not None:
        mode = "requests"
    else:
        mode = "duration"
    if config.scenario is not None:
        mode = f"scenario:{mode}"
    # With -u, "connections" is the number of users, so -c has its own key. Files
    # from before it lack the key, and a comparison skips what a file lacks.
    pool = {} if config.users is None else {"pool_size": config.connections}
    # Pauses exist between a virtual user's requests and between scenario steps. A
    # scenario's own think_time wins over the option.
    think_time = jitter = None
    if config.users is not None or config.scenario is not None:
        think_time, jitter = config.think_time, config.think_time_jitter
        if config.scenario is not None and config.scenario.think_time is not None:
            think_time = config.scenario.think_time
    profile = config.traffic_profile
    ws = config.websocket
    return {
        "mode": mode,
        "connections": connections,
        "users": config.users,
        **pool,
        "duration": config.duration,
        # The floor the run was gated on, so a stored result says why it failed.
        "fail_on_rate": getattr(config, "fail_on_rate", None),
        "num_requests": config.num_requests,
        "rate": config.rate,
        "rate_ramp": config.rate_ramp,
        "traffic_profile": None if profile is None else profile.describe(),
        # None: this kind of run has no such setting.
        "ramp_up": None if config.users is None else config.ramp_up,
        "think_time": think_time,
        "think_time_jitter": jitter,
        "message_interval": ws.message_interval if ws is not None and ws.messages else None,
        "http2": bool(config.http2),
        "url_host": _url_host(config.url),
        # The full target, redacted like every other report sink (no userinfo,
        # no query string). Unlike url_host it tells two endpoints of one host apart.
        "url": loggable_url(config.url, keep_query_names=True),
        # Load shape. `compare --strict-config` checks these so a baseline taken
        # with different keep-alive or timeout settings is flagged.
        "keep_alive": bool(config.keepalive),
        # Recorded as given; it has no effect on the load and is not compared.
        "threads": None
        if config.users is not None or config.websocket is not None
        else config.threads,
        "timeout_sec": config.timeout_sec,
        # Whether bodies were read. Two runs that differ here are not measuring
        # the same thing -- total_bytes counts only what was read, and the
        # latency of a released response excludes receiving it -- so `compare`
        # warns rather than reporting a spectacular transfer-rate change.
        "read_body": config.read_body,
    }


def threshold_json(th: "Threshold", actual: "float | None", passed: bool) -> dict:
    """One threshold verdict as recorded in ``--json`` (base units, no URLs)."""
    entry: dict = {"expression": th.raw_expr, "metric": th.metric}
    if th.step is not None:
        entry["step"] = th.step
    entry["operator"] = th.operator
    entry["value"] = th.value
    measured = actual is not None and math.isfinite(actual)
    entry["actual"] = actual if measured else None
    # An unmeasured metric fails, whatever the caller passed.
    entry["passed"] = passed and measured
    return entry


def build_results_dict(
    stats: WorkerStats,
    duration: float,
    connections: int,
    config: BenchmarkConfig | None = None,
    rate_limiter: RateLimiter | None = None,
    started_at: str | None = None,
    export_errors: "Sequence[Mapping[str, str]] | None" = None,
    interrupted: bool = False,
    threshold_results: "Sequence[tuple[Threshold, float | None, bool]] | None" = None,
    include_thresholds: bool = False,
    measured: RunStatistics | None = None,
) -> dict:
    """Build a structured results dict for JSON/HTML/programmatic use.

    *started_at* is the ISO-8601 run start (see :func:`started_at_now`); ``None``
    leaves the key out. New keys are additive and ``schema_version`` stays 1.

    ``export_errors`` is always present: ``[]`` when every configured export
    succeeded or none was configured, else one ``{"exporter", "endpoint",
    "error"}`` entry per failed export (endpoint redacted).

    ``interrupted`` is always present: ``True`` when SIGINT/SIGTERM cut the run
    short, so a consumer can tell a truncated run from a completed short one. A
    run that simply reached its ``-d`` deadline is not interrupted.

    ``measured`` holds statistics of the run that the caller already has.
    """
    if measured is None:
        measured = RunStatistics(stats, duration)
    rps = stats.total_requests / duration if duration > 0 else 0
    successful = max(stats.total_requests - stats.errors, 0)
    transfer_rate = stats.total_bytes / duration if duration > 0 else 0
    result: dict = {
        # Lets `pywrkr compare` reject files it cannot read. Files written before
        # this key existed have the same shape and are read as version 1.
        "schema_version": SCHEMA_VERSION,
        "pywrkr_version": _pywrkr_version(),
        "duration_sec": round(duration, 3),
        "connections": connections,
        "total_requests": stats.total_requests,
        "total_errors": stats.errors,
        "successful_requests": successful,
        "requests_per_sec": rps,
        "successful_requests_per_sec": successful / duration if duration > 0 else 0.0,
        "transfer_per_sec_bytes": round(transfer_rate, 2),
        "total_bytes": stats.total_bytes,
        # Which Content-Encoding the client decoded before counting, so a reader
        # can tell that total_bytes is the decoded size rather than the bytes
        # that crossed the wire. Empty for an uncompressed run (#450).
        "content_encodings": dict(stats.content_encodings),
        # Compressed body bytes (headers excluded) summed from Content-Length, and
        # how many responses that covers: a chunked response has no declared
        # length. The report prints the coverage instead of implying the sum is
        # every request (#450).
        "total_wire_bytes": stats.total_wire_bytes,
        "wire_bytes_responses": stats.wire_bytes_responses,
        # Responses from a distributed worker that does not report encodings:
        # unknown, not uncompressed.
        "encoding_unknown_responses": stats.encoding_unknown_responses,
        "content_length_errors": stats.content_length_errors,
        # Redirects to another origin, followed without the caller's headers
        # (#536). Always present; 0 without --follow-redirects.
        "redirect_headers_withheld": stats.redirect_headers_withheld,
        # Scenario correlation counters (always present so CI consumers can rely
        # on the key; 0 for non-scenario runs).
        "extract_failures": stats.extract_failures,
        "template_errors": stats.template_errors,
        # Connections or virtual users that died of an unexpected exception, so
        # part of the load was never sent. Always present; 0 on a healthy run.
        "crashed_workers": stats.crashed_workers,
        "status_codes": dict(stats.status_codes),
        # Negotiated protocol per response. With --http2 this is what shows a
        # server that only offered HTTP/1.1, rather than the run silently
        # claiming to be an HTTP/2 test.
        "http_versions": dict(stats.http_versions),
        "error_types": dict(stats.error_types),
        # One [seconds_from_start, requests_in_interval] pair per worker interval,
        # stamped at the interval's start (so -c N gives N entries per interval,
        # and one may cover more than a second). Kept for compatibility; use
        # rps_per_second. Always present (empty list when not collected).
        # Timestamps are rebased to a [0, duration) axis by merge_stats().
        "rps_timeline": [[round(ts, 3), count] for ts, count in stats.rps_timeline],
        # Completed requests per whole second from the run start: index i is
        # second [i, i+1), idle seconds are 0, len == ceil(configured -d). Always
        # present (empty when not collected, e.g. a distributed node too old to
        # send it).
        "rps_per_second": [int(c) for c in stats.rps_per_second],
        # Failed OTel/Prometheus exports. Always present so a CI wrapper can
        # test it without a key-exists check; see the docstring.
        "export_errors": [dict(e) for e in export_errors or ()],
        # True when a signal ended the run early; the numbers are partial.
        "interrupted": bool(interrupted),
    }
    if started_at is not None:
        result["started_at"] = started_at
    if config is not None:
        # Snapshot of what was asked for, so `pywrkr compare` can tell whether
        # two runs are even comparable.
        result["config"] = _config_snapshot(config, connections)
    if config is not None and config.tags:
        result["tags"] = dict(config.tags)
    if config is not None and config.rate is not None:
        result["target_rps"] = config.rate
        if config.rate_ramp is not None:
            result["ramp_target_rps"] = config.rate_ramp
        if config.traffic_profile is not None:
            result["traffic_profile"] = config.traffic_profile.describe()
        if rate_limiter is not None:
            result["rate_limit_waits"] = rate_limiter.waits
        # What was delivered against what the limiter intended, measured over the
        # send window. A quiet shortfall is the one thing a --rate run must not
        # report as a plain success: the load that was never sent is the
        # measurement (#451).
        verdict = rate_verdict(
            config,
            stats.total_requests,
            duration,
            interrupted=bool(result.get("interrupted", False)),
            send_span=stats.rate_span,
        )
        if verdict is not None:
            result["rate_achieved"] = round(verdict.achieved_rps, 2)
            result["rate_shortfall_pct"] = round(verdict.shortfall_pct, 1)
            result["rate_verdict"] = {
                "window_sec": round(verdict.window_sec, 3),
                "target_rps": round(verdict.target_rps, 2),
                "achieved_rps": round(verdict.achieved_rps, 2),
                "shortfall_pct": round(verdict.shortfall_pct, 1),
                "tolerance_pct": round(verdict.tolerance_pct, 1),
                "passed": verdict.passed,
                "fail_on_rate": verdict.fail_on_rate,
                "floor_failed": verdict.floor_failed,
            }
    if (
        threshold_results is None
        and include_thresholds
        and config is not None
        and config.thresholds
    ):
        threshold_results = evaluate_thresholds(config.thresholds, stats, duration, measured)
    if threshold_results is not None and (config is None or config.thresholds):
        result["thresholds"] = [
            threshold_json(th, actual, ok) for th, actual, ok in threshold_results
        ]
    if stats.ws is not None:
        result["websocket"] = ws_results_section(stats.ws, duration)
    summary = measured.latency
    if summary.count:
        result["latency"] = {
            "min": summary.min,
            "max": summary.max,
            "mean": summary.mean,
            # The nearest-rank p50, so latency.median and percentiles.p50 agree
            # (the ab-style table and print_percentiles also use nearest-rank).
            "median": summary.percentiles[50],
            "stdev": summary.stdev,
        }
        result["percentiles"] = {f"p{p}": v for p, v in summary.percentiles.items()}
    # Per-step latency stats for scenario mode
    step_stats = measured.steps
    if step_stats:
        # Kept under the existing "step_stats" key rather than renamed, so JSON
        # consumers written against earlier releases keep working; the block
        # gained errors, error_rate and percentiles.
        result["step_stats"] = step_stats
    # Latency breakdown
    if stats.breakdowns:
        agg = measured.breakdown
        bd_json: dict = {}
        # Omitted entirely when the backend cannot observe connection reuse,
        # rather than reported as zero.
        for key in ("new_connections", "reused_connections"):
            if key in agg:
                bd_json[key] = agg[key]
        for phase in ("dns", "connect", "tls", "ttfb", "transfer", "total"):
            if phase in agg:
                bd_json[phase] = {k: round(v, 6) for k, v in agg[phase].items()}
        result["latency_breakdown"] = bd_json
    return result


class OutputWriteError(OSError):
    """An output file (``--json``, ``--csv``, ``--html-report``) could not be written.

    Raised by the public runners (``run_multi_url``, ``run_autofind``) in place of
    a bare ``OSError``. Their return types stay as they are, so the work that was
    done rides along in :attr:`result` for the caller to gate on.
    """

    def __init__(self, message: str, result: object = None) -> None:
        super().__init__(message)
        self.result = result


def output_write_message(kind: str, path: str, exc: OSError) -> str:
    """The one-line text for a failed output write, without the ``Error: `` prefix."""
    return f"cannot write {kind} to {path}: {exc.strerror or exc}"


#: Failed (kind, path) pairs already reported in the current multi-run, or None.
#: ``run_multi_url`` sets it so a path that several endpoints share is reported
#: once. ``--html-report`` and ``-e`` get one numbered path per endpoint there, so
#: the shared case is a directory given to them, which is kept unnumbered.
_reported_write_failures: contextvars.ContextVar[set[tuple[str, str]] | None] = (
    contextvars.ContextVar("pywrkr_reported_write_failures", default=None)
)


def write_output(kind: str, path: str, fn: Callable[[], object]) -> bool:
    """Run the write *fn*; on an ``OSError`` print a one-line error and return False.

    Only ``OSError`` is caught. A ``ValueError`` from ``allow_nan=False`` or a
    ``UnicodeEncodeError`` is a bug in what we built, not a property of the
    path, and must stay loud.
    """
    try:
        fn()
    except OSError as exc:
        seen = _reported_write_failures.get()
        if seen is None or (kind, path) not in seen:
            print(f"Error: {output_write_message(kind, path, exc)}", file=sys.stderr)
        if seen is not None:
            seen.add((kind, path))
        return False
    return True


def write_csv_output(path: str, stats: WorkerStats, measured: RunStatistics | None = None) -> None:
    """Write ab-style CSV with percentile served times.

    Non-finite samples are dropped here too: writing ``inf`` into a CSV of
    millisecond timings produces a column no spreadsheet or plotting tool
    reads back as a number.
    """
    summary = measured.latency if measured is not None else LatencySummary(stats.latencies)
    if not summary.count:
        return
    sorted_lat = list(summary.finite)
    # The 100% row is the slowest request, which may not be in the sample.
    sorted_lat[-1] = summary.max
    n = len(sorted_lat)
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["Percentage", "Time (ms)"])
        for pct in range(1, 101):
            writer.writerow([pct, round(sorted_lat[_nearest_rank_idx(pct, n)] * 1000, 3)])


def write_json_output(path: str, results: dict) -> None:
    """Write benchmark results as JSON to a file.

    Uses ``allow_nan=False`` so a non-finite float (inf/NaN) fails loudly with
    a ``ValueError`` instead of silently writing the non-standard
    ``Infinity``/``NaN`` tokens that strict JSON parsers reject.
    """
    with open(path, "w") as f:
        json.dump(results, f, indent=2, allow_nan=False)


def generate_html_report(
    stats: WorkerStats,
    duration: float,
    connections: int,
    export_errors: "Sequence[Mapping[str, str]] | None" = None,
    interrupted: bool = False,
    measured: RunStatistics | None = None,
) -> str:
    """Generate an ab-style HTML table report.

    Everything interpolated here is escaped. Plenty of it comes from the far
    end of the wire rather than from us: error_types keys carry server reason
    phrases, and scenario data reaches the same table through step names,
    tags and the host. A target that returns a reason phrase containing markup
    would otherwise have it rendered when someone opens the report.

    The Gatling report was hardened in #109; this one was left as it was, so
    the two disagreed about whether report data is trusted.
    """
    results = build_results_dict(
        stats,
        duration,
        connections,
        export_errors=export_errors,
        interrupted=interrupted,
        measured=measured,
    )

    def cell(value: object) -> str:
        if isinstance(value, float):
            value = round(value, 6)  # the JSON file has the full precision
        # Nested dicts used to render as a Python repr, which is unreadable
        # and, unescaped, just as injectable.
        text = json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else str(value)
        return _html_escape(text)

    rows = []
    for key, val in results.items():
        if isinstance(val, dict):
            for k2, v2 in val.items():
                rows.append(f"<tr><td>{cell(key)}.{cell(k2)}</td><td>{cell(v2)}</td></tr>")
        else:
            rows.append(f"<tr><td>{cell(key)}</td><td>{cell(val)}</td></tr>")
    return (
        "<html><head><title>pywrkr benchmark results</title></head><body>\n"
        "<h1>pywrkr Benchmark Results</h1>\n"
        "<table border='1' cellpadding='4'>\n"
        "<tr><th>Metric</th><th>Value</th></tr>\n" + "\n".join(rows) + "\n</table></body></html>"
    )


def generate_gatling_html_report(
    stats: WorkerStats,
    duration: float,
    connections: int,
    config: BenchmarkConfig | None = None,
    rate_limiter: RateLimiter | None = None,
    start_time: float = 0.0,
    started_at: str | None = None,
    export_errors: "Sequence[Mapping[str, str]] | None" = None,
    interrupted: bool = False,
    threshold_results: "Sequence[tuple[Threshold, float | None, bool]] | None" = None,
    measured: RunStatistics | None = None,
) -> str:
    """Generate a Gatling-style interactive HTML report with charts.

    Produces a fully self-contained HTML file: the charts are inline SVG
    (see :mod:`pywrkr.svg_charts`), so the report needs no network access,
    script or external asset and renders offline. It contains:
    - Summary indicators (requests, errors, RPS, mean/p95/p99 latency)
    - A run details block (version, mode, load shape, success rate, latency
      statistics, HTTP versions, tags, rate and correlation counters)
    - A banner when every request failed, and a warning per failed metrics export
    - An SLO Thresholds card (expression, actual, PASS/FAIL) when thresholds
      were configured; *threshold_results* are the gate's verdicts, and when
      left out ``config.thresholds`` is evaluated as the JSON writer does
    - Response time distribution histogram
    - Response time percentiles chart
    - Requests per second timeline
    - Status code breakdown (donut chart)
    - Latency breakdown by phase (if available)
    """
    if measured is None:
        measured = RunStatistics(stats, duration)
    results = build_results_dict(
        stats,
        duration,
        connections,
        config,
        rate_limiter,
        export_errors=export_errors,
        interrupted=interrupted,
        threshold_results=threshold_results,
        include_thresholds=True,
        measured=measured,
    )
    latency = results.get("latency", {})
    percentiles = results.get("percentiles", {})
    status_codes = results.get("status_codes", {})
    error_types = results.get("error_types", {})

    # -- Histogram buckets --
    hist_labels: list[str] = []
    hist_ranges: list[str] = []
    hist_counts: list[int] = []
    hist_colors: list[str] = []
    summary = measured.latency
    # About 20 bars.
    histogram = latency_histogram(summary, min(30, max(10, len(summary.finite) // 50)))
    if histogram is not None:
        lo, step, hist_counts = histogram
        p50 = percentiles.get("p50", 0)
        p95 = percentiles.get("p95", 0)
        # A single value has no width: three significant digits.
        decimals = _step_decimals((step or lo / 10) * 1000)
        for i in range(len(hist_counts)):
            # Color by latency: green < p50, yellow < p95, red >= p95. A single
            # bar (every latency the same, step 0) is green.
            edge_s = lo + i * step
            hist_labels.append(f"{edge_s * 1000:.{decimals}f}")
            hist_ranges.append(
                f"{format_duration(edge_s, step)} - {format_duration(edge_s + step, step)}"
                if step
                else format_duration(edge_s)
            )
            if step == 0 or edge_s < p50:
                hist_colors.append(COLOR_GREEN)
            elif edge_s < p95:
                hist_colors.append(COLOR_YELLOW)
            else:
                hist_colors.append(COLOR_RED)

    # -- Percentile curve --
    pct_labels = [k for k in _PERCENTILE_KEYS if k in percentiles]
    pct_values = [round(percentiles[p] * 1000, 2) for p in pct_labels]

    # -- RPS timeline --
    rps_labels: list[str] = []
    rps_values: list[float] = []
    if stats.rps_per_second or stats.rps_timeline:
        bucket_size = max(1, int(duration / 40))
        time_buckets = _timeline_buckets(stats.rps_per_second, stats.rps_timeline, bucket_size)
        for b in sorted(time_buckets.keys()):
            # Same span rule as the console timeline, from the same helper,
            # so the two cannot disagree about the final bucket again.
            span = _bucket_span(b, bucket_size, duration)
            rps_labels.append(f"{b * bucket_size}s")
            rps_values.append(round(time_buckets[b] / span, 1))

    # -- Status code pie --
    codes = sorted(int(c) for c in status_codes)
    sc_values = [status_codes[c] for c in codes]
    sc_colors = []
    for code in codes:
        if 200 <= code < 300:
            sc_colors.append(STATUS_COLOR_2XX)
        elif 300 <= code < 400:
            sc_colors.append(STATUS_COLOR_3XX)
        elif 400 <= code < 500:
            sc_colors.append(STATUS_COLOR_4XX)
        else:
            sc_colors.append(STATUS_COLOR_5XX)
    sc_labels = [status_code_name(c) for c in codes]
    unanswered = _status_total(stats) - sum(sc_values)
    if unanswered > 0:
        sc_labels.append("no response")
        sc_values.append(unanswered)
        sc_colors.append(STATUS_COLOR_NONE)

    # -- Latency breakdown --
    # The unrounded aggregate, the one the terminal prints from; the results
    # dict rounds to six places, which can change a value's unit.
    bd_agg = measured.breakdown

    # -- Error rate --
    error_rate = error_percentage(stats.errors, stats.total_requests)

    # -- Mode description (the same text the terminal prints) --
    mode = describe_run_mode(config) if config else "Duration mode"

    url = loggable_url(config.url, keep_query_names=True) if config else "N/A"
    method = config.method if config else "GET"
    # The run start (with its UTC offset) when known; the report time otherwise.
    timestamp = started_at or datetime.now().astimezone().isoformat(timespec="seconds")

    # A run where nothing succeeded has no latency worth showing: the samples
    # are failures (refused connections, error responses), not service times.
    all_failed = all_requests_failed(stats)

    # Inline SVG charts; each point carries a <title> tooltip.
    hist_svg = bar_chart(
        [] if all_failed else hist_labels,
        [] if all_failed else [float(c) for c in hist_counts],
        [] if all_failed else hist_colors,
        x_title="Response Time (ms)",
        y_title=(
            f"Count (estimated from {len(summary.finite):,} samples)"
            if summary.sampled
            else "Count"
        ),
        unit=" requests",
        tooltip_labels=hist_ranges,
        empty_text=(
            "Every request failed, so there is no response-time distribution."
            if all_failed
            else "No data"
        ),
    )
    pct_svg = line_chart(
        [] if all_failed else pct_labels,
        [] if all_failed else pct_values,
        "#e94560",
        "rgba(233,69,96,0.15)",
        y_title="Response Time (ms)",
        unit=" ms",
        point_radius=5,
        empty_text=(
            "Every request failed, so there are no response-time percentiles."
            if all_failed
            else "No data"
        ),
    )
    rps_svg = line_chart(
        rps_labels,
        rps_values,
        "#4caf50",
        "rgba(76,175,80,0.12)",
        x_title="Time",
        y_title="Requests/sec",
        unit=" req/s",
        point_radius=2,
        width=1200,
        height=320,
        max_labels=20,
    )
    sc_svg = donut_chart(sc_labels, [float(v) for v in sc_values], sc_colors)
    # Pre-compute conditional CSS classes and display values
    errors_class = "red" if stats.errors else "green"
    p95_class = "yellow" if percentiles.get("p95", 0) > 1 else ""
    p99_class = "red" if percentiles.get("p99", 0) > 2 else ""

    # Pre-render error table HTML
    error_table_html = ""
    if error_types:
        rows = "".join(
            f"<tr><td>{_html_escape(e)}</td><td>{c:,}</td></tr>"
            for e, c in sorted(error_types.items(), key=lambda x: -x[1])
        )
        error_table_html = (
            '<div class="chart-card full" style="margin-bottom:28px">\n'
            "  <h3>Error Details</h3>\n"
            '  <table class="errors-table">\n'
            "    <tr><th>Error</th><th>Count</th></tr>\n"
            f"    {rows}\n"
            "  </table>\n"
            "</div>"
        )

    # Per-step table, for scenario runs. Prepended to the error table so the
    # report leads with which step is slow or failing.
    step_stats = results.get("step_stats") or {}
    if step_stats:
        step_rows = "".join(
            "<tr>"
            f"<td>{_html_escape(name)}</td>"
            f"<td>{block['count']:,}</td>"
            f"<td>{block['errors']:,}</td>"
            f"<td>{block['requests_per_sec']:,.1f}</td>"
            f"<td>{_step_latency_cell(block, 'p50')}</td>"
            f"<td>{_step_latency_cell(block, 'p95')}</td>"
            f"<td>{_step_latency_cell(block, 'p99')}</td>"
            f"<td>{_step_latency_cell(block, 'max')}</td>"
            "</tr>"
            for name, block in step_stats.items()
        )
        error_table_html = (
            '<div class="chart-card full" style="margin-bottom:28px">\n'
            "  <h3>Per-Step Breakdown</h3>\n"
            '  <table class="errors-table">\n'
            "    <tr><th>Step</th><th>Count</th><th>Errors</th><th>Req/s</th>"
            "<th>p50</th><th>p95</th><th>p99</th><th>Max</th></tr>\n"
            f"    {step_rows}\n"
            "  </table>\n"
            "</div>"
        ) + error_table_html

    # WebSocket panel, prepended so the report leads with the metrics that
    # describe the run rather than with HTTP-shaped ones that barely apply.
    websocket = results.get("websocket")
    if websocket:
        error_table_html = _websocket_html_table(websocket) + error_table_html

    mean_latency = "n/a" if all_failed else format_duration(latency.get("mean", 0))
    p95_latency = "n/a" if all_failed else format_duration(percentiles.get("p95", 0))
    p99_latency = "n/a" if all_failed else format_duration(percentiles.get("p99", 0))
    if all_failed:
        p95_class = p99_class = ""

    # Every interpolated string goes through _html_escape, including the ones
    # that are only numbers today, so a later change cannot open a hole.
    esc = _html_escape
    context = {
        "title": esc(url),
        "method": esc(method),
        "url_display": esc(url),
        "mode": esc(mode),
        "connections": esc(str(connections)),
        "timestamp": esc(timestamp),
        "total_requests": esc(f"{stats.total_requests:,}"),
        "duration_display": esc(f"{duration:.1f}"),
        "rps_display": esc(f"{results.get('requests_per_sec', 0):,.1f}"),
        "errors_display": esc(f"{stats.errors:,} ({error_rate:.1f}%)"),
        "errors_class": errors_class,
        "mean_latency": esc(mean_latency),
        "p95_latency": esc(p95_latency),
        "p95_class": p95_class,
        "p99_latency": esc(p99_latency),
        "p99_class": p99_class,
        "transfer_rate": esc(format_bytes(results.get("transfer_per_sec_bytes", 0))),
        "banner_html": _banner_html(
            stats, results.get("export_errors", []), bool(results.get("interrupted"))
        ),
        "run_details_html": _run_details_html(
            stats, results, config, connections, all_failed, summary.count > 1
        ),
        "thresholds_html": _thresholds_html(
            results.get("thresholds") or [],
            stats.step_requests.keys() | stats.step_latencies.keys(),
        ),
        "hist_svg": hist_svg,
        "pct_svg": pct_svg,
        "rps_svg": rps_svg,
        "sc_svg": sc_svg,
        "breakdown_html": _breakdown_html(bd_agg, config.url if config else ""),
        "error_table_html": error_table_html,
    }

    template = _load_template("gatling_report.html")
    return template.safe_substitute(context)


def _banner_html(
    stats: WorkerStats,
    export_errors: "Sequence[Mapping[str, str]]",
    interrupted: bool = False,
) -> str:
    """The interrupted and all-failed banners, and one warning row per failed export."""
    parts: list[str] = []
    if interrupted:
        parts.append('<div class="banner red">Interrupted: partial results.</div>')
    if all_requests_failed(stats):
        text = _html_escape(f"All {stats.total_requests:,} requests failed.")
        parts.append(f'<div class="banner red">{text}</div>')
    for err in export_errors:
        text = f"{err.get('exporter', '')} {err.get('endpoint', '')}: {err.get('error', '')}"
        parts.append(
            f'<div class="banner yellow">Metrics export failed: {_html_escape(text)}</div>'
        )
    return "\n".join(parts)


def _run_details_html(
    stats: WorkerStats,
    results: dict,
    config: BenchmarkConfig | None,
    connections: int,
    all_failed: bool,
    has_spread: bool,
) -> str:
    """Render the Run details block as a ``<dl>`` (no table, no SVG).

    Values come from the same dict the JSON file is built from, and are
    formatted like the terminal summary. Optional rows are left out when they
    carry no information: zero counters, an absent rate section, the default
    ``--read-body``.
    """
    rows: list[tuple[str, str]] = [("Version", str(results.get("pywrkr_version", "")))]
    snapshot = results.get("config") or {}
    if config is not None:
        rows.append(("Mode", describe_run_mode(config)))
        if config.users:
            rows.append(("Virtual Users", str(config.users)))
        else:
            rows.append(("Connections", str(connections)))
    else:
        rows.append(("Connections", str(connections)))
    if snapshot.get("threads") is not None:
        rows.append(("Threads", str(snapshot["threads"])))
    if snapshot.get("timeout_sec") is not None:
        rows.append(("Timeout", format_duration(snapshot["timeout_sec"])))
    if config is not None and config.websocket is None:
        rows.append(("Keep-Alive", "yes" if snapshot.get("keep_alive") else "no"))
    if config is not None and not config.read_body:
        rows.append(("Read Body", "no"))
    success_rate = _format_success_rate(stats)
    if success_rate is not None:
        rows.append(("Success Rate", success_rate))
    rows.append(("Total Transfer", format_bytes(stats.total_bytes)))
    if stats.http_versions:
        rows.append(("HTTP Versions", _format_http_versions(stats.http_versions)))
    if stats.content_encodings or stats.encoding_unknown_responses:
        rows.append(("Content-Encoding", _format_content_encodings(stats)))
        rows.append(("Wire Body", _format_wire_bytes(stats)))
    for label, key in (
        ("Content-Len Errs", "content_length_errors"),
        ("Extract Failures", "extract_failures"),
        ("Template Errors", "template_errors"),
        ("Redirects Without Headers", "redirect_headers_withheld"),
    ):
        if results.get(key):
            rows.append((label, f"{results[key]:,}"))
    if "target_rps" in results:
        rows.append(("Target RPS", f"{results['target_rps']:,.2f}"))
        if "rate_achieved" in results:
            rows.append(("Actual RPS", f"{results['rate_achieved']:,.2f}"))
        if "ramp_target_rps" in results:
            rows.append(("Ramp Target RPS", f"{results['ramp_target_rps']:,.2f}"))
        if "traffic_profile" in results:
            rows.append(("Traffic Profile", str(results["traffic_profile"])))
        if "rate_limit_waits" in results:
            rows.append(("Rate Limit Waits", f"{results['rate_limit_waits']:,}"))
    lat = results.get("latency")
    if lat:
        for label, key in (("Min", "min"), ("Max", "max"), ("Mean", "mean"), ("Median", "median")):
            rows.append((f"Latency {label}", "n/a" if all_failed else format_duration(lat[key])))
        if has_spread:
            rows.append(("Latency Stdev", "n/a" if all_failed else format_duration(lat["stdev"])))
    tags = results.get("tags")
    if tags:
        rows.append(("Tags", ", ".join(f"{k}={v}" for k, v in tags.items())))
    body = "\n".join(
        f"  <div><dt>{_html_escape(label)}</dt><dd>{_html_escape(value)}</dd></div>"
        for label, value in rows
    )
    return f'<dl class="run-details">\n{body}\n</dl>'


def _number(value: object) -> "float | None":
    """*value* as a float when it is a number, else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _thresholds_html(
    verdicts: "Sequence[Mapping[str, object]]",
    known_steps: "Collection[str]",
) -> str:
    """Render the SLO Thresholds card from the ``thresholds`` block of the results.

    The verdicts are the ones the JSON file records, so the two cannot differ;
    an unmeasured or non-finite actual is already ``None`` there and reads
    ``not measured``. The actual column is the terminal's own formatting.
    Returns an empty string when no threshold was evaluated.
    """
    if not verdicts:
        return ""
    esc = _html_escape
    rows = []
    for v in verdicts:
        metric = str(v["metric"])
        actual = _number(v.get("actual"))
        passed = bool(v["passed"])
        shown = format_threshold_actual(metric, actual)
        status = (
            '<span class="status-ok">PASS</span>'
            if passed
            else '<span class="status-fail">FAIL</span>'
        )
        rows.append(
            f"<tr><td>{esc(str(v['expression']))}</td><td>{esc(shown)}</td><td>{status}</td></tr>"
        )
    notes = threshold_sample_notes(
        (
            (
                str(v["metric"]),
                None if v.get("step") is None else str(v["step"]),
                _number(v.get("actual")),
                bool(v["passed"]),
            )
            for v in verdicts
        ),
        known_steps,
    )
    note_html = "".join(f'  <p class="note">Note: {esc(n)}.</p>\n' for n in notes)
    all_passed = all(bool(v["passed"]) for v in verdicts)
    summary = "ALL PASSED" if all_passed else "SOME FAILED"
    summary_class = "status-ok" if all_passed else "status-fail"
    return (
        '<div class="chart-card full slo-card" style="margin-bottom:28px">\n'
        "  <h3>SLO Thresholds</h3>\n"
        '  <div class="table-scroll">\n'
        '  <table class="errors-table">\n'
        "    <tr><th>Expression</th><th>Actual</th><th>Status</th></tr>\n"
        f"    {''.join(rows)}\n"
        "  </table>\n"
        "  </div>\n"
        f"{note_html}"
        f'  <p class="slo-summary {summary_class}">Thresholds: {summary}</p>\n'
        "</div>"
    )


_BREAKDOWN_CHART_COLORS = {
    "dns": COLOR_BLUE,
    "connect": COLOR_GREEN,
    "tls": COLOR_PURPLE,
    "ttfb": COLOR_ORANGE,
    "transfer": COLOR_CYAN,
}
_BREAKDOWN_CHART_LABELS = {
    "dns": "DNS",
    "connect": "Connect",
    "tls": "TLS",
    "ttfb": "TTFB",
    "transfer": "Transfer",
}


def _breakdown_html(agg: dict, url: str) -> str:
    """Render the Latency Breakdown card: a chart of averages and the full table.

    Empty when no breakdown was recorded. Phases that were not measured are left
    out of the chart and read ``n/a`` in the table, as in the terminal.
    """
    if not agg:
        return ""
    esc = _html_escape
    rows = breakdown_rows(agg, include_missing=True)
    labels, values, colors = [], [], []
    for row in rows:
        if row.measured and row.phase in _BREAKDOWN_CHART_COLORS:
            labels.append(_BREAKDOWN_CHART_LABELS[row.phase])
            values.append(round(agg[row.phase]["avg"] * 1000, 2))
            colors.append(_BREAKDOWN_CHART_COLORS[row.phase])
    chart = (
        bar_chart(labels, values, colors, x_title="Time (ms)", horizontal=True, unit=" ms")
        if labels
        else ""
    )
    body = "\n    ".join(
        "<tr>"
        f"<td>{esc(r.label)}</td><td>{esc(r.avg)}</td><td>{esc(r.min)}</td>"
        f"<td>{esc(r.p50)}</td><td>{esc(r.p95)}</td><td>{esc(r.max)}</td>"
        "</tr>"
        for r in rows
    )
    if "new_connections" in agg:
        reuse = (
            f"New connections: {agg['new_connections']:,} &middot; "
            f"Reused connections: {agg['reused_connections']:,}"
        )
    else:
        reuse = f"Connection reuse: {esc(BREAKDOWN_NO_REUSE_TEXT)}"
    notes = "".join(f'  <p class="note">Note: {esc(n)}</p>\n' for n in breakdown_notes(agg, url))
    return (
        '<div class="chart-card full" id="bdCard">\n'
        "  <h3>Latency Breakdown (avg)</h3>\n"
        f"  {chart}\n"
        '  <div class="table-scroll">\n'
        '  <table class="errors-table">\n'
        "    <tr><th>Phase</th><th>Avg</th><th>Min</th><th>p50</th><th>p95</th>"
        "<th>Max</th></tr>\n"
        f"    {body}\n"
        "  </table>\n"
        "  </div>\n"
        f'  <p class="note">{reuse}</p>\n'
        f"{notes}"
        "</div>"
    )


def _websocket_html_table(section: dict) -> str:
    """Render the WebSocket metrics as a card for the HTML report."""
    connections = section.get("connections", {})
    messages = section.get("messages", {})
    close = section.get("close", {})
    rows = [
        ("Connections opened", f"{connections.get('opened', 0):,}"),
        ("Connections failed", f"{connections.get('failed', 0):,}"),
        ("Connections dropped", f"{connections.get('dropped', 0):,}"),
        ("Not answered at the end", f"{connections.get('unfinished', 0):,}"),
        ("Reconnects", f"{connections.get('reconnects', 0):,}"),
        ("Peak concurrent", f"{connections.get('peak_concurrent', 0):,}"),
        (
            "Messages sent",
            f"{messages.get('sent', 0):,} ({messages.get('sent_per_sec', 0):,.2f}/s)",
        ),
        (
            "Messages received",
            f"{messages.get('received', 0):,} ({messages.get('received_per_sec', 0):,.2f}/s)",
        ),
        ("Bytes sent", format_bytes(messages.get("bytes_sent", 0))),
        ("Bytes received", format_bytes(messages.get("bytes_received", 0))),
        ("Reply timeouts", f"{messages.get('reply_timeouts', 0):,}"),
        ("Close frames sent", f"{close.get('frames_sent', 0):,}"),
        ("Close unacknowledged", f"{close.get('unacknowledged', 0):,}"),
    ]
    for label, key in (("Handshake", "handshake"), ("Round-trip", "rtt")):
        block = section.get(key) or {}
        if not block:
            continue
        pct = block.get("percentiles", {})
        rows.append(
            (
                f"{label} latency",
                f"mean {format_duration(block.get('mean', 0))} · "
                f"p95 {format_duration(pct.get('p95', 0))} · "
                f"p99 {format_duration(pct.get('p99', 0))}",
            )
        )
    measured = _WS_LATENCY_DESCRIPTIONS.get(
        section.get("latency_metric", ""), section.get("latency_metric", "")
    )
    body = "".join(
        f"<tr><td>{_html_escape(k)}</td><td>{_html_escape(v)}</td></tr>" for k, v in rows
    )
    return (
        '<div class="chart-card full" style="margin-bottom:28px">\n'
        "  <h3>WebSocket</h3>\n"
        f"  <p>Latency charts above measure the {_html_escape(measured)}.</p>\n"
        '  <table class="errors-table">\n'
        "    <tr><th>Metric</th><th>Value</th></tr>\n"
        f"    {body}\n"
        "  </table>\n"
        "</div>"
    )


def _html_escape(s: str) -> str:
    """Escape HTML special characters."""
    from html import escape

    return escape(s)


def write_html_report(path: str, html: str) -> None:
    """Write HTML report to a file."""
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


# ---------------------------------------------------------------------------
# Shared export metric definitions
# ---------------------------------------------------------------------------


class _MetricSpec(NamedTuple):
    """Specification for an exportable benchmark metric."""

    name_suffix: str  # used for Prometheus: "pywrkr_" + name_suffix
    otel_name: str  # explicit OTel metric name
    results_key: str
    nested_key: str | None
    multiplier: float
    metric_type: str  # "counter" or "gauge"
    description: str


_EXPORT_METRICS: list[_MetricSpec] = [
    _MetricSpec(
        "requests_total",
        "pywrkr.requests.total",
        "total_requests",
        None,
        1,
        "counter",
        "Total requests",
    ),
    _MetricSpec(
        "errors_total", "pywrkr.errors.total", "total_errors", None, 1, "counter", "Total errors"
    ),
    _MetricSpec(
        "requests_per_sec",
        "pywrkr.requests_per_sec",
        "requests_per_sec",
        None,
        1,
        "gauge",
        "Requests per second",
    ),
    _MetricSpec(
        "transfer_bytes_per_sec",
        "pywrkr.transfer_bytes_per_sec",
        "transfer_per_sec_bytes",
        None,
        1,
        "gauge",
        "Transfer bytes per second",
    ),
    _MetricSpec(
        "duration_sec",
        "pywrkr.duration_sec",
        "duration_sec",
        None,
        1,
        "gauge",
        "Benchmark duration in seconds",
    ),
    # Only a streamed snapshot has these two: see Snapshot.to_results_dict.
    _MetricSpec(
        "active_users",
        "pywrkr.active_users",
        "active_users",
        None,
        1,
        "gauge",
        "Virtual users running now",
    ),
    _MetricSpec(
        "target_rate",
        "pywrkr.target_rate",
        "target_rate",
        None,
        1,
        "gauge",
        "Requests per second that --rate aims for now",
    ),
    _MetricSpec(
        "latency_p50_ms",
        "pywrkr.latency.p50",
        "percentiles",
        "p50",
        1000,
        "gauge",
        "p50 latency in ms",
    ),
    _MetricSpec(
        "latency_p95_ms",
        "pywrkr.latency.p95",
        "percentiles",
        "p95",
        1000,
        "gauge",
        "p95 latency in ms",
    ),
    _MetricSpec(
        "latency_p99_ms",
        "pywrkr.latency.p99",
        "percentiles",
        "p99",
        1000,
        "gauge",
        "p99 latency in ms",
    ),
    _MetricSpec(
        "latency_mean_ms",
        "pywrkr.latency.mean",
        "latency",
        "mean",
        1000,
        "gauge",
        "Mean latency in ms",
    ),
    _MetricSpec(
        "latency_max_ms", "pywrkr.latency.max", "latency", "max", 1000, "gauge", "Max latency in ms"
    ),
]


# Valid Prometheus label name per the text exposition format spec.
_PROM_LABEL_NAME_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _escape_prom_label_value(v: str) -> str:
    """Escape a label value per the Prometheus text exposition format.

    Backslash -> double-backslash, double-quote -> escaped quote, newline -> ``\\n``.
    Order matters: backslashes must be escaped first.
    """
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _resolve_metric_value(
    results: dict, results_key: str, nested_key: str | None, multiplier: float
) -> float | None:
    """Resolve a metric value from the results dict.

    Returns ``None`` when the underlying data is absent (the parent key is
    missing, or a nested key is missing) so callers can distinguish
    "no data collected" from a real zero and skip emitting the metric.
    """
    if nested_key is not None:
        parent = results.get(results_key)
        if not isinstance(parent, dict) or nested_key not in parent:
            return None
        val = parent[nested_key]
    else:
        if results_key not in results:
            return None
        val = results[results_key]
    return val * multiplier


#: The OTLP/HTTP path a collector serves metrics on.
OTEL_METRICS_PATH = "/v1/metrics"


def otel_metrics_endpoint(endpoint: str) -> str:
    """The OTLP/HTTP metrics endpoint for ``--otel-endpoint``.

    The exporter wants the full signal endpoint, path included. Given only a
    collector's base URL it would post to the collector's root, which answers
    404, so a URL with no path gets ``/v1/metrics`` appended. A URL that already
    has a path is used as given.

    Args:
        endpoint: A collector base URL (``http://collector:4318``) or a full
            signal endpoint (``http://collector:4318/v1/metrics``).

    Returns:
        The URL to hand to the OTLP metric exporter.

    Raises:
        ValueError: The endpoint is not an http(s) URL with a host, or does
            not parse (``http://[::1:4318``).
    """
    parsed = urlparse(endpoint)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(
            f"--otel-endpoint must be an http:// or https:// URL, got {loggable_url(endpoint)}"
        )
    if parsed.path in ("", "/"):
        return urlunparse(parsed._replace(path=OTEL_METRICS_PATH))
    return endpoint


_TOKEN = re.compile(r'(?:[^\s"<>]|<redacted>)+')
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_PATH_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./~-")
_CLOSERS = {")": "(", "]": "[", "}": "{"}
_REDACTED_MARK = "<redacted>"


def _trim_trailing(part: str) -> tuple[str, str]:
    """Split trailing punctuation off *part*: ``(body, tail)``.

    A closing bracket is trailing only when it has no opener in *part*, a quote
    only when the quotes in *part* are odd in number, and ``.,;:!?`` always.
    The characters are counted once and decremented, so the work is linear.
    """
    counts = {ch: part.count(ch) for ch in "()[]{}'`"}
    end = len(part)
    while end:
        ch = part[end - 1]
        if ch in ".,;:!?":
            pass
        elif ch in _CLOSERS and counts[ch] > counts[_CLOSERS[ch]]:
            counts[ch] -= 1
        elif ch in "'`" and counts[ch] % 2:
            counts[ch] -= 1
        else:
            break
        end -= 1
    return part[:end], part[end:]


def _query_already_redacted(query: str) -> bool:
    """True when every ``&``-part of *query* is a marker this module wrote itself.

    Accepted: ``<redacted>`` and ``name=<redacted>`` with a name that
    :func:`pywrkr.config.loggable_url` would show. Anything else, such as text
    after a marker, is untrusted and gets redacted as a whole.
    """
    suffix = "=" + _REDACTED_MARK
    for piece in query.split("&"):
        if piece == _REDACTED_MARK:
            continue
        if piece.endswith(suffix):
            name = piece[: -len(suffix)]
            if name == _REDACTED_MARK or _query_name_is_safe(name):
                continue
        return False
    return True


def _redact_one_url(url: str) -> str:
    """Redact one URL that starts at its scheme and runs to the end of its token."""
    body, tail = _trim_trailing(url)
    base, question, rest = body.partition("?")
    query, hash_mark, fragment = rest.partition("#")
    if (
        question
        and query
        and (not hash_mark or fragment == _REDACTED_MARK)
        and _query_already_redacted(query)
    ):
        return loggable_url(base) + "?" + query + hash_mark + fragment + tail
    return loggable_url(body) + tail


def _redact_token(token: str) -> str:
    """Redact the URLs, or the ``/path?query``, inside one whitespace-free token."""
    first = token.find("://")
    if first == -1:
        return _redact_path_query(token)
    # The query/fragment that ends URL restarts is the first one after the
    # first "://"; text before the first URL is checked for a bare path query.
    limit = len(token)
    for mark in "?#":
        found = token.find(mark, first)
        if found != -1 and found < limit:
            limit = found
    starts: list[int] = []
    pos = floor = 0
    while True:
        found = token.find("://", pos, limit)
        if found == -1:
            break
        start = found
        # Never walk back past the previous "://": linear on "a://a://...".
        while start > floor and token[start - 1] in _SCHEME_CHARS:
            start -= 1
        starts.append(start)
        floor = pos = found + 3
    pieces = [token[: starts[0]]]
    for begin, end in zip(starts, starts[1:] + [len(token)]):
        pieces.append(_redact_one_url(token[begin:end]))
    # Like the old second pass: a bare "/path?query" before, between or after
    # the URLs (and one whose "scheme" run swallowed query text) still goes.
    return _redact_path_query("".join(pieces))


def _redact_path_query(token: str) -> str:
    """Redact the query of a bare ``/path?query`` in *token*; other text is unchanged."""
    question = token.find("?")
    while question != -1:
        begin = question
        while begin > 0 and token[begin - 1] in _PATH_CHARS:
            begin -= 1
        for index in range(begin, question):
            if token[index] == "/" and (
                index == 0 or not (token[index - 1].isalnum() or token[index - 1] in "_:/")
            ):
                body, tail = _trim_trailing(token[index:])
                mark = body.find("?")
                if mark == -1 or mark == len(body) - 1:
                    return token
                query, hash_mark, fragment = body[mark + 1 :].partition("#")
                if (
                    query
                    and (not hash_mark or fragment == _REDACTED_MARK)
                    and _query_already_redacted(query)
                ):
                    return token
                return token[:index] + body[:mark] + "?" + _REDACTED_MARK + tail
        question = token.find("?", question + 1)
    return token


def _redact_urls(text: str) -> str:
    """Redact every URL in *text* with :func:`loggable_url`.

    Exporter errors and the OTel SDK's log lines quote the endpoint, sometimes
    rewritten (a path inserted before the query), so a plain substring
    replacement of the configured endpoint misses them. Bare ``/path?query``
    fragments, which the HTTP client logs, lose their query too. The work is
    linear in ``len(text)``: a peer-controlled string can reach this function.
    """
    if "://" not in text and "?" not in text:
        return text
    return _TOKEN.sub(lambda m: _redact_token(m.group(0)), text)


class _RedactUrlsFilter(logging.Filter):
    """Strip URL secrets from the records of a third-party exporter's logger.

    Covers the message, the formatted traceback and the stack info. When a
    traceback has to be redacted its ``exc_info`` is dropped in favour of the
    redacted ``exc_text``, so handlers that read ``exc_info`` directly see the
    redacted text only.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact *record* in place; a part that cannot be redacted is replaced.

        Each part is handled in its own step so one failure neither skips the
        others nor lets an unredacted part through. Always returns True.
        """
        try:
            message = record.getMessage()
            redacted = safe_text(_redact_urls(message))
            if redacted != message:
                record.msg, record.args = redacted, None
        except Exception:
            record.msg, record.args = "<log message could not be redacted>", ()
        try:
            if record.exc_info:
                text = record.exc_text or logging.Formatter().formatException(record.exc_info)
                redacted = _redact_urls(text)
                if redacted != text:
                    record.exc_text = redacted
                    record.exc_info = None
            elif record.exc_text:
                record.exc_text = _redact_urls(record.exc_text)
        except Exception:
            record.exc_info = None
            record.exc_text = "<traceback could not be redacted>"
        try:
            if record.stack_info:
                record.stack_info = _redact_urls(record.stack_info)
        except Exception:
            record.stack_info = None
        return True


_OTEL_LOGGER_NAME = "opentelemetry.exporter.otlp.proto.http"
_OTEL_REDACTED_LOGGERS = (
    _OTEL_LOGGER_NAME,
    "opentelemetry.sdk.metrics._internal.export",
    "opentelemetry.sdk.metrics._internal",
    "pywrkr.streaming",
    "urllib3.connectionpool",
)


def _install_handler_redaction(handlers: list[logging.Handler]) -> None:
    """Idempotently put the redaction filter on *handlers*.

    Logger-level filters miss child loggers created after the install; a
    handler's filter sees every record it emits, whichever logger made it.
    """
    for handler in handlers:
        if not any(isinstance(f, _RedactUrlsFilter) for f in handler.filters):
            handler.addFilter(_RedactUrlsFilter())


def _install_otel_log_redaction() -> None:
    """Idempotently redact URLs in the OTel exporter's and SDK's log records.

    The SDK logs ``Transient error ... url: /v1/metrics?token=...`` itself, at
    WARNING, and its metrics reader logs "Exception while exporting metrics"
    with a traceback that quotes the endpoint. A logger's filters do not apply
    to records from its children, so the filter goes on each named logger and
    on every existing child of the exporter and metrics-export loggers.
    """
    prefixes = _OTEL_REDACTED_LOGGERS[:2]
    names = list(_OTEL_REDACTED_LOGGERS) + [
        name
        for name in list(logging.root.manager.loggerDict)
        if any(name.startswith(p + ".") for p in prefixes)
    ]
    for name in names:
        target = logging.getLogger(name)
        if not any(isinstance(f, _RedactUrlsFilter) for f in target.filters):
            target.addFilter(_RedactUrlsFilter())


def _refuse_otel_redirects(exporter: object) -> list[int]:
    """Stop *exporter* following redirects (#541).

    Exporter releases up to 1.44 follow them and replay
    ``OTEL_EXPORTER_OTLP_HEADERS`` to the host the redirect names; later ones
    do not follow, but count a 3xx as delivered. Returns the list that
    receives the status of every redirect answer.

    Raises:
        RuntimeError: The exporter has no ``requests`` session to guard, so
            the export fails rather than run unguarded.
    """
    # Up to 1.44 the session is on the exporter, from 1.45 on its transport.
    session = getattr(exporter, "_session", None)
    if session is None:
        try:
            session = exporter._client._transport._session  # type: ignore[attr-defined]
        except AttributeError:
            raise RuntimeError(
                "this opentelemetry-exporter-otlp-proto-http release cannot be guarded "
                "against redirects; install a supported version (not 1.45.0)"
            ) from None
    redirects: list[int] = []
    send = session.request

    def request(method: str, url: str, **kwargs: Any) -> Any:
        kwargs["allow_redirects"] = False
        response = send(method, url, **kwargs)
        if 300 <= response.status_code < 400:
            redirects.append(response.status_code)
        return response

    session.request = request
    return redirects


def export_to_otel(
    results: dict,
    endpoint: str,
    tags: dict[str, str],
    error_sink: list[str] | None = None,
) -> bool:
    """Export benchmark metrics to an OpenTelemetry collector via OTLP/HTTP.

    *endpoint* may be the collector's base URL; see :func:`otel_metrics_endpoint`.

    Returns True when every batch was delivered, False on any error -- missing
    packages, an exception, or a batch the collector refused (a 404 from a
    wrong path, for one). The SDK's ``force_flush()`` reports success even for
    a refused batch, so the exporter's own results are what decide. A redirect
    is never followed and is a failed export, whatever the exporter says.

    When *error_sink* is given, a one-line reason is appended to it on failure.
    """
    _install_otel_log_redaction()
    if not OTEL_AVAILABLE:
        _logger.error(
            "OTel export failed: opentelemetry packages not installed. "
            "Install with: pip install pywrkr[otel]"
        )
        if error_sink is not None:
            error_sink.append("opentelemetry packages not installed (pip install pywrkr[otel])")
        return False

    signal_endpoint = endpoint
    try:
        # Inside the try: a malformed endpoint is a failed export, not an
        # exception that aborts the run's finalisation.
        signal_endpoint = otel_metrics_endpoint(endpoint)
        resource_attrs = {"service.name": "pywrkr"}
        resource_attrs.update(tags)
        resource = Resource.create(resource_attrs)
        exporter = OTLPMetricExporter(endpoint=signal_endpoint)
        redirects = _refuse_otel_redirects(exporter)

        outcomes: list[object] = []
        deliver = exporter.export

        def recording_export(*args: object, **kwargs: object) -> object:
            # The SDK's reader logs and swallows an exception from export(), so
            # record it here or a raising exporter would read as success.
            try:
                outcome = deliver(*args, **kwargs)
            except Exception:
                outcomes.append(MetricExportResult.FAILURE)
                raise
            outcomes.append(outcome)
            return outcome

        exporter.export = recording_export  # type: ignore[method-assign]

        reader = PeriodicExportingMetricReader(exporter, export_interval_millis=1000)
        provider = MeterProvider(resource=resource, metric_readers=[reader])
        meter = provider.get_meter("pywrkr")
        attributes = dict(tags)

        for spec in _EXPORT_METRICS:
            value = _resolve_metric_value(
                results, spec.results_key, spec.nested_key, spec.multiplier
            )
            if value is None:
                continue
            if spec.metric_type == "counter":
                counter = meter.create_counter(spec.otel_name, description=spec.description)
                counter.add(value, attributes=attributes)
            else:
                gauge = meter.create_up_down_counter(spec.otel_name, description=spec.description)
                gauge.add(value, attributes=attributes)

        provider.force_flush()
        provider.shutdown()
    except Exception as e:
        reason = _redact_error(str(e), endpoint)
        _logger.error(
            "OTel export failed (endpoint=%s): %s",
            safe_text(loggable_url(signal_endpoint)),
            reason,
        )
        if error_sink is not None:
            error_sink.append(reason or type(e).__name__)
        return False

    if redirects:
        reason = f"the collector answered HTTP {redirects[0]}; redirects are not followed"
        _logger.error(
            "OTel export failed (endpoint=%s): %s",
            safe_text(loggable_url(signal_endpoint)),
            reason,
        )
        if error_sink is not None:
            error_sink.append(reason)
        return False
    if not outcomes:
        _logger.error(
            "OTel export failed: no metric batch was exported to %s",
            loggable_url(signal_endpoint),
        )
        if error_sink is not None:
            error_sink.append("no metric batch was exported")
        return False
    failed = sum(1 for outcome in outcomes if outcome is not MetricExportResult.SUCCESS)
    if failed:
        _logger.error(
            "OTel export failed: %d of %d metric batches to %s were not delivered "
            "(see the exporter's error above). Check that the endpoint is an "
            "OTLP/HTTP collector that is reachable.",
            failed,
            len(outcomes),
            loggable_url(signal_endpoint),
        )
        if error_sink is not None:
            error_sink.append(f"{failed} of {len(outcomes)} metric batches were not delivered")
        return False
    return True


def _split_endpoint_auth(endpoint: str) -> tuple[str, str | None]:
    """Split ``user:password@`` off a Pushgateway endpoint.

    urllib reads the authority of ``http://user:pw@host`` itself and, with no
    explicit port, fails with a message that quotes the password. The
    credentials are sent as HTTP Basic instead.

    Returns:
        The endpoint without userinfo, and a ``Basic ...`` header value when
        there was userinfo (``None`` otherwise).

    Raises:
        ValueError: *endpoint* does not parse (``http://[::1:x``). A
            ``UnicodeDecodeError`` (a ValueError) means userinfo has an
            invalid percent escape.
    """
    parts = urlsplit(endpoint)
    userinfo, at, host = parts.netloc.rpartition("@")
    if not at:
        return endpoint, None
    user, _, password = userinfo.partition(":")
    # Strict: a bad escape (%FF) must fail the export, not send a wrong password.
    credentials = f"{unquote(user, errors='strict')}:{unquote(password, errors='strict')}".encode()
    token = base64.b64encode(credentials).decode("ascii")
    return urlunsplit(parts._replace(netloc=host)), f"Basic {token}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Report a 3xx as an HTTPError instead of following it."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        return None


def _open_push_request(req: urllib.request.Request, timeout: float) -> Any:
    """Open a metrics push without following redirects.

    http and https only (no file or ftp handlers; any other scheme is an error).
    The environment proxy settings still apply.
    """
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
        _NoRedirect(),
    ):
        opener.add_handler(handler)
    return opener.open(req, timeout=timeout)  # nosec B310


def export_to_prometheus(
    results: dict,
    endpoint: str,
    tags: dict[str, str],
    error_sink: list[str] | None = None,
) -> bool:
    """Export benchmark metrics to a Prometheus Pushgateway-compatible endpoint.

    Returns True on success, False on any error. When *error_sink* is given, a
    one-line reason is appended to it on failure.
    """
    try:
        lines: list[str] = []
        labels_parts = [
            f'{k}="{_escape_prom_label_value(v)}"'
            for k, v in sorted(tags.items())
            if _PROM_LABEL_NAME_PATTERN.match(k)
        ]
        labels_str = "{" + ",".join(labels_parts) + "}" if labels_parts else ""

        for spec in _EXPORT_METRICS:
            value = _resolve_metric_value(
                results, spec.results_key, spec.nested_key, spec.multiplier
            )
            if value is None:
                continue
            prom_name = "pywrkr_" + spec.name_suffix
            lines.append(f"# HELP {prom_name} {spec.description}")
            lines.append(f"# TYPE {prom_name} {spec.metric_type}")
            lines.append(f"{prom_name}{labels_str} {value}")

        body = "\n".join(lines) + "\n"
        clean_endpoint, authorization = _split_endpoint_auth(endpoint)
        # Into the path, not after it: a query string would otherwise swallow the
        # job path, and the push would go to the wrong place and report success.
        push = urlsplit(clean_endpoint)
        url = urlunsplit(
            push._replace(path=push.path.rstrip("/") + "/metrics/job/pywrkr", fragment="")
        )
        headers = {"Content-Type": "text/plain; version=0.0.4"}
        req = urllib.request.Request(
            url,
            data=body.encode("utf-8"),
            method="POST",
            headers=headers,
        )
        if authorization is not None:
            # Unredirected: urllib would otherwise replay the credentials to
            # whatever host a redirect names.
            req.add_unredirected_header("Authorization", authorization)
        # Context-managed: the response was discarded, so the connection was
        # only released whenever the object happened to be collected, and the
        # run emitted a ResourceWarning on the way out.
        with _open_push_request(req, 10):
            pass
        return True
    except Exception as e:
        if isinstance(e, urllib.error.HTTPError):
            e.close()
        reason = _redact_error(str(e), endpoint)
        _logger.error(
            "Prometheus export failed (endpoint=%s): %s",
            safe_text(loggable_url(endpoint)),
            reason,
        )
        if error_sink is not None:
            error_sink.append(reason or type(e).__name__)
        return False


def _same_file(first: str, second: str) -> bool:
    """True when two paths name one file: the same real path, or the same inode.

    The inode check (``os.path.samefile``) also sees a hard link and, on a
    case-insensitive filesystem, a name that differs only in case. It needs both
    files to exist; before that, only the real paths are compared. A device or
    pipe (``/dev/null``, a terminal) holds no earlier file that a write could
    replace, so two flags may share it.
    """
    if os.path.exists(first) and not os.path.isfile(first):
        return False
    if os.path.realpath(first) == os.path.realpath(second):
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def check_baseline_paths(
    baseline: "str | None",
    save_baseline: "str | None",
    json_output: "str | None" = None,
) -> None:
    """Refuse flags that would make a run its own baseline, or overwrite one.

    ``--baseline`` and ``--save-baseline`` must name different files, and
    ``--json`` must name neither: ``--json`` is written when the run ends, so it
    would replace the baseline the run is compared with, or replace the file that
    ``--save-baseline`` decided to leave alone. Paths are compared with
    :func:`_same_file`, so a symlink, ``./x`` or a hard link is the same file.

    Raises:
        ValueError: Two of the three name the same file.
    """
    if baseline and save_baseline and _same_file(baseline, save_baseline):
        raise ValueError(
            "--baseline and --save-baseline name the same file; the run would overwrite "
            "the baseline it is compared with. Save to a different file"
        )
    if baseline and json_output and _same_file(baseline, json_output):
        raise ValueError(
            "--baseline and --json name the same file; the run would overwrite "
            "the baseline it is compared with. Write the results to a different file"
        )
    if save_baseline and json_output and _same_file(save_baseline, json_output):
        raise ValueError(
            "--save-baseline and --json name the same file; --json would replace the "
            "baseline even when the run is not saved as one. Use different files"
        )


def check_report_paths(
    reports: "Iterable[tuple[str, str]]",
    baseline: "str | None" = None,
    save_baseline: "str | None" = None,
    json_output: "str | None" = None,
) -> None:
    """Refuse a CSV or HTML report that would replace another file of the run.

    *reports* holds one ``(description, path)`` for each file that ``--csv`` and
    ``--html-report`` will write, with the final names (see
    :func:`pywrkr.multi_url.endpoint_report_paths`). Each must differ from the
    others, from ``--json``, ``--save-baseline`` and from every file that
    ``--baseline`` reads. Those three are compared with each other by
    :func:`check_baseline_paths`. Files are the same by the rules of
    :func:`_same_file`, but looked up in a table: a URL file can name thousands.

    Raises:
        ValueError: A report names the same file as another output or a baseline.
    """
    owner_by_path: dict[str, str] = {}
    owner_by_inode: dict[tuple[int, int], str] = {}

    def claim(owner: str, path: str) -> "str | None":
        """Record *path* for *owner* and return the earlier owner, if any."""
        if path.endswith(("/", os.sep)):
            return None  # Not a file name: the write fails and says so.
        try:
            info = os.stat(path)
        except OSError:
            info = None  # Not there yet, so only its real path can match.
        if info is not None and not stat.S_ISREG(info.st_mode):
            return None  # A device or pipe holds nothing that a write replaces.
        earlier = owner_by_path.setdefault(os.path.realpath(path), owner)
        if info is not None and earlier == owner:
            earlier = owner_by_inode.setdefault((info.st_dev, info.st_ino), owner)
        return None if earlier == owner else earlier

    if baseline:
        is_glob = any(ch in baseline for ch in "*?[") and not os.path.isfile(baseline)
        for path in glob.glob(baseline) if is_glob else [baseline]:
            claim("--baseline", path)
    for owner, other in (("--save-baseline", save_baseline), ("--json", json_output)):
        if other:
            claim(owner, other)
    for owner, path in reports:
        earlier = claim(owner, path)
        if earlier is not None:
            raise ValueError(
                f"{earlier} and {owner} name the same file ({path}); one would replace "
                "the other. Use different files"
            )


def failed_run_reason(stats: WorkerStats, all_failed: "bool | None" = None) -> "str | None":
    """Why this run's numbers must not become a baseline, or ``None`` when they may.

    Shared by the single-run and the ``--url-file`` gate. A breached threshold is
    not a reason: those numbers are complete. *all_failed* is the caller's own
    verdict on "every request failed" when it has a different rule from
    :func:`all_requests_failed` (a WebSocket run fails only when no socket opened).
    """
    if all_requests_failed(stats) if all_failed is None else all_failed:
        return "every request failed"
    if stats.crashed_workers:
        return "a worker crashed"
    return None


def write_baseline(path: str, document: dict) -> None:
    """Write *document* to *path* like ``--json`` does: a plain open and write.

    The text is built first, so a non-finite number (``allow_nan=False``) raises
    before the file is touched and an existing baseline stays as it was. The
    path is opened as given, so a symlink, ``/dev/stdout`` or a file in a
    directory that cannot take new files behaves as it does for ``--json``.
    """
    text = json.dumps(document, indent=2, allow_nan=False)
    with open(path, "w") as handle:
        handle.write(text)


class PreloadedBaseline:
    """What reading ``--baseline`` gave: the baseline and its sources, or the error."""

    def __init__(
        self,
        baseline: "dict | None" = None,
        sources: "list[str] | None" = None,
        error: "ResultsError | None" = None,
    ) -> None:
        self.baseline: dict = baseline if baseline is not None else {}
        self.sources: list[str] = sources if sources is not None else []
        self.error = error


def preload_baseline(config: BenchmarkConfig) -> "PreloadedBaseline | None":
    """Read ``--baseline`` now, before any output file of this run is written.

    ``--json`` (and the HTML and CSV files) are written by ``print_results`` ahead
    of the gate, so a baseline glob that matches one of them would otherwise average
    the current run in. A baseline that cannot be read is kept as an error and
    reported by the gate, with its usual message and exit code. Returns ``None``
    when there is nothing to read or the run is quiet (the gate does nothing then).
    """
    if not config.baseline or getattr(config, "_quiet", False):
        return None
    return _read_baseline(config.baseline)


def _read_baseline(spec: str) -> PreloadedBaseline:
    try:
        baseline, sources = load_baseline(spec)
    except ResultsError as exc:
        return PreloadedBaseline(error=exc)
    return PreloadedBaseline(baseline, sources)


def run_baseline_gate(
    stats: WorkerStats,
    duration: float,
    connections: int,
    config: BenchmarkConfig,
    rate_limiter: "RateLimiter | None" = None,
    file: TextIO | None = None,
    started_at: str | None = None,
    interrupted: bool = False,
    failure: "str | None" = None,
    preloaded: "PreloadedBaseline | None" = None,
    all_failed: "bool | None" = None,
    measured: RunStatistics | None = None,
    export_errors: "Sequence[Mapping[str, str]] | None" = None,
) -> int:
    """Apply ``--baseline``, then write ``--save-baseline``.

    The baseline is read before anything is written, so a ``--baseline`` glob that
    also matches the save path or the ``--json`` file averages the earlier run and
    never this one. A caller that writes its output files first passes the result
    of :func:`preload_baseline`, made before those writes, as *preloaded*.

    *all_failed* overrides :func:`all_requests_failed` for the "every request
    failed" reason, for a caller whose exit code uses another rule. *export_errors*
    go into the saved file, as :func:`print_results` puts them into the ``--json`` file.

    A baseline file is only replaced by a run that completed: not when it was
    *interrupted*, not when every request failed or a worker crashed, and not when
    the caller passes *failure*, its own reason why the run ends 1. A breached
    threshold or a regression still saves, because the numbers are complete.

    Sub-runs are skipped: a distributed worker and an autofind step each see
    only part of the picture, and gating (or worse, overwriting the baseline
    file) from several of them at once would be meaningless. The master applies
    the gate to the merged result instead.

    Returns:
        An exit code: 0 when there is nothing to do or nothing regressed,
        ``EXIT_REGRESSION`` when a ``--fail-on`` rule fired or could not be
        evaluated, ``EXIT_FAILED`` when the baseline could not be read or
        written after the run, or the configs differ under ``--strict-config``.
        A skipped save does not change it: the caller already fails such a run.
        The baseline is also validated up front (``EXIT_USAGE``), so a malformed
        file is the rare case here.
    """
    if not config.save_baseline and not config.baseline:
        return 0
    if getattr(config, "_quiet", False):
        return 0

    out = file if file is not None else sys.stdout
    results = build_results_dict(
        stats,
        duration,
        connections,
        config,
        rate_limiter,
        started_at=started_at,
        export_errors=export_errors,
        interrupted=interrupted,
        measured=measured,
    )
    code = _compare_with_baseline(results, config, out, preloaded) if config.baseline else 0

    if not config.save_baseline:
        return code
    reason = (
        "the run was interrupted"
        if interrupted
        else failed_run_reason(stats, all_failed) or failure
    )
    if reason is not None:
        print(f"\n  Baseline not saved to {config.save_baseline}: {reason}", file=sys.stderr)
        return code
    try:
        write_baseline(config.save_baseline, results)
    except (OSError, ValueError) as exc:
        print(f"\n  ERROR: could not write baseline: {exc}", file=sys.stderr)
        return combine_exit_codes(code, EXIT_FAILED)
    print(f"\n  Baseline written to: {config.save_baseline}", file=out)
    return code


def _compare_with_baseline(
    results: dict,
    config: BenchmarkConfig,
    out: TextIO,
    preloaded: "PreloadedBaseline | None" = None,
) -> int:
    """Compare *results* with ``config.baseline``, print the report, return the code."""
    if preloaded is None:
        preloaded = _read_baseline(config.baseline)
    if preloaded.error is not None:
        print(f"\n  ERROR: {safe_text(preloaded.error)}", file=sys.stderr)
        return EXIT_FAILED
    baseline, sources = preloaded.baseline, preloaded.sources

    report = compare_results(
        baseline, results, config.fail_on, sources, strict_config=config.strict_config
    )
    render_report(report, config.compare_format, file=out)

    if report.config_warnings and config.strict_config:
        print(
            "\n  ERROR: --strict-config is set and the run configurations differ",
            file=sys.stderr,
        )
    return report.exit_code


def _endpoint_secrets(endpoint: str) -> tuple[list[str], list[str]]:
    """The credential-bearing parts of *endpoint*: ``(userinfo, values)``.

    ``userinfo`` holds the raw ``user:password`` text, the password and the
    user when no password follows. ``values`` holds the password and each query
    value, raw and percent-decoded, so only parts worth scrubbing by value are
    returned (at least 4 characters; a shorter one would damage other text).
    A string urlsplit takes for a scheme and no host (``user:pw@host:4318``)
    or cannot parse at all is split as text.
    """
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        parts = None
    if parts is not None and parts.netloc:
        userinfo = parts.netloc.rpartition("@")[0]
        query = parts.query
    else:
        rest = endpoint.partition("://")[2] or endpoint
        authority = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        userinfo = authority.rpartition("@")[0]
        query = endpoint.partition("?")[2].partition("#")[0]
    secrets: list[str] = []
    values: list[str] = []
    if userinfo:
        secrets += [userinfo, unquote(userinfo)]
        user, colon, password = userinfo.partition(":")
        if colon:
            values += [password, unquote(password)]
            # "pw@" alone would damage unrelated text ("max@example.com"), so a
            # short password is only removed as part of the whole userinfo.
            secrets += [f"{p}@" for p in (password, unquote(password)) if len(p) >= 4]
        else:
            secrets += [f"{u}@" for u in (user, unquote(user)) if u]
    if query:
        pairs = parse_qsl(query, keep_blank_values=False)
        for raw in query.split("&"):
            values.append(raw.partition("=")[2])
        values += [value for _, value in pairs]
    values = [v for v in values if len(v) >= 4]
    # Exception text often quotes a value through repr(): "\n" and "\xe9".
    quoted = [f(v)[1:-1] for v in values for f in (repr, ascii)]
    values += [r for r in quoted if len(r) >= 4]
    return secrets, values


def _redact_error(message: str, endpoint: str) -> str:
    """Keep an endpoint (which may carry a token) out of an error string.

    Covers the raw endpoint, any URL or ``/path?query`` fragment in the text,
    including the rewritten form the OTel exporter quotes, and the endpoint's
    credentials by value: its userinfo, its password and its query values, raw
    and percent-decoded. Error text from urllib and the OTel SDK quotes these
    outside any URL (``nonnumeric port: 'pw@host'``).

    Limits: values are matched as text, so a query value of 4 or more
    characters is replaced wherever it appears in the message, and a shorter
    one is not touched. Fragments and ``;params`` are not scrubbed by value.
    """
    if endpoint:
        message = message.replace(endpoint, loggable_url(endpoint))
        secrets, values = _endpoint_secrets(endpoint)
        for secret in sorted({*secrets, *values}, key=len, reverse=True):
            if secret:
                message = message.replace(secret, "<redacted>")
    return safe_text(_redact_urls(message), max_length=500)


def run_observability_exports(
    stats: WorkerStats,
    duration: float,
    connections: int,
    config: BenchmarkConfig,
    rate_limiter: "RateLimiter | None" = None,
    *,
    extra_tags: "Mapping[str, str] | None" = None,
    measured: RunStatistics | None = None,
) -> list[dict[str, str]]:
    """Run configured OTel/Prometheus exports.

    *extra_tags* are added to the exported series only (a distributed master
    passes ``role=master``); the results' own ``tags`` are unchanged.

    Returns:
        One ``{"exporter": "otel"|"prometheus", "endpoint": <redacted>,
        "error": <reason>, "phase": "final"}`` entry per failed export; ``[]``
        when everything succeeded or nothing was configured. Endpoints can
        carry tokens, so they pass through :func:`pywrkr.config.loggable_url`.
    """
    if not (config.otel_endpoint or config.prom_remote_write):
        return []
    results = build_results_dict(
        stats, duration, connections, config, rate_limiter, measured=measured
    )
    tags = {**config.tags, **(extra_tags or {})}
    errors: list[dict[str, str]] = []

    def record(exporter: str, endpoint: str, ok: bool, sink: list[str]) -> None:
        if ok:
            return
        reason = sink[-1] if sink else "export failed"
        errors.append(
            {
                "exporter": exporter,
                "endpoint": loggable_url(endpoint),
                "error": _redact_error(reason, endpoint),
                "phase": "final",
            }
        )

    if config.otel_endpoint:
        sink: list[str] = []
        ok = export_to_otel(results, config.otel_endpoint, tags, error_sink=sink)
        record("otel", config.otel_endpoint, ok, sink)
    if config.prom_remote_write:
        sink = []
        ok = export_to_prometheus(results, config.prom_remote_write, tags, error_sink=sink)
        record("prometheus", config.prom_remote_write, ok, sink)
    return errors


def _latency_summary(samples: "Sequence[float]") -> dict:
    """Min/mean/max plus percentiles for one WebSocket latency family."""
    summary = LatencySummary(samples)
    if not summary.count:
        return {}
    return {
        "count": summary.count,
        "min": round(summary.min, 6),
        "max": round(summary.max, 6),
        "mean": round(summary.mean, 6),
        "percentiles": {f"p{p}": round(v, 6) for p, v in summary.percentiles.items()},
    }


def ws_results_section(ws: "WsStats", duration: float) -> dict:
    """The ``websocket`` block of the results file.

    Documented schema (all keys always present so a CI consumer can rely on
    them; ``handshake``/``rtt`` are ``{}`` when nothing was measured)::

        websocket:
          latency_metric: "rtt" | "handshake"   # which metric percentiles/ describe
          primary_metric: "messages" | "connections"  # what total_requests counts
          connections: {opened, failed, dropped, unfinished, reconnects,
                        peak_concurrent}
          messages: {sent, received, sent_per_sec, received_per_sec,
                     bytes_sent, bytes_received, reply_timeouts,
                     unexpected_replies}
          handshake: {count, min, max, mean, percentiles: {...}}
          rtt:       {count, min, max, mean, percentiles: {...}}
          close: {frames_sent, unacknowledged, codes: {"1000": n, ...}}
    """
    per_sec = (lambda n: round(n / duration, 2)) if duration > 0 else (lambda n: 0.0)
    return {
        "latency_metric": ws.latency_metric,
        "primary_metric": ws.primary_metric,
        "connections": {
            "opened": ws.connections_opened,
            "failed": ws.connections_failed,
            "dropped": ws.connections_dropped,
            "unfinished": ws.connections_unfinished,
            "reconnects": ws.reconnects,
            "peak_concurrent": ws.peak_concurrent,
        },
        "messages": {
            "sent": ws.messages_sent,
            "received": ws.messages_received,
            "sent_per_sec": per_sec(ws.messages_sent),
            "received_per_sec": per_sec(ws.messages_received),
            "bytes_sent": ws.bytes_sent,
            "bytes_received": ws.bytes_received,
            "reply_timeouts": ws.reply_timeouts,
            "unexpected_replies": ws.unexpected_replies,
        },
        "handshake": _latency_summary(ws.handshake_latencies),
        "rtt": _latency_summary(ws.rtt_latencies),
        "close": {
            "frames_sent": ws.close_frames_sent,
            "unacknowledged": ws.close_unacked,
            "codes": dict(ws.close_codes),
        },
    }


#: What ``WorkerStats.latencies`` holds in each WebSocket shape, spelled out
#: rather than left for the reader to infer from the flags.
_WS_LATENCY_DESCRIPTIONS = {
    "rtt": "message round-trip time",
    "handshake": "handshake time",
    "step": "time from connect to the expected message, per ws: step",
}


def print_websocket_stats(ws: "WsStats", duration: float, file: TextIO | None = None) -> None:
    """Print the WebSocket-specific section of the results.

    Handshake and round-trip latency are shown separately even though one of
    them is also the run's headline latency: a service that connects instantly
    and answers slowly and one that does the reverse are different problems,
    and a single latency line cannot tell them apart. Which of the two the
    thresholds were applied to is stated rather than implied.
    """
    out = file if file is not None else sys.stdout
    per_sec = (lambda n: n / duration) if duration > 0 else (lambda n: 0.0)

    print(f"\n{'=' * 70}", file=out)
    print("  WEBSOCKET STATISTICS", file=out)
    print(f"{'=' * 70}", file=out)
    print(f"  Connections Opened:  {ws.connections_opened:,}", file=out)
    print(f"  Connections Failed:  {ws.connections_failed:,}", file=out)
    print(f"  Connections Dropped: {ws.connections_dropped:,}", file=out)
    if ws.connections_unfinished:
        print(f"  Not Answered At End: {ws.connections_unfinished:,}", file=out)
    if ws.reconnects:
        print(f"  Reconnects:          {ws.reconnects:,}", file=out)
    if ws.peak_concurrent:
        # Only the standalone mode holds a fleet of sockets whose concurrency
        # is a meaningful number; a scenario opens one per step and closes it.
        print(f"  Peak Concurrent:     {ws.peak_concurrent:,}", file=out)
    print(
        f"  Messages Sent:       {ws.messages_sent:,} ({per_sec(ws.messages_sent):,.2f}/s)",
        file=out,
    )
    print(
        f"  Messages Received:   {ws.messages_received:,} ({per_sec(ws.messages_received):,.2f}/s)",
        file=out,
    )
    print(f"  Bytes Sent:          {format_bytes(ws.bytes_sent)}", file=out)
    print(f"  Bytes Received:      {format_bytes(ws.bytes_received)}", file=out)
    if ws.reply_timeouts:
        print(f"  Reply Timeouts:      {ws.reply_timeouts:,}", file=out)
    print(f"  Close Frames Sent:   {ws.close_frames_sent:,}", file=out)
    if ws.close_unacked:
        print(f"  Close Unacked:       {ws.close_unacked:,}", file=out)
    if ws.close_codes:
        codes = ", ".join(f"{code}: {count:,}" for code, count in sorted(ws.close_codes.items()))
        print(f"  Close Codes:         {codes}", file=out)

    for label, samples in (("Handshake", ws.handshake_latencies), ("Round-trip", ws.rtt_latencies)):
        summary = LatencySummary(samples)
        if not summary.count:
            continue
        pct = summary.percentiles
        print(
            f"\n  {label} latency: "
            f"min {format_duration(summary.min)} · "
            f"mean {format_duration(summary.mean)} · "
            f"p50 {format_duration(pct.get(50, 0.0))} · "
            f"p95 {format_duration(pct.get(95, 0.0))} · "
            f"p99 {format_duration(pct.get(99, 0.0))} · "
            f"max {format_duration(summary.max)}",
            file=out,
        )
    measured = _WS_LATENCY_DESCRIPTIONS.get(ws.latency_metric, ws.latency_metric)
    print(f"\n  Latency statistics above measure the {measured}.", file=out)


def _print_console_results(
    stats: WorkerStats,
    duration: float,
    connections: int,
    start_time: float,
    config: BenchmarkConfig,
    rate_limiter: RateLimiter | None = None,
    file: TextIO | None = None,
    export_errors: "Sequence[Mapping[str, str]] | None" = None,
    interrupted: bool = False,
    measured: RunStatistics | None = None,
) -> None:
    """Render all console output for a completed benchmark run.

    Pure console I/O — no files are written and no network calls are made.
    Callers that need to suppress or redirect output pass ``file``.
    """
    out = file if file is not None else sys.stdout
    if measured is None:
        measured = RunStatistics(stats, duration)

    rps = stats.total_requests / duration if duration > 0 else 0
    transfer_rate = stats.total_bytes / duration if duration > 0 else 0

    print("=" * 70, file=out)
    print("  BENCHMARK RESULTS", file=out)
    print("=" * 70, file=out)

    mode = describe_run_mode(config)
    print(f"\n  Target:            {loggable_url(config.url, keep_query_names=True)}", file=out)
    print(f"  Mode:              {mode}", file=out)
    print(f"  Duration:          {format_duration(duration)}", file=out)
    if interrupted:
        print("  Interrupted:       yes \u2014 partial results", file=out)
    if config.users:
        print(f"  Virtual Users:     {config.users}", file=out)
        print(f"  Ramp-up:           {format_duration(config.ramp_up)}", file=out)
        print(
            f"  Think Time:        {format_duration(config.think_time)} "
            f"(+/-{config.think_time_jitter:.0%})",
            file=out,
        )
        if config.users > 0:
            print(f"  Avg Reqs/User:     {stats.total_requests / config.users:,.1f}", file=out)
    else:
        print(f"  Connections:       {connections}", file=out)
    if config.websocket is None:
        # A WebSocket is persistent by definition; printing "Keep-Alive: yes"
        # would imply a choice that does not exist in this mode.
        print(f"  Keep-Alive:        {'yes' if config.keepalive else 'no'}", file=out)
    if config.users:
        # Only meaningful where there are virtual users to isolate; plain
        # connection mode has no per-user identity.
        print(f"  Sessions:          {describe_session_mode(config)}", file=out)
    if config.websocket is not None and stats.ws is not None:
        label = "Messages Sent" if stats.ws.primary_metric == "messages" else "Connections Made"
        print(f"  {label + ':':<18} {stats.total_requests:,}", file=out)
    else:
        print(f"  Total Requests:    {stats.total_requests:,}", file=out)
    print(f"  Total Errors:      {stats.errors:,}", file=out)
    if stats.http_versions:
        print(f"  HTTP Versions:     {_format_http_versions(stats.http_versions)}", file=out)
    success_rate = _format_success_rate(stats)
    if success_rate is not None:
        print(f"  Success Rate:      {success_rate}", file=out)
    if stats.content_length_errors:
        print(f"  Content-Len Errs:  {stats.content_length_errors:,}", file=out)
    if stats.extract_failures:
        print(f"  Extract Failures:  {stats.extract_failures:,}", file=out)
    if stats.template_errors:
        print(f"  Template Errors:   {stats.template_errors:,}", file=out)
    if stats.redirect_headers_withheld:
        count = stats.redirect_headers_withheld
        print(
            f"  NOTE: {count:,} redirect{'s' if count != 1 else ''} left the origin; "
            "custom headers were not sent there",
            file=out,
        )
    print(f"  Requests/sec:      {rps:,.2f}", file=out)
    verdict: RateVerdict | None = None
    if config.rate is not None:
        verdict = rate_verdict(
            config,
            stats.total_requests,
            duration,
            interrupted=interrupted,
            send_span=stats.rate_span,
        )
        print(f"  Target RPS:        {config.rate:,.2f}", file=out)
        # docs/load-modes.md promises "Target RPS vs Actual RPS"; print it under that
        # name so the comparison is literal, and say so when the target was
        # missed instead of leaving the operator to subtract two lines. The
        # achieved rate is measured over the send window, so a run that ends by
        # draining in-flight requests does not look short (#451 review).
        achieved_now = verdict.achieved_rps if verdict is not None else rps
        print(f"  Actual RPS:        {achieved_now:,.2f}", file=out)
        if verdict is not None and verdict.window_sec < duration * 0.99:
            print(
                f"  Rate Window:       {verdict.window_sec:,.3f}s of {duration:,.3f}s "
                "(in-flight drain excluded)",
                file=out,
            )
        if config.rate_ramp is not None:
            print(f"  Ramp Target RPS:   {config.rate_ramp:,.2f}", file=out)
        if config.traffic_profile is not None:
            print(f"  Traffic Profile:   {config.traffic_profile.describe()}", file=out)
        if rate_limiter is not None:
            print(f"  Rate Limit Waits:  {rate_limiter.waits:,}", file=out)
    print(f"  Transfer/sec:      {format_bytes(transfer_rate)}/s", file=out)
    print(f"  Total Transfer:    {format_bytes(stats.total_bytes)}", file=out)
    if stats.content_encodings or stats.encoding_unknown_responses:
        # Without this the figure reads as network throughput, and a compressed
        # origin looks like a bandwidth win (#450).
        print(f"  Body Encoding:     {_format_content_encodings(stats)}", file=out)
        print(f"  Wire Body:         {_format_wire_bytes(stats)}", file=out)
    # After the numbers, not between them: a shortfall warning inside the block
    # split Target/Actual from Transfer (#451 review).
    if verdict is not None and not verdict.passed:
        print(_format_rate_warning(verdict, config), file=out)

    if stats.ws is not None:
        print_websocket_stats(stats.ws, duration, file=out)

    # Latency stats (computed on finite samples only to avoid NaN/inf poisoning)
    summary = measured.latency
    if summary.count:
        # Nearest-rank p50, consistent with the ab-style table / percentiles.
        median = summary.percentiles[50]
        print(f"\n{'=' * 70}", file=out)
        print("  LATENCY STATISTICS", file=out)
        print(f"{'=' * 70}", file=out)
        print(f"    Min:       {format_duration(summary.min):>12}", file=out)
        print(f"    Max:       {format_duration(summary.max):>12}", file=out)
        print(f"    Mean:      {format_duration(summary.mean):>12}", file=out)
        print(f"    Median:    {format_duration(median):>12}", file=out)
        if summary.count > 1:
            print(f"    Stdev:     {format_duration(summary.stdev):>12}", file=out)

        print(file=out)
        print_percentiles(summary.finite, file=out)

        # ab-style "percentage of requests served within" table
        sorted_lat = list(summary.finite)
        sorted_lat[-1] = summary.max
        n = len(sorted_lat)
        print(file=out)
        print("  Percentage of requests served within a certain time:", file=out)
        for pct in [50, 66, 75, 80, 90, 95, 98, 99, 100]:
            print(
                f"    {pct:>3}%    {format_duration(sorted_lat[_nearest_rank_idx(pct, n)]):>12}",
                file=out,
            )

        print(file=out)
        _print_histogram(summary, file=out)

    # Latency breakdown
    if stats.breakdowns:
        agg = measured.breakdown
        print(f"\n{'=' * 70}", file=out)
        print("  LATENCY BREAKDOWN (averages)", file=out)
        print(f"{'=' * 70}", file=out)
        for row in breakdown_rows(agg):
            head = f"    {row.label + ':':18s} {row.avg:>12}"
            if not row.measured:
                print(head, file=out)
                continue
            print(
                f"{head}  (min={row.min}, max={row.max}, p50={row.p50}, p95={row.p95})",
                file=out,
            )
        if "new_connections" in agg:
            print(f"\n    New Connections:    {agg['new_connections']:,}", file=out)
            print(f"    Reused Connections: {agg['reused_connections']:,}", file=out)
        else:
            print(f"\n    Connection reuse:   {BREAKDOWN_NO_REUSE_TEXT}", file=out)
        for note in breakdown_notes(agg, config.url):
            print(f"\n    Note: {note}", file=out)

    # Negotiated protocol. Only interesting when HTTP/2 was asked for, or when
    # a run somehow saw more than one protocol.
    if stats.http_versions and (config.http2 or len(stats.http_versions) > 1):
        print(f"\n{'=' * 70}", file=out)
        print("  NEGOTIATED PROTOCOL", file=out)
        print(f"{'=' * 70}", file=out)
        total_versioned = sum(stats.http_versions.values()) or 1
        for version, count in sorted(stats.http_versions.items()):
            pct = count / total_versioned * 100
            print(f"    HTTP/{safe_text(version)}: {count:>10,} ({pct:5.1f}%)", file=out)
        fallback = sum(c for v, c in stats.http_versions.items() if v != "2")
        if config.http2 and fallback:
            print(
                f"\n    WARNING: {fallback:,} request(s) did not use HTTP/2. The server "
                f"offered HTTP/1.1;\n             these numbers are not HTTP/2 numbers.",
                file=out,
            )

    # Status codes
    if stats.status_codes:
        print(f"\n{'=' * 70}", file=out)
        print("  STATUS CODE DISTRIBUTION", file=out)
        print(f"{'=' * 70}", file=out)
        status_total = _status_total(stats)
        for code in sorted(stats.status_codes):
            count = stats.status_codes[code]
            pct = count / status_total * 100 if status_total else 0
            print(f"    {status_code_name(code)}: {count:>10,} ({pct:5.1f}%)", file=out)

    # Errors
    if stats.error_types:
        print(f"\n{'=' * 70}", file=out)
        print("  ERROR DISTRIBUTION", file=out)
        print(f"{'=' * 70}", file=out)
        for err, count in sorted(stats.error_types.items(), key=lambda x: -x[1]):
            print(f"    {safe_text(err)}: {count:>10,}", file=out)

    # Per-step stats (scenario mode)
    step_stats = measured.steps
    if step_stats:
        print(f"\n{'=' * 70}", file=out)
        print("  PER-STEP BREAKDOWN", file=out)
        print(f"{'=' * 70}", file=out)
        print_step_table(step_stats, file=out)

    # RPS timeline
    if stats.rps_per_second or stats.rps_timeline:
        print(f"\n{'=' * 70}", file=out)
        print("  THROUGHPUT TIMELINE", file=out)
        print(f"{'=' * 70}", file=out)
        print_rps_timeline(
            stats.rps_timeline,
            start_time,
            duration,
            file=out,
            rps_per_second=stats.rps_per_second,
        )

    print(f"\n{'=' * 70}", file=out)

    # Last thing on screen: the reason for an exit code the benchmark numbers
    # above do not explain.
    for err in export_errors or ():
        print(
            f"  WARNING: metrics export failed ({err['exporter']} {err['endpoint']}): "
            f"{safe_text(err['error'], max_length=500)}",
            file=out,
        )


def _write_output_files(
    stats: WorkerStats,
    duration: float,
    connections: int,
    start_time: float,
    config: BenchmarkConfig,
    rate_limiter: RateLimiter | None = None,
    file: TextIO | None = None,
    started_at: str | None = None,
    export_errors: "Sequence[Mapping[str, str]] | None" = None,
    interrupted: bool = False,
    threshold_results: "Sequence[tuple[Threshold, float | None, bool]] | None" = None,
    measured: RunStatistics | None = None,
) -> bool:
    """Write any configured output files (CSV, JSON, HTML).

    A file that cannot be written is reported on stderr and the others are still
    written. Returns False if any write failed, so the caller can exit non-zero
    after it has applied its threshold and baseline gates.

    Only file I/O — no console output except the brief confirmation
    lines that tell the user where each file was written.
    Observability exports (OTel, Prometheus) are handled separately by
    ``run_observability_exports`` (called from ``_finalize_run``) so that
    their failures can influence the process exit code.
    """
    out = file if file is not None else sys.stdout
    if measured is None:
        measured = RunStatistics(stats, duration)
    ok = True

    if config.csv_output:
        if not write_output(
            "CSV percentile data",
            config.csv_output,
            lambda: write_csv_output(config.csv_output, stats, measured),
        ):
            ok = False
        elif measured.latency.count:
            # write_csv_output writes nothing without latency samples, so only
            # report a file that exists; an empty run is not a write failure.
            print(f"\n  CSV percentile data written to: {config.csv_output}", file=out)

    if config.json_output:
        results = build_results_dict(
            stats,
            duration,
            connections,
            config,
            rate_limiter,
            started_at=started_at,
            export_errors=export_errors,
            interrupted=interrupted,
            threshold_results=threshold_results,
            include_thresholds=True,
            measured=measured,
        )
        if write_output(
            "JSON results",
            config.json_output,
            lambda: write_json_output(config.json_output, results),
        ):
            print(f"\n  JSON results written to: {config.json_output}", file=out)
        else:
            ok = False

    if config.html_output:
        html = generate_html_report(
            stats, duration, connections, export_errors, interrupted, measured
        )
        print(f"\n{html}", file=out)

    if config.html_report:
        html = generate_gatling_html_report(
            stats,
            duration,
            connections,
            config,
            rate_limiter,
            start_time,
            started_at,
            export_errors,
            interrupted,
            threshold_results,
            measured,
        )
        if write_output(
            "HTML report",
            config.html_report,
            lambda: write_html_report(config.html_report, html),
        ):
            print(f"\n  HTML report written to: {config.html_report}", file=out)
        else:
            ok = False

    return ok


#: Achieved/target ratio below which a --rate run is called under-delivered. A
#: rate limiter cannot be exact to the millisecond, so a small undershoot is
#: normal; falling more than 10% short of the requested load is not. A stricter
#: ``--fail-on-rate`` tightens the warning to match its own floor.
RATE_WARN_RATIO = 0.9


def rate_shortfall(target_rps: float, achieved_rps: float) -> float:
    """Percentage of the requested load that was not sent, clamped at 0."""
    if target_rps <= 0:
        return 0.0
    return max(0.0, (target_rps - achieved_rps) / target_rps * 100.0)


def _average_target_rate(config: BenchmarkConfig, window: float) -> float | None:
    """The rate the limiter *intended* over ``window`` seconds.

    A flat ``--rate`` is the target. With ``--rate-ramp`` the limiter follows a
    linear ramp to ``rate_ramp`` over the run, so the average is the midpoint;
    with ``--traffic-profile`` it follows the profile, so the average is the
    profile integrated over the window. Comparing a ramped or shaped run against
    the flat base rate reported a shortfall that never existed (#451 review).

    A ``-n`` run has no duration, and the limiter then ramps nothing and hands
    the profile a duration of 0; the target mirrors that. An absolute profile
    (``step`` levels, a CSV of rates) runs in full on every node of a cluster, so
    its target is multiplied by the node count (``rate_nodes``).
    """
    if config.rate is None:
        return None
    timed = bool(config.duration)
    profile = getattr(config, "traffic_profile", None)
    if profile is not None and window > 0:
        average = profile.average_rate(window, config.duration or 0.0, config.rate)
        if profile.absolute:
            average *= max(1, getattr(config, "rate_nodes", 1))
        return average
    ramp = getattr(config, "rate_ramp", None)
    if ramp is not None and timed:
        return (config.rate + ramp) / 2.0
    return config.rate


class RateVerdict(NamedTuple):
    """Achieved against intended load for a ``--rate`` run."""

    window_sec: float
    target_rps: float
    achieved_rps: float
    shortfall_pct: float
    tolerance_pct: float
    #: True when the run met its target within the tolerance: 10 %, or the
    #: ``--fail-on-rate`` floor when that is stricter than 10 %.
    passed: bool
    #: The configured ``--fail-on-rate`` percentage, if any.
    fail_on_rate: float | None
    #: True when the run fell below the configured floor.
    floor_failed: bool


def rate_verdict(
    config: BenchmarkConfig,
    total_requests: int,
    actual_duration: float,
    *,
    interrupted: bool = False,
    send_span: float | None = None,
) -> RateVerdict | None:
    """Assess a ``--rate`` run, or return None when there is no target to meet.

    The window is the *configured* duration, not the wall clock: a run that ends
    by draining in-flight requests after ``-d`` took longer than it spent sending,
    and dividing by that reported a shortfall that did not happen (#451 review).
    An interrupted run is not assessed at all — its numbers are partial by
    definition, and the exit code is already 130.

    A ``-n`` run has no ``-d``, so it is measured over the limiter's *send_span*
    (first slot to last slot plus one interval): the wall clock also covers the
    wait for the last responses, and ``?ms=300 -c 40 --rate 100 -n 100`` took
    1.3 s to send what the limiter released in 1.0 s. A run without that span,
    such as a cluster with a node too old to report it, gets no verdict rather
    than a wrong one. With both limits, a completed flat-rate request budget
    uses the send span up to the configured duration.
    """
    if config.rate is None or interrupted:
        return None
    window = config.duration if config.duration else send_span
    if (
        config.duration
        and config.num_requests is not None
        and total_requests >= config.num_requests
        and config.rate_ramp is None
        and config.traffic_profile is None
        and send_span is not None
    ):
        window = min(config.duration, send_span)
    if window is None or window <= 0:
        return None
    target = _average_target_rate(config, window)
    if target is None or target <= 0:
        return None
    achieved = total_requests / window
    # The send span is a sum of intervals, so a -n run exactly on target comes out
    # a hair below it and failed --fail-on-rate 100. Compare with that error allowed.
    comparable = achieved * (1.0 + 1e-6)
    floor = getattr(config, "fail_on_rate", None)
    # Warn on the 10 % rule, and never below the floor: a floor *stricter* than
    # 10 % tightens the warning (a failed run must not be silent), while a looser
    # one does not relax it (80 % of the target is still worth a warning).
    tolerance_ratio = RATE_WARN_RATIO
    if floor is not None:
        tolerance_ratio = max(tolerance_ratio, floor / 100.0)
    return RateVerdict(
        window_sec=window,
        target_rps=target,
        achieved_rps=achieved,
        shortfall_pct=rate_shortfall(target, achieved),
        tolerance_pct=(1.0 - tolerance_ratio) * 100.0,
        passed=comparable >= target * tolerance_ratio,
        fail_on_rate=floor,
        floor_failed=floor is not None and comparable < target * (floor / 100.0),
    )


def _rate_advice(config: BenchmarkConfig) -> str:
    """What actually raises the achieved rate in this mode."""
    if getattr(config, "users", None) is not None:
        return "Raise --users (or lower --think-time)"
    return "Raise --connections (or lower --rate)"


def _format_rate_warning(verdict: RateVerdict, config: BenchmarkConfig) -> str:
    """The console warning for a shortfall, naming the target that was missed."""
    shaped = (
        getattr(config, "traffic_profile", None) is not None
        or getattr(config, "rate_ramp", None) is not None
    )
    kind = "average target" if shaped else "target"
    return (
        f"  WARNING: achieved {verdict.achieved_rps:,.2f} rps of the "
        f"{verdict.target_rps:,.2f} {kind} "
        f"({verdict.shortfall_pct:.0f}% of the requested load was not sent). "
        f"{_rate_advice(config)} if the target matters."
    )


def print_results(
    stats: WorkerStats,
    duration: float,
    connections: int,
    start_time: float,
    config: BenchmarkConfig,
    rate_limiter: RateLimiter | None = None,
    file: TextIO | None = None,
    started_at: str | None = None,
    export_errors: "Sequence[Mapping[str, str]] | None" = None,
    interrupted: bool = False,
    threshold_results: "Sequence[tuple[Threshold, float | None, bool]] | None" = None,
    measured: RunStatistics | None = None,
) -> bool:
    """Print full benchmark results to stdout and write any configured output files.

    *threshold_results* are the gate's already-evaluated verdicts, recorded in
    the ``--json`` file; left out, the JSON writer evaluates them itself.

    *export_errors* (from :func:`run_observability_exports`) is printed as a
    warning in the footer and recorded in the ``--json`` file. *interrupted*
    marks a run a signal cut short, in the summary, the JSON and the HTML report.

    Returns:
        False if an output file could not be written (the error is already on
        stderr); True otherwise. The caller decides the exit code, after its
        own threshold and baseline gates.
    """
    if measured is None:
        measured = RunStatistics(stats, duration)
    _print_console_results(
        stats,
        duration,
        connections,
        start_time,
        config,
        rate_limiter,
        file,
        export_errors,
        interrupted,
        measured,
    )
    return _write_output_files(
        stats,
        duration,
        connections,
        start_time,
        config,
        rate_limiter,
        file,
        started_at,
        export_errors,
        interrupted,
        threshold_results,
        measured,
    )


# ---------------------------------------------------------------------------
# Autofind reporting
# ---------------------------------------------------------------------------


def _format_latency_short(secs: float) -> str:
    """Format latency for autofind summary table (compact)."""
    if secs < 1.0:
        return f"{secs * 1000:.0f}ms"
    return f"{secs:.1f}s"


def unanswered_note(cut_off: object, stalled: object) -> str:
    """What a step's verdict adds about unanswered requests, e.g. `` (stalled, 3 cut off)``.

    Takes the raw values of a results file, so a wrong type or a missing key is
    left out.
    """
    parts = ["stalled"] if stalled is True else []
    if isinstance(cut_off, int) and not isinstance(cut_off, bool) and cut_off > 0:
        parts.append(f"{cut_off} cut off")
    return f" ({', '.join(parts)})" if parts else ""


#: Explains the two words of :func:`unanswered_note` below a table.
CUT_OFF_LEGEND = (
    "cut off: no answer when the step ended, after more than --max-p95. Not an error; "
    "the wait counts in the percentiles."
)
STALLED_LEGEND = (
    "stalled: the target stopped answering. The last requests of the step got no answer, or "
    "too many waited in vain for longer than any answer took."
)


def autofind_limit_found(steps: list[StepResult]) -> bool:
    """Whether a step failed, so that the ramp found where the target stops.

    Without one the largest passing count is only a lower bound. An interrupted
    ramp has no verdict.
    """
    return any(not s.passed for s in steps) and not any(s.interrupted for s in steps)


def print_autofind_summary(
    steps: list[StepResult], max_users: int | None, ramp_limit: int | None = None
) -> None:
    """Print the autofind summary table.

    *max_users* is the largest passing count, *ramp_limit* the ``--max-users`` option.
    """
    print()
    print("=" * 60)
    print("  AUTOFIND RESULTS")
    print("=" * 60)
    if any(s.interrupted for s in steps):
        print("  Interrupted: result inconclusive")
    elif max_users is not None and max_users > 0:
        if autofind_limit_found(steps):
            print(f"  Maximum sustainable load: {max_users} users")
        else:
            limit = "" if ramp_limit is None else f" up to --max-users {ramp_limit}"
            print(f"  Sustainable load: at least {max_users} users (no step failed{limit})")
    else:
        print("  Maximum sustainable load: could not be determined")
    print()
    print("  Step Results:")
    print(
        f"  {'Users':>5} | {'RPS':>8} | {'p50':>7}"
        f" | {'p95':>7} | {'p99':>7} | {'Errors':>6} | Status"
    )
    for s in steps:
        status = "INTERRUPTED" if s.interrupted else "OK" if s.passed else "FAIL"
        print(
            f"  {s.users:>5} | {s.rps:>8.1f} | {_format_latency_short(s.p50):>7} | "
            f"{_format_latency_short(s.p95):>7} | {_format_latency_short(s.p99):>7} | "
            f"{s.error_rate:>5.1f}% | {status}{unanswered_note(s.cut_off, s.stalled)}"
        )
    legends = [CUT_OFF_LEGEND] if any(s.cut_off for s in steps) else []
    if any(s.stalled for s in steps):
        legends.append(STALLED_LEGEND)
    for legend in legends:
        print(textwrap.fill(legend, 78, initial_indent="  ", subsequent_indent="    "))
    print("=" * 60)
    # Last thing on screen, as in the other modes: the reason for an exit code
    # the table does not explain. One line per endpoint, not per step.
    seen: set[tuple[str, str, str]] = set()
    for s in steps:
        for err in s.export_errors:
            key = (err["exporter"], err["endpoint"], err.get("phase", ""))
            if key in seen:
                continue
            seen.add(key)
            print(
                f"  WARNING: metrics export failed ({err['exporter']} {err['endpoint']}): "
                f"{safe_text(err['error'], max_length=500)}"
            )


# ---------------------------------------------------------------------------
# Multi-URL reporting
# ---------------------------------------------------------------------------


def print_multi_url_summary(
    results: "list[MultiUrlResult]",  # noqa: F821
    file: TextIO | None = None,
    interrupted: bool = False,
) -> None:
    """Print a comparison table across all URLs.

    An ``SLO`` column and a ``Thresholds:`` line appear only when thresholds
    were evaluated for the endpoints (``MultiUrlResult.thresholds`` is set).
    """
    out = file if file is not None else sys.stdout
    with_slo = any(r.thresholds is not None for r in results)
    print(f"\n{'=' * 90}", file=out)
    print("  MULTI-URL COMPARISON SUMMARY", file=out)
    print(f"{'=' * 90}", file=out)

    # Header
    print(
        f"\n  {'#':>3}  {'Method':<7} {'URL':<40} {'Reqs':>7} {'RPS':>9} "
        f"{'p50':>9} {'p95':>9} {'p99':>9} {'Errs':>6}" + (f" {'SLO':>5}" if with_slo else ""),
        file=out,
    )
    d = "\u2500"
    print(
        f"  {d * 3}  {d * 7} {d * 40} {d * 7} {d * 9} {d * 9} {d * 9} {d * 9} {d * 6}"
        + (f" {d * 5}" if with_slo else ""),
        file=out,
    )

    for i, r in enumerate(results, 1):
        dur = _endpoint_duration(r)
        rps = r.stats.total_requests / dur if dur > 0 else 0
        shown = loggable_url(r.url, keep_query_names=True)
        url_display = shown if len(shown) <= 40 else shown[:37] + "..."

        # Compute percentiles
        p50 = p95 = p99 = 0.0
        if r.stats.latencies:
            pct_map = dict(compute_percentiles(r.stats.latencies))
            p50 = pct_map.get(50, 0.0)
            p95 = pct_map.get(95, 0.0)
            p99 = pct_map.get(99, 0.0)

        err_pct = (
            (r.stats.errors / r.stats.total_requests * 100) if r.stats.total_requests > 0 else 0
        )

        print(
            f"  {i:>3}  {r.method:<7} {url_display:<40} "
            f"{r.stats.total_requests:>7,} {rps:>9,.1f} "
            f"{format_duration(p50):>9} {format_duration(p95):>9} {format_duration(p99):>9} "
            f"{err_pct:>5.1f}%" + (f" {_slo_cell(r):>5}" if with_slo else ""),
            file=out,
        )

    print(f"\n{'=' * 90}", file=out)

    # Totals
    total_reqs = sum(r.stats.total_requests for r in results)
    total_errs = sum(r.stats.errors for r in results)
    total_bytes = sum(r.stats.total_bytes for r in results)
    print(
        f"  Total: {len(results)} endpoints, {total_reqs:,} requests, "
        f"{total_errs:,} errors, {format_bytes(total_bytes)} transferred",
        file=out,
    )
    if with_slo:
        breached = [i for i, r in enumerate(results, 1) if _slo_cell(r) == "FAIL"]
        noun = "endpoint" if len(results) == 1 else "endpoints"
        if breached:
            marks = ", ".join(f"#{i}" for i in breached)
            print(
                f"  Thresholds: {len(breached)} of {len(results)} {noun} breached ({marks})",
                file=out,
            )
        elif len(results) == 1:
            print("  Thresholds: the endpoint passed", file=out)
        else:
            print(f"  Thresholds: all {len(results)} endpoints passed", file=out)
    if interrupted:
        print("  Interrupted: yes \u2014 partial results", file=out)
    print(f"{'=' * 90}\n", file=out)


def _endpoint_duration(r: "MultiUrlResult") -> float:  # noqa: F821
    """The duration an endpoint's rates use: the benchmark's measured one.

    ``MultiUrlResult.duration`` is wall time around the whole endpoint run,
    including reporting and exports. Hand-built results without a measured
    duration fall back to it.
    """
    return r.measured_duration if r.measured_duration is not None else r.duration


def _slo_cell(r: "MultiUrlResult") -> str:  # noqa: F821
    """PASS/FAIL for one endpoint; ``-`` when no thresholds were evaluated."""
    if r.thresholds is None:
        return "-"
    return "PASS" if all(passed for _, _, passed in r.thresholds) else "FAIL"


def build_multi_url_json(
    results: "list[MultiUrlResult]",  # noqa: F821
    interrupted: "bool | None" = None,
    config: BenchmarkConfig | None = None,
) -> dict:
    """Build a JSON-serializable dict for multi-URL results.

    Each endpoint records the connections (or users) and the ``config`` block it
    ran with, as a single run does. ``config`` is the shared base config: it
    becomes the top-level ``config`` block, without ``url`` and ``url_host``
    since those differ per endpoint. An endpoint built by hand without a config
    keeps ``connections: 0`` and has no ``config`` block.

    ``interrupted`` is true when a signal cut the run short; each endpoint
    carries its own flag too, true only for the one that was in flight. Left as
    ``None`` it is true when any endpoint was interrupted.
    """
    if interrupted is None:
        interrupted = any(r.interrupted for r in results)
    endpoints = []
    for i, r in enumerate(results, 1):
        ec = r.config
        conc = 0 if ec is None else (ec.users if ec.users is not None else ec.connections)
        entry = build_results_dict(
            r.stats,
            _endpoint_duration(r),
            conc,
            config=ec,
            started_at=r.started_at,
            export_errors=r.export_errors,
            interrupted=r.interrupted,
            threshold_results=r.thresholds,
        )
        entry["exit_code"] = r.exit_code
        entry["index"] = i
        entry["url"] = loggable_url(r.url, keep_query_names=True)
        entry["method"] = r.method
        endpoints.append(entry)

    data: dict = {
        "schema_version": SCHEMA_VERSION,
        "mode": "multi_url",
        "interrupted": interrupted,
        "endpoint_count": len(results),
        "total_requests": sum(r.stats.total_requests for r in results),
        "total_errors": sum(r.stats.errors for r in results),
        # Every endpoint's failed exports, so `pywrkr summary` finds them at the
        # top level as in a single-run file; each endpoint also carries its own.
        "export_errors": [
            dict(e, index=i) for i, r in enumerate(results, 1) for e in r.export_errors
        ],
        "exit_code": combine_exit_codes(*(r.exit_code for r in results)),
        "endpoints": endpoints,
    }
    if any(r.thresholds is not None for r in results):
        data["thresholds_failed_endpoints"] = [
            i for i, r in enumerate(results, 1) if _slo_cell(r) == "FAIL"
        ]
    if config is not None:
        base_conc = config.users if config.users is not None else config.connections
        shared = _config_snapshot(config, base_conc)
        # The target differs per endpoint; each endpoint's own config carries it.
        shared.pop("url", None)
        shared.pop("url_host", None)
        data["config"] = shared
    return data
