"""Worker functions and benchmark runners for pywrkr."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import json
import logging
import math
import random
import re
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence
from urllib.parse import urlparse, urlsplit, urlunsplit

import aiohttp
import yarl  # installed with aiohttp, which depends on it; the parser ws_connect uses

from pywrkr.assertions import StepAssertions, evaluate_assertions
from pywrkr.backends import Backend, BackendSession, create_backend, header_value
from pywrkr.compare import SCHEMA_VERSION
from pywrkr.config import (
    _MAX_STEP_NAMES,
    ActiveUsers,
    AutofindConfig,
    BenchmarkConfig,
    Interrupt,
    RequestCounter,
    StepResult,
    WorkerStats,
    _count_second,
    _relay_interrupt,
    count_content_encoding,
    default_step_name,
    fit_rps_per_second,
    is_same_origin_path,
    loggable_url,
    merge_stats,
    normalize_content_encoding,
    rps_slot_duration,
)
from pywrkr.exit_codes import (
    EXIT_EXPORT_FAILED,
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_THRESHOLD,
    combine_exit_codes,
)
from pywrkr.feeders import DataRuntime
from pywrkr.reporting import (
    RICH_AVAILABLE,
    OutputWriteError,
    _format_latency_short,
    _pywrkr_version,
    _redact_urls,
    _url_host,
    aggregate_breakdowns,
    all_requests_failed,
    compute_percentiles,
    describe_session_mode,
    evaluate_thresholds,
    format_bytes,
    format_duration,
    output_write_message,
    preload_baseline,
    print_autofind_summary,
    print_results,
    print_threshold_results,
    rate_verdict,
    run_baseline_gate,
    run_observability_exports,
    started_at_now,
)
from pywrkr.status_keys import status_code_key, status_code_name, status_label
from pywrkr.streaming import Snapshot, StreamingExporter
from pywrkr.templating import (
    HeaderInjectionError,
    StepPathError,
    TemplateError,
    TemplateFunctions,
    apply_extractors,
    substitute,
    substitute_structure,
)
from pywrkr.terminal import safe_text
from pywrkr.traffic_profiles import RateLimiter

# Re-export aggregate_breakdowns for backward compatibility
__all__ = ["aggregate_breakdowns"]

#: Characters an HTTP client refuses to put in a header. A rendered value
#: carrying one is rejected before it reaches the transport, where the refusal
#: would arrive as a bare ValueError.
_HEADER_CONTROL_CHARS = frozenset("\r\n\0")


@dataclass(frozen=True)
class LiveStats:
    """A snapshot of a run in flight, handed to an ``on_tick`` callback."""

    elapsed: float
    total_requests: int
    total_errors: int
    requests_per_sec: float
    active_users: "int | None" = None


logger = logging.getLogger(__name__)

# The per-request ``[v3]`` / ``[v4]`` lines (-v 3 / -v 4) go to this logger, not
# to ``logger``, so that raising it does not also switch on every other pywrkr
# INFO and DEBUG line.
REQUESTS_LOGGER_NAME = "pywrkr.requests"
request_logger = logging.getLogger(REQUESTS_LOGGER_NAME)
_REQUESTS_LOG_FORMAT = "%(levelname)s [%(name)s] %(message)s"


class _CurrentStderrHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Write to whatever ``sys.stderr`` is at emit time.

    A handler built with ``sys.stderr`` keeps the stream it saw at creation, so
    rich's ``Live`` redirect (which swaps ``sys.stderr``) never catches its lines.
    """

    def __init__(self) -> None:
        logging.Handler.__init__(self)

    @property
    def stream(self):  # type: ignore[override]
        return sys.stderr


def apply_verbosity_logging(verbosity: object) -> None:
    """Make ``-v 3`` / ``-v 4`` reach stderr, and ``-v 0``-``2`` stay silent.

    The per-request detail is logged at DEBUG while the root logger stays at
    WARNING, so without this both levels print nothing. Only the
    ``pywrkr.requests`` logger is raised (DEBUG). It then has its own stderr
    handler (added once) and does not propagate, so a line is never printed
    twice. A lower verbosity undoes all of that, so a second call in the same
    process takes effect and a host's own logging gets the records again.
    """
    from pywrkr.reporting import _install_handler_redaction

    # A non-int cannot come from the CLI (check_verbosity rejects it); the guard
    # keeps a hand-built BenchmarkConfig from raising here.
    detailed = isinstance(verbosity, int) and not isinstance(verbosity, bool) and verbosity >= 3
    if not detailed:
        # Undo a previous -v 3/-v 4 call completely, so a host's own logging
        # (or pytest's caplog) gets these records again by propagation.
        for h in [h for h in request_logger.handlers if isinstance(h, _CurrentStderrHandler)]:
            request_logger.removeHandler(h)
        request_logger.propagate = True
        request_logger.setLevel(logging.NOTSET)
        return
    if not any(isinstance(h, _CurrentStderrHandler) for h in request_logger.handlers):
        handler = _CurrentStderrHandler()
        handler.setFormatter(logging.Formatter(_REQUESTS_LOG_FORMAT))
        request_logger.addHandler(handler)
    # URLs in -v 4 lines carry the target's query secrets: redact them as the
    # main handler does.
    _install_handler_redaction(request_logger.handlers)
    request_logger.propagate = False
    request_logger.setLevel(logging.DEBUG)


# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

# Verbosity level tags used in log messages
_V3_TAG = "[v3]"
_V4_TAG = "[v4]"

# Exception families the default (aiohttp) backend raises for a failed request.
# Each backend supplies its own; this is the fallback for direct callers.
_DEFAULT_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    aiohttp.ClientError,
    asyncio.TimeoutError,
    OSError,
)

# Progress bar rendering
_PROGRESS_BAR_WIDTH = 20
_PROGRESS_FILLED_CHAR = "\u2588"
_PROGRESS_EMPTY_CHAR = "\u2591"

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _build_progress_bar(current: float, total: float) -> tuple[str, float]:
    """Build a text progress bar and return (bar_string, percentage).

    Args:
        current: Current progress value (e.g. elapsed time or completed requests).
        total: Total target value.

    Returns:
        Tuple of (bar_string, percentage) where bar_string is a rendered
        progress bar of ``_PROGRESS_BAR_WIDTH`` characters and percentage is
        clamped to [0, 100].
    """
    pct = min(current / total * 100, 100.0) if total > 0 else 100.0
    bar_filled = int(pct / 100 * _PROGRESS_BAR_WIDTH)
    bar_empty = _PROGRESS_BAR_WIDTH - bar_filled
    filled = _PROGRESS_FILLED_CHAR * bar_filled
    empty = _PROGRESS_EMPTY_CHAR * bar_empty
    return f"[{filled}{empty}]", pct


def _normalize_config_duration(config: BenchmarkConfig) -> float | None:
    """Return the effective duration from config, normalized early.

    Centralizes the ``config.duration`` check so callers don't need to
    repeat the conditional logic.
    """
    if config.duration is not None and config.duration > 0:
        return config.duration
    return None


def _record_step_latency(stats: WorkerStats, step_name: str, latency: float) -> None:
    """Record a latency sample for a named step, with bounded keys.

    If the number of unique step names exceeds ``_MAX_STEP_NAMES``, new
    step names are folded into a catch-all ``[other steps]`` bucket to
    prevent unbounded memory growth from dynamic step names.
    """
    if step_name in stats.step_latencies:
        stats.step_latencies[step_name].append(latency)
    elif len(stats.step_latencies) < _MAX_STEP_NAMES:
        stats.step_latencies[step_name].append(latency)
    else:
        stats.step_latencies["[other steps]"].append(latency)


def _record_step_request(stats: WorkerStats, step_name: str) -> None:
    """Count one attempt at a named step, obeying the same key cap.

    Called wherever ``total_requests`` is incremented for a step, so the step's
    error rate and request rate are taken over attempts: HTTP errors already
    have a latency sample, while a WebSocket failure, a header-injection error
    and a template error have none.
    """
    if step_name in stats.step_requests or len(stats.step_requests) < _MAX_STEP_NAMES:
        stats.step_requests[step_name] += 1
    else:
        stats.step_requests["[other steps]"] += 1


def _record_step_error(stats: WorkerStats, step_name: str) -> None:
    """Attribute one error to a named step, obeying the same key cap."""
    if step_name in stats.step_errors or len(stats.step_errors) < _MAX_STEP_NAMES:
        stats.step_errors[step_name] += 1
    else:
        stats.step_errors["[other steps]"] += 1


def _record_extract_failures(
    stats: WorkerStats,
    failures: list[str],
    step_name: str,
    user_id: int,
    already_counted: bool,
) -> None:
    """Book failed ``extract`` rules into the stats and the error breakdown.

    ``extract_failures`` counts individual rules that produced no value, and
    every one of them gets its own diagnostic key. ``errors`` is left alone when
    the request has already been charged (*already_counted*, e.g. a 4xx), so one
    request is never counted as failed twice.
    """
    stats.extract_failures += len(failures)
    if not already_counted:
        stats.errors += 1
        _record_step_error(stats, step_name)
    first = False
    for failure in failures:
        key = f"ExtractFailure: {failure}"
        stats.error_types[key] += 1
        first = first or stats.error_types[key] == 1
    if first:
        # A response that fails every time would log once per iteration; the
        # first of each key is logged and error_types carries the count.
        logger.warning(
            "Scenario user %d step '%s' extraction failed: %s",
            user_id,
            safe_text(step_name),
            safe_text("; ".join(failures)),
        )


# ---------------------------------------------------------------------------
# Live TUI Dashboard
# ---------------------------------------------------------------------------


class LiveDashboard:
    """Real-time terminal dashboard using rich library."""

    def __init__(
        self,
        all_stats: list[WorkerStats],
        config: BenchmarkConfig,
        start_time: float,
        active_users: ActiveUsers | None = None,
    ) -> None:
        """Initialize the dashboard with stats, config, and timing state."""
        self.all_stats = all_stats
        self.config = config
        self.start_time = start_time
        self.active_users = active_users
        # Highest RPS observed so far, used to normalize the throughput bar so
        # it conveys relative load instead of always rendering full.
        self._peak_rps = 0.0

    def _build_display(
        self,
        pct_pairs: "list[tuple[int, float]] | None" = None,
    ) -> "Panel":  # noqa: F821
        """Build the rich Panel for the current dashboard state.

        ``pct_pairs`` is a pre-computed list of (percentile, value) tuples
        produced by ``compute_percentiles``.  Callers that run the sort in an
        executor pass the result here; passing ``None`` renders a placeholder.
        """
        from rich.markup import escape
        from rich.panel import Panel
        from rich.table import Table

        elapsed = time.monotonic() - self.start_time
        total_req = sum(ws.total_requests for ws in self.all_stats)
        total_err = sum(ws.errors for ws in self.all_stats)
        rps = total_req / elapsed if elapsed > 0 else 0.0
        total_bytes = sum(ws.total_bytes for ws in self.all_stats)
        transfer_rate = total_bytes / elapsed if elapsed > 0 else 0.0
        error_rate = (total_err / total_req * 100) if total_req > 0 else 0.0

        status_codes: dict[int, int] = {}
        for ws in self.all_stats:
            for code, count in ws.status_codes.items():
                status_codes[code] = status_codes.get(code, 0) + count

        if self.config.users:
            mode_str = f"{self.config.users} users, {self.config.duration}s duration"
        elif self.config.num_requests:
            mode_str = f"{self.config.num_requests} requests"
        else:
            mode_str = f"{self.config.duration}s duration"

        duration = _normalize_config_duration(self.config)
        if duration is not None:
            bar, pct = _build_progress_bar(elapsed, duration)
            progress_str = f"Elapsed: {elapsed:.1f}s / {duration:.1f}s  {bar} {pct:.1f}%"
        elif self.config.num_requests:
            total_n = self.config.num_requests
            bar, pct = _build_progress_bar(total_req, total_n)
            progress_str = f"Progress: {total_req}/{total_n}  {bar} {pct:.1f}%"
        else:
            progress_str = f"Elapsed: {elapsed:.1f}s"

        table = Table(show_header=False, show_edge=False, pad_edge=False, box=None)
        table.add_column("key", style="bold cyan", width=16)
        table.add_column("value")

        table.add_row("Target:", escape(loggable_url(self.config.url, keep_query_names=True)))
        table.add_row("Mode:", mode_str)
        table.add_row("", progress_str)
        table.add_row("", "")

        if self.active_users is not None:
            table.add_row("Active Users:", f"{self.active_users.count}")

        table.add_row("Requests:", f"{total_req:,}")
        table.add_row("Errors:", f"{total_err:,} ({error_rate:.1f}%)")
        table.add_row("RPS:", f"{rps:,.1f}")
        table.add_row("Transfer:", f"{format_bytes(transfer_rate)}/s")
        table.add_row("", "")

        if pct_pairs:
            pair_dict = dict(pct_pairs)
            p50 = format_duration(pair_dict.get(50, 0))
            p95 = format_duration(pair_dict.get(95, 0))
            p99 = format_duration(pair_dict.get(99, 0))
            table.add_row("Latency", f"p50: {p50}  p95: {p95}  p99: {p99}")
        else:
            table.add_row("Latency", "(no data yet)")

        table.add_row("", "")

        if status_codes:
            codes_str = "  ".join(
                f"{status_code_name(code)}: {count}" for code, count in sorted(status_codes.items())
            )
            table.add_row("Status Codes:", codes_str)

        max_bar = 24
        if rps > 0:
            # Normalize against the observed peak RPS so the bar reflects
            # current load relative to the run's high-water mark, rather than
            # always rendering full (rps / max(rps, 1) == 1.0 for any rps >= 1).
            self._peak_rps = max(self._peak_rps, rps)
            bar_len = min(max_bar, max(1, int(rps / max(self._peak_rps, 1e-9) * max_bar)))
            bar = "\u2588" * bar_len + "\u2591" * (max_bar - bar_len)
            table.add_row("Throughput:", f"{bar} {rps:.0f} req/s")

        return Panel(table, title="pywrkr Live Dashboard", border_style="green")

    def _sample_percentiles(self) -> "list[tuple[int, float]] | None":
        """Gather all latency samples and compute percentiles.

        Intentionally a plain (non-async) method so it can be dispatched to a
        thread-pool executor, keeping the sort off the asyncio event loop.
        """
        all_latencies: list[float] = []
        for ws in self.all_stats:
            all_latencies.extend(ws.latencies)
        return compute_percentiles(all_latencies) if all_latencies else None

    async def run(self, stop_event: asyncio.Event) -> None:
        """Update the dashboard every 0.5s until stop_event is set."""
        from rich.live import Live

        pct_pairs = None
        with Live(self._build_display(pct_pairs), refresh_per_second=2) as live:
            while not stop_event.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=0.5)
                    break
                pct_pairs = await asyncio.to_thread(self._sample_percentiles)
                live.update(self._build_display(pct_pairs))


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------


def needs_body(config: BenchmarkConfig, step=None) -> bool:
    """Whether this request's response body has to be read.

    ``--no-read-body`` is a request, not an instruction: anything that actually
    inspects the body overrides it, so the flag cannot silently break a scenario
    that depends on response content. Computed once per step rather than per
    request.

    Note what "not reading" costs. ``resp.release()`` returns before the body has
    arrived, so the measured latency stops including receipt of the response --
    which is where the apparent speed-up comes from, not from the avoided
    allocation. See #217 for the measurements.
    """
    if config.read_body:
        return True
    if config.verify_content_length:
        return True
    # -v 3 and above logs response bodies, so it needs them.
    if config.verbosity >= 3:
        return True
    if step is None:
        return False
    if step.extract:
        return True
    # StepAssertions.needs_body already answers this for the assertion rules.
    assertions = getattr(step, "assertions", None)
    return bool(assertions is not None and assertions.needs_body)


def _response_has_body(method: str, status: int) -> bool:
    """Whether a response to *method* with *status* can carry a body (RFC 9110 6.4.1)."""
    return method.upper() != "HEAD" and status >= 200 and status not in (204, 304)


def make_url(url: str, random_param: bool) -> str:
    """Return the URL, optionally appending a unique cache-busting query parameter.

    The cache-busting ``_cb`` parameter is appended to the query component
    (not the raw end of the string), so URLs containing a ``#fragment`` are
    handled correctly: ``_cb`` lands in the query and the fragment is
    preserved.
    """
    if not random_param:
        return url
    parts = urlsplit(url)
    cb = f"_cb={uuid.uuid4().hex}"
    new_query = f"{parts.query}&{cb}" if parts.query else cb
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _build_request_headers(config: BenchmarkConfig) -> dict[str, str]:
    """Build the common request headers from benchmark config.

    Assembles headers from config.headers, adds Basic auth and cookie
    headers if configured. Returns a new dict each call to avoid
    shared mutable state between workers.
    """
    headers = dict(config.headers)
    if config.basic_auth:
        encoded = base64.b64encode(config.basic_auth.encode()).decode()
        headers["Authorization"] = f"Basic {encoded}"
    if config.cookies:
        headers["Cookie"] = "; ".join(config.cookies)
    return headers


# ---------------------------------------------------------------------------
# Shared request execution helper
# ---------------------------------------------------------------------------


class _RequestResult:
    """Result from _execute_request; avoids creating dataclass per request."""

    __slots__ = (
        "latency",
        "status",
        "data_len",
        "error_name",
        "cancelled",
        "body",
        "headers",
        "counted_error",
    )

    def __init__(self) -> None:
        self.latency: float = 0.0
        self.status: int = 0
        self.data_len: int = 0
        self.error_name: str | None = None
        self.cancelled: bool = False
        # Response payload/headers, retained only when capture_response is set
        # (scenario steps with extract rules) so plain benchmarks keep no
        # per-request references alive.
        self.body: bytes | None = None
        self.headers: dict[str, str] | None = None
        # True when this request already contributed to stats.errors, so callers
        # adding their own failure modes do not double-count it.
        self.counted_error: bool = False


#: How many of a step's last requests must go unanswered before autofind says that
#: the target stopped answering. One or two can be the slow tail of a healthy
#: target. With fewer users than this, one for each user is enough: a user waits
#: for its answer, so there cannot be more.
_STALLED_REQUESTS = 3


class StepTail:
    """What happens to the requests in flight when an autofind step ends (#694).

    A plain run shortens their timeout to the time left plus a second and counts
    a ``TimeoutError``. A step cannot: such a request says nothing about a target
    that is allowed to be slower than that. Here they keep the full ``--timeout``
    and get ``grace`` seconds, longer than ``--max-p95``, to be answered. The
    ones still open after that are cut off. They are neither a success nor an
    error, but they are known to be slower than the p95 limit, so the time they
    waited goes into the latency samples.

    One object serves one step; all its users share the event loop.
    """

    __slots__ = ("grace", "over", "cut_waits", "_sent", "_last_answered", "_slowest_answer")

    def __init__(self, max_p95: float, timeout_sec: float) -> None:
        # With a --timeout within the limit nothing needs cutting off: every
        # request ends by itself, at most a second late (aiohttp rounds a timeout
        # of 5s or more up to a whole second of its clock). The last 0.1s puts
        # every wait clearly above the limit.
        self.grace: float = min(max(max_p95, 1.0), timeout_sec + 1.0) + 0.1
        #: Set before the requests still open are cancelled because the grace is
        #: used up. A request cancelled by Ctrl-C is not counted at all.
        self.over: bool = False
        #: How long each request that was cut off had waited.
        self.cut_waits: list[float] = []
        self._sent: int = 0
        self._last_answered: int = 0
        self._slowest_answer: float = 0.0

    def send(self) -> int:
        """Count a request; return its number."""
        self._sent += 1
        return self._sent

    def answered(self, number: int, latency: float) -> None:
        """Request *number* got a response, or an error other than a timeout."""
        self._last_answered = max(self._last_answered, number)
        self._slowest_answer = max(self._slowest_answer, latency)

    def stalled(self, stats: WorkerStats, num_users: int, max_error_rate: float) -> bool:
        """Whether the target seems to have stopped answering, wholly or in part.

        A user waits for its answer, so a target that hangs in the middle of a
        step leaves one open request per user: too few for either gate when many
        fast answers came before them. Two signs give it away:

        * The last requests of the step all went unanswered.
        * Requests were cut off after a longer wait than any answer in the step
          took. Nothing says that they would have been answered, so they must fit
          into the error limit. (After a shorter wait it may be one more slow
          answer, and that is for the p95 limit to judge.)
        """
        if self._sent - self._last_answered >= min(_STALLED_REQUESTS, num_users):
            return True
        lost = sum(wait > self._slowest_answer for wait in self.cut_waits)
        if not lost:
            return False
        return (stats.errors + lost) * 100 / (stats.total_requests + lost) > max_error_rate


async def _execute_request(
    session: "BackendSession",
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    ssl_verify: bool,
    timeout: float,
    stats: WorkerStats,
    config: BenchmarkConfig,
    trace_ctx: dict[str, object] | None,
    expected_length_ref: list[int | None],
    step_name: str | None = None,
    assertions: "StepAssertions | None" = None,
    log_prefix: str = "",
    capture_response: bool = False,
    read_body: bool = True,
    transport_errors: tuple[type[BaseException], ...] = _DEFAULT_TRANSPORT_ERRORS,
    tail: StepTail | None = None,
) -> _RequestResult:
    """Execute a single HTTP request and record stats.

    This is the shared core extracted from worker(), user_worker(), and
    scenario_worker(). Handles: request execution, latency recording, status
    code counting, content-length verification, error handling, and step
    latency tracking.

    The request goes through a :class:`~pywrkr.backends.BackendSession`, so the
    same loop drives HTTP/1.1 and HTTP/2. *transport_errors* comes from the
    backend, since each client library raises its own exception family.

    *read_body* False releases the connection instead of reading, which changes
    what the latency covers -- see :func:`needs_body`. *capture_response* controls
    whether
    the bytes and headers are handed back for scenario variable extraction.
    *tail* is set in an autofind step only.

    Returns a _RequestResult with outcome details.
    """
    result = _RequestResult()
    number = tail.send() if tail is not None else 0
    req_start = time.monotonic()
    try:
        resp = await session.send(
            method, url, headers, body, timeout, trace_ctx, read_body=read_body
        )
        data = resp.body
        latency = time.monotonic() - req_start
        if tail is not None:
            tail.answered(number, latency)
        result.latency = latency
        result.status = resp.status
        result.data_len = len(data)
        if capture_response:
            result.body = data
            result.headers = dict(resp.headers)

        stats.total_requests += 1
        stats.total_bytes += len(data)
        # The client decodes a compressed body before it is measured, so record
        # the encoding: the report must not present the decoded size as network
        # throughput without saying so (#450). A response that carries no body
        # (HEAD, 1xx, 204, 304) may still declare the length or encoding a GET
        # would have, and counts for neither.
        if _response_has_body(method, resp.status):
            # "identity" is the absence of an encoding. The value is the
            # target's text: only a plain coding is kept (#501).
            encoding = normalize_content_encoding(
                header_value(resp.headers, "Content-Encoding") or ""
            )
            if encoding is not None:
                count_content_encoding(stats.content_encodings, encoding)
            # The wire length, when the response states it. A chunked response
            # states nothing, and aiohttp counts the decoded bytes we already
            # have, so those are left out of the sum and counted separately.
            declared_wire = header_value(resp.headers, "Content-Length")
            if declared_wire is not None:
                try:
                    stats.total_wire_bytes += int(declared_wire)
                except ValueError:
                    pass
                else:
                    stats.wire_bytes_responses += 1
        stats.latencies.append(latency)
        if stats.window_latencies is not None:
            stats.window_latencies.append(latency)
        stats.status_codes[status_code_key(resp.status)] += 1
        stats.http_versions[resp.http_version] += 1
        if step_name:
            _record_step_request(stats, step_name)
            _record_step_latency(stats, step_name, latency)

        # Content-length verification (ab -l style).
        #
        # ab's -l only checks that the *declared* Content-Length is
        # consistent across responses; it does NOT require the received
        # body length to equal the declared value. HTTP clients transparently
        # decompress gzip/deflate bodies, so ``len(data)`` is the
        # decompressed size while Content-Length is the on-wire compressed
        # size -- comparing them would flag every compressed response as an
        # error. We therefore compare declared values for consistency only.
        if config.verify_content_length:
            cl = header_value(resp.headers, "Content-Length")
            if cl is not None:
                try:
                    declared = int(cl)
                except (TypeError, ValueError):
                    # Malformed Content-Length header: count it and skip
                    # the comparison rather than letting ValueError escape
                    # and kill the worker.
                    stats.content_length_errors += 1
                else:
                    if expected_length_ref[0] is None:
                        expected_length_ref[0] = declared
                    if declared != expected_length_ref[0]:
                        stats.content_length_errors += 1

        # Assertion checks (scenario mode). Every failed rule gets its own key
        # in the error breakdown, but the request is only counted as one error
        # however many of them broke.
        assertion_failed = False
        if assertions is not None and assertions.any:
            failures = evaluate_assertions(assertions, resp.status, data, resp.headers, latency)
            if failures:
                stats.errors += 1
                assertion_failed = True
                for failure in failures:
                    stats.error_types[failure.key] += 1
                if step_name:
                    _record_step_error(stats, step_name)
                if config.verbosity >= 2:
                    logger.warning(
                        "%sassertion failed: %s",
                        log_prefix,
                        safe_text("; ".join(f.message for f in failures)),
                    )

        # A status that assert_status names is what the step is for.
        expected = assertions is not None and assertions.status == resp.status
        if not assertion_failed and not expected and resp.status >= 400:
            stats.errors += 1
            stats.error_types[f"HTTP {status_label(resp.status)}"] += 1
            result.counted_error = True
            if step_name:
                _record_step_error(stats, step_name)
        else:
            result.counted_error = assertion_failed

        if config.verbosity >= 4:
            request_logger.debug(
                "%s %s %s -> %s (%dB, %s)",
                _V4_TAG,
                safe_text(method),
                safe_text(loggable_url(url)),
                resp.status,
                len(data),
                format_duration(latency),
            )
        elif config.verbosity >= 3:
            request_logger.debug("%s %s", _V3_TAG, resp.status)

    except asyncio.CancelledError:
        result.cancelled = True
        if tail is not None and tail.over:
            waited = time.monotonic() - req_start
            stats.latencies.append(waited)
            if waited < timeout:
                tail.cut_waits.append(waited)
            else:
                # It used its full --timeout; only the client's timer was late.
                stats.total_requests += 1
                stats.errors += 1
                stats.error_types["TimeoutError"] += 1
    except transport_errors as e:
        latency = time.monotonic() - req_start
        if tail is not None and not isinstance(e, asyncio.TimeoutError):
            tail.answered(number, latency)
        result.latency = latency
        error_name = type(e).__name__
        result.error_name = error_name
        result.counted_error = True
        stats.total_requests += 1
        stats.errors += 1
        stats.error_types[error_name] += 1
        stats.latencies.append(latency)
        if stats.window_latencies is not None:
            stats.window_latencies.append(latency)
        if step_name:
            _record_step_request(stats, step_name)
            _record_step_error(stats, step_name)
            # Go through the helper so the error path obeys the same
            # `_MAX_STEP_NAMES` cap as the success path. Appending directly
            # let a long-running benchmark with many distinct error step
            # names grow `step_latencies` without bound.
            _record_step_latency(stats, step_name, latency)
        logger.warning(
            "%sRequest error: %s: %s", log_prefix, error_name, safe_text(_redact_urls(str(e)))
        )

    return result


async def _think_time_wait(
    think: float,
    jitter: float,
    stop_event: asyncio.Event,
) -> bool:
    """Sleep for think time with jitter. Returns True if stop_event was set."""
    if think <= 0 or stop_event.is_set():
        return stop_event.is_set()
    lo = think * (1 - jitter)
    hi = think * (1 + jitter)
    delay = random.uniform(lo, hi)
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay)
        return True  # stop_event was set
    except asyncio.TimeoutError:
        return False  # think time elapsed normally


def _calc_effective_timeout(
    config: BenchmarkConfig,
    start_time: float,
    deadline: float | None = None,
) -> float:
    """Calculate effective request timeout considering remaining duration.

    *deadline* is the run's shared wall-clock deadline (see
    :func:`_run_deadline`); without it the deadline is derived from
    ``config.duration`` and *start_time*.

    Floor the remaining budget at 0.1s on overrun, but never increase
    the configured request timeout.
    """
    if deadline is None and config.duration is not None:
        deadline = start_time + config.duration
    if deadline is not None:
        remaining = deadline - time.monotonic()
        return min(config.timeout_sec, max(0.1, remaining + 1))
    return config.timeout_sec


def _run_deadline(config: BenchmarkConfig, start_time: float) -> float | None:
    """The run's single wall-clock deadline, or None when it has no duration."""
    duration = _normalize_config_duration(config)
    return None if duration is None else start_time + duration


async def _stop_at_deadline(deadline: float, stop_event: asyncio.Event) -> None:
    """Set *stop_event* once the wall clock reaches *deadline*.

    Workers only look at the clock between requests, so a worker parked in a
    rate-limiter sleep or in a slow request would otherwise run past the
    duration. Cancelled when the run ends first.
    """
    delay = deadline - time.monotonic()
    if delay > 0:
        await asyncio.sleep(delay)
    stop_event.set()


async def _cancel_task(task: "asyncio.Task | None") -> None:
    """Cancel *task* (if any) and wait for it to finish."""
    if task is None:
        return
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        _ = await task


# ---------------------------------------------------------------------------
# Workers
# ---------------------------------------------------------------------------


# One reference per configured endpoint per run. Use the scenario path template,
# so generated parameters cannot grow the mapping with every request.
_LengthRefs = defaultdict[tuple[str, str], list[int | None]]


async def worker(
    config: BenchmarkConfig,
    stats: WorkerStats,
    backend: Backend,
    stop_event: asyncio.Event,
    request_counter: RequestCounter | None = None,
    rate_limiter: RateLimiter | None = None,
    deadline: float | None = None,
    run_start: float | None = None,
    length_refs: _LengthRefs | None = None,
) -> None:
    """Async worker coroutine that sends HTTP requests in a loop.

    Executes HTTP requests against the configured URL until the stop condition
    is met (duration elapsed, request count reached, or stop_event set).

    NOTE: user_worker and scenario_worker share this loop skeleton (rate
    limiting, duration tracking, stats recording). Any change to the loop
    logic here must be mirrored in both. Known divergence: rps_timeline is
    batched per-second here but recorded per-request in user_worker /
    scenario_worker (rps_per_second is counted the same way in all three).
    See issue #123 for the consolidation plan.
    """
    logger.debug("Worker starting (target=%s)", loggable_url(config.url))
    start_time = time.monotonic()
    # Seconds are counted from the shared run start when the runner passes it,
    # so every worker indexes the same wall second; a worker started on its own
    # counts from its own start.
    if run_start is None:
        run_start = start_time
    per_second = stats.rps_per_second
    if deadline is None:
        deadline = _run_deadline(config, start_time)
    interval_start = start_time
    interval_count = 0

    req_headers = _build_request_headers(config)
    if length_refs is None:
        length_refs = _LengthRefs(lambda: [None])
    expected_length_ref = length_refs[config.method, config.url]
    read_body = needs_body(config)
    client_timeout = config.timeout_sec

    # Plain mode has no virtual-user identity to isolate, so it keeps the client
    # library's default jar unless cookie sessions were explicitly turned off.
    async with backend.create_session(stats, isolate_cookies=False) as session:
        while not stop_event.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                break

            if request_counter is not None:
                if request_counter.remaining <= 0:
                    break
                request_counter.remaining -= 1

            if rate_limiter is not None:
                allowed = await rate_limiter.acquire(deadline, stop_event)
                if (
                    not allowed
                    or stop_event.is_set()
                    or (deadline is not None and time.monotonic() >= deadline)
                ):
                    # No request was sent: give the claimed slot back.
                    if request_counter is not None:
                        request_counter.remaining += 1
                    break

            if deadline is not None:
                client_timeout = _calc_effective_timeout(config, start_time, deadline)
            request_url = make_url(config.url, config.random_param)
            trace_ctx = {} if config.latency_breakdown else None

            result = await _execute_request(
                session,
                config.method,
                request_url,
                req_headers,
                config.body,
                config.ssl_config.verify,
                client_timeout,
                stats,
                config,
                trace_ctx,
                expected_length_ref,
                read_body=read_body,
                transport_errors=backend.transport_errors,
            )
            if result.cancelled:
                break

            interval_count += 1
            now = time.monotonic()
            _count_second(per_second, now, run_start)
            if now - interval_start >= 1.0:
                stats.rps_timeline.append((interval_start, interval_count))
                interval_start = now
                interval_count = 0

        if interval_count > 0:
            stats.rps_timeline.append((interval_start, interval_count))

    logger.debug(
        "Worker finished: %d requests, %d errors",
        stats.total_requests,
        stats.errors,
    )


async def user_worker(
    user_id: int,
    config: BenchmarkConfig,
    stats: WorkerStats,
    backend: Backend,
    stop_event: asyncio.Event,
    start_time: float,
    active_users: ActiveUsers,
    rate_limiter: RateLimiter | None = None,
    deadline: float | None = None,
    length_refs: _LengthRefs | None = None,
    tail: StepTail | None = None,
) -> None:
    """Simulate a single virtual user with configurable think time.

    NOTE: Shares a loop skeleton with worker and scenario_worker (rate
    limiting, duration tracking, stats recording). Any change to that logic
    must be mirrored across all three. Known divergence: rps_timeline is
    recorded per-request here but batched per-second in worker. See #123.
    """
    logger.debug("User %d starting", user_id)
    if deadline is None:
        deadline = _run_deadline(config, start_time)
    req_headers = _build_request_headers(config)
    if length_refs is None:
        length_refs = _LengthRefs(lambda: [None])
    expected_length_ref = length_refs[config.method, config.url]
    read_body = needs_body(config)
    active_users.count += 1
    client_timeout = config.timeout_sec
    interval_start = start_time
    interval_count = 0
    per_second = stats.rps_per_second

    try:
        # One jar per virtual user: Set-Cookie from this user's responses is
        # replayed only to this user, so N VUs look like N distinct clients.
        async with backend.create_session(stats) as session:
            while not stop_event.is_set():
                if deadline is not None and time.monotonic() >= deadline:
                    break

                # The rate limiter is authoritative whenever present. Previously
                # it was only consulted when think_time == 0, so `-u N --rate R`
                # with the default think_time=1.0 silently ignored --rate.
                # Think time (applied below) is now additive on top of the rate
                # cap rather than overriding it.
                if rate_limiter is not None:
                    allowed = await rate_limiter.acquire(deadline, stop_event)
                    if (
                        not allowed
                        or stop_event.is_set()
                        or (deadline is not None and time.monotonic() >= deadline)
                    ):
                        break

                if deadline is not None and tail is None:
                    client_timeout = _calc_effective_timeout(config, start_time, deadline)
                request_url = make_url(config.url, config.random_param)
                trace_ctx = {} if config.latency_breakdown else None

                result = await _execute_request(
                    session,
                    config.method,
                    request_url,
                    req_headers,
                    config.body,
                    config.ssl_config.verify,
                    client_timeout,
                    stats,
                    config,
                    trace_ctx,
                    expected_length_ref,
                    read_body=read_body,
                    log_prefix=f"User {user_id} ",
                    transport_errors=backend.transport_errors,
                    tail=tail,
                )
                if result.cancelled:
                    break

                interval_count += 1
                now = time.monotonic()
                _count_second(per_second, now, start_time)
                if now - interval_start >= 1.0:
                    stats.rps_timeline.append((interval_start, interval_count))
                    interval_start = now
                    interval_count = 0

                if await _think_time_wait(config.think_time, config.think_time_jitter, stop_event):
                    break

        if interval_count > 0:
            stats.rps_timeline.append((interval_start, interval_count))
    finally:
        active_users.count -= 1
        logger.debug(
            "User %d finished: %d requests, %d errors",
            user_id,
            stats.total_requests,
            stats.errors,
        )


def _encode_body(text: str) -> bytes:
    try:
        return text.encode()
    except UnicodeEncodeError:
        raise TemplateError(
            "the body contains a character that cannot be encoded as UTF-8"
        ) from None


def _prepare_step_body(step_body, headers: dict) -> bytes | None:
    """Serialize a scenario step body and set Content-Type if needed."""
    if step_body is None:
        return None
    if isinstance(step_body, (dict, list)):
        if not any(name.lower() == "content-type" for name in headers):
            headers["Content-Type"] = "application/json"
        return _encode_body(json.dumps(step_body))
    if isinstance(step_body, str):
        return _encode_body(step_body)
    return step_body


def _record_unsendable_step(
    stats: WorkerStats, step_name: str, key: str, reason: object, user_id: int
) -> None:
    """Count one step that was never sent, and log the first of each *key*.

    The error key is fixed and the reason must not quote rendered text, so a
    token in a path cannot reach error_types, the log or a report.
    """
    stats.total_requests += 1
    _record_step_request(stats, step_name)
    _record_step_error(stats, step_name)
    stats.error_types[key] += 1
    stats.errors += 1
    if stats.error_types[key] == 1:
        logger.warning(
            "Scenario user %d step '%s': %s", user_id, safe_text(step_name), safe_text(reason)
        )


# A scheme and authority that are complete before the first placeholder: a "/",
# "?" or "#" ends the authority, so no substituted value can change the host.
_FIXED_AUTHORITY_RE = re.compile(r"(?:wss?|https?)://[^/?#]+[/?#]", re.IGNORECASE)


def _canonical_host(url: str) -> str | None:
    """The host aiohttp would connect to for *url*, in a form that compares.

    Parsed by yarl, which is what ``ws_connect`` uses, so the host checked is the
    host dialled. Returns None when there is no usable host.
    """
    try:
        host = yarl.URL(url).raw_host
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower().removesuffix(".")
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        return host


def _check_ws_url(template: str, url: str, target_url: str | None) -> None:
    """Refuse a rendered ``ws:`` step URL that leaves the run's target host.

    A URL whose scheme and host are literal in the scenario file is the author's
    choice and is not restricted. Otherwise a substituted value can choose where
    the handshake, and the run's credentials, go: it must be ``ws``/``wss`` on
    the host of *target_url*. The port is not checked.

    Raises:
        StepPathError: The URL is not acceptable. The value is not in the message.
    """
    start = template.find("${")
    if start < 0 or _FIXED_AUTHORITY_RE.match(template[:start]):
        return
    # Parsers differ on these, or drop them silently.
    clean = not any(c == "\\" or c.isspace() or not c.isprintable() for c in url)
    try:
        parts = urlsplit(url) if clean else None
    except ValueError:
        parts = None
    if parts is not None and parts.scheme in ("ws", "wss") and "@" not in parts.netloc:
        target = _canonical_host(target_url or "")
        if target is not None and _canonical_host(url) == target:
            return
    raise StepPathError(
        "rendered ws URL must be ws:// or wss:// on the run's target host, without user info"
    )


def _render_step(
    step,
    base_headers: dict[str, str],
    variables: dict[str, str],
    keep_literal: bool,
    rows: "dict[str, dict[str, str]] | None" = None,
    functions: "TemplateFunctions | None" = None,
    target_url: str | None = None,
) -> tuple[str, dict[str, str], bytes | None]:
    """Expand placeholders in one step against the user's current bindings.

    Substitution covers the path, header names and values, and the body (walking
    into JSON object/array bodies so placeholders work at any depth), resolving
    extracted variables, the user's current data rows, and generator functions.

    Returns:
        ``(path, headers, body)`` ready to hand to ``_execute_request``.

    Raises:
        TemplateError: A placeholder cannot be expanded and *keep_literal* is
            False.
        HeaderInjectionError: A rendered header name or value carries a control
            character.
        StepPathError: An HTTP step's rendered path would change the target
            host (it does not start with ``/``, ``?`` or ``#``), or a ``ws``
            step's templated host is not that of *target_url* (see
            ``_check_ws_url``). The value is not in the message.
    """
    path = substitute(step.path, variables, keep_literal, rows, functions)
    if step.is_websocket:
        _check_ws_url(step.path, path, target_url)
    elif not is_same_origin_path(path):
        raise StepPathError()

    headers = dict(base_headers)
    for key, value in step.headers.items():
        name = substitute(key, variables, keep_literal, rows, functions)
        rendered = substitute(value, variables, keep_literal, rows, functions)
        # A header built from a ${var} carries whatever the server put in the
        # response body. A CR or LF in there is a header-injection attempt as
        # far as the HTTP client is concerned, and it says so by raising --
        # which used to kill the whole virtual user.
        if _HEADER_CONTROL_CHARS.intersection(name) or _HEADER_CONTROL_CHARS.intersection(rendered):
            raise HeaderInjectionError(name, key)
        headers[name] = rendered

    # substitute() short-circuits on strings without "${", so this stays cheap
    # for the (common) steps that carry no placeholders at all.
    body = substitute_structure(step.body, variables, keep_literal, rows, functions)

    return path, headers, _prepare_step_body(body, headers)


async def _run_ws_step(
    step,
    ws_url: str,
    headers: dict[str, str],
    session,
    backend: Backend,
    stats: WorkerStats,
    step_name: str,
    user_id: int,
    send: str | None,
    stop_event: asyncio.Event,
    timeout: float,
):
    """Execute one scenario ``ws:`` step against this user's session.

    *timeout* is the step's budget from ``_calc_effective_timeout``, like the one
    an HTTP step gets.
    """
    from pywrkr.websockets import WsStats, WsStepOutcome, execute_ws_step

    client = session.raw_websocket_session()
    if client is None:
        # --http2 selects the httpx backend, which has no WebSocket client.
        # Saying so beats an AttributeError deep in the step loop.
        return WsStepOutcome(
            ok=False, error="WsUnsupportedBackend: ws: steps require the aiohttp backend"
        )

    if stats.ws is None:
        # A scenario measures the whole step, not a handshake or a round trip,
        # and its `total_requests` counts steps like every other step type.
        stats.ws = WsStats(latency_metric="step", primary_metric="steps")

    outcome = await execute_ws_step(
        client,
        ws_url,
        headers,
        send=send,
        expect_contains=step.expect_message_contains,
        hold=step.hold,
        timeout=timeout,
        stats=stats,
        ws_stats=stats.ws,
        stop=stop_event,
        # The step's own scheme decides, not the scenario's base URL: a wss://
        # step under an http:// base still gets --ssl-verify and --ca-bundle.
        ssl_context=backend.ws_ssl_context() if urlsplit(ws_url).scheme == "wss" else None,
    )
    if not outcome.ok:
        logger.warning(
            "Scenario user %d step '%s' failed: %s",
            user_id,
            safe_text(step_name),
            safe_text(outcome.error),
        )
    return outcome


async def scenario_worker(
    user_id: int,
    config: BenchmarkConfig,
    stats: WorkerStats,
    backend: Backend,
    stop_event: asyncio.Event,
    start_time: float,
    active_users: ActiveUsers,
    request_counter: RequestCounter | None = None,
    rate_limiter: RateLimiter | None = None,
    data_runtime: "DataRuntime | None" = None,
    deadline: float | None = None,
    length_refs: _LengthRefs | None = None,
) -> None:
    """Execute a scripted multi-step scenario in a loop.

    *data_runtime* is shared by every virtual user: one row cursor per data set,
    so ``unique`` really is unique across users, plus the run's generator
    functions, so ``counter()`` is monotonic across the run. Each iteration draws
    one row per data set; when a consuming data set runs dry this user stops
    instead of replaying stale rows.

    Variables extracted by a step's ``extract`` rules are bound in a dict that
    is private to this coroutine (i.e. per virtual user) and cleared at the top
    of every iteration, so tokens never leak between users and each iteration
    starts from the same known state. Cookies get the same treatment through a
    per-VU jar, which ``session: fresh_per_iteration`` additionally empties
    between iterations.

    NOTE: Shares a loop skeleton with worker and user_worker (rate limiting,
    duration tracking, stats recording). Any change to that logic must be
    mirrored across all three. Known divergence: rps_timeline is recorded
    per-request here but batched per-second in worker. See #123.
    """
    logger.debug("Scenario user %d starting", user_id)
    if deadline is None:
        deadline = _run_deadline(config, start_time)
    scenario = config.scenario
    if not scenario:
        return

    base_headers = _build_request_headers(config)
    parsed = urlparse(config.url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    if length_refs is None:
        length_refs = _LengthRefs(lambda: [None])
    client_timeout = config.timeout_sec
    interval_start = start_time
    interval_count = 0
    per_second = stats.rps_per_second

    def record_throughput() -> None:
        """Bucket each completed attempt, including failures before a send."""
        nonlocal interval_start, interval_count
        interval_count += 1
        now = time.monotonic()
        _count_second(per_second, now, start_time)
        if now - interval_start >= 1.0:
            stats.rps_timeline.append((interval_start, interval_count))
            interval_start = now
            interval_count = 0

    # Per-VU correlation scope; reset at the start of every iteration.
    variables: dict[str, str] = {}
    keep_literal = scenario.on_template_error == "keep_literal"
    abort_on_extract_failure = scenario.on_extract_failure == "abort_iteration"
    fresh_session_per_iteration = scenario.session == "fresh_per_iteration"
    runtime = data_runtime if data_runtime is not None else DataRuntime.for_feeders(scenario.data)

    active_users.count += 1
    try:
        async with backend.create_session(stats) as session:
            while not stop_event.is_set():
                rows = runtime.next_rows()
                if rows is None:
                    logger.info(
                        "Scenario user %d stopping: data set(s) %s exhausted",
                        user_id,
                        ", ".join(runtime.exhausted_feeders) or "unknown",
                    )
                    return
                variables.clear()
                if fresh_session_per_iteration:
                    session.clear_cookies()
                iteration_aborted = False
                # Every attempted step is one request in total_requests and, if
                # it failed, one error. So errors == total_requests exactly when
                # no attempt succeeded. The dedicated counters (extract_failures,
                # template_errors, error_types) still record every occurrence.
                # Think time of the step the iteration reached, reused to pace a
                # retry after an abort.
                pace = 0.0
                for step in scenario.steps:
                    if stop_event.is_set():
                        break

                    if deadline is not None and time.monotonic() >= deadline:
                        return

                    if request_counter is not None:
                        if request_counter.remaining <= 0:
                            return
                        request_counter.remaining -= 1

                    # Honor --rate in scenario mode too. Without this the rate
                    # limiter is built and the banner advertises it, but it is
                    # never consulted, so --rate was silently ignored for every
                    # scenario run.
                    if rate_limiter is not None:
                        allowed = await rate_limiter.acquire(deadline, stop_event)
                        if (
                            not allowed
                            or stop_event.is_set()
                            or (deadline is not None and time.monotonic() >= deadline)
                        ):
                            if request_counter is not None:
                                request_counter.remaining += 1
                            return

                    if deadline is not None:
                        client_timeout = _calc_effective_timeout(config, start_time, deadline)

                    step_name = step.name or default_step_name(step.method, step.path)
                    # 0 is a value and means no pause; only None is "not set".
                    think = step.think_time if step.think_time is not None else scenario.think_time
                    if think is None:
                        think = config.think_time
                    pace = think

                    try:
                        step_path, req_headers, body = _render_step(
                            step,
                            base_headers,
                            variables,
                            keep_literal,
                            rows,
                            runtime.functions,
                            target_url=config.url,
                        )
                        send = step.send
                        if step.is_websocket and send is not None:
                            send = substitute(
                                send, variables, keep_literal, rows, runtime.functions
                            )
                    except TemplateError as exc:
                        # An attempted step that never reached the wire still
                        # counts as a request, so errors <= total_requests.
                        stats.total_requests += 1
                        _record_step_request(stats, step_name)
                        _record_step_error(stats, step_name)
                        stats.template_errors += 1
                        template_key = f"TemplateError: {exc}"
                        stats.error_types[template_key] += 1
                        stats.errors += 1
                        record_throughput()
                        if stats.error_types[template_key] == 1:
                            logger.warning(
                                "Scenario user %d step '%s' template error: %s",
                                user_id,
                                safe_text(step_name),
                                safe_text(exc),
                            )
                        iteration_aborted = True
                        break
                    except HeaderInjectionError as exc:
                        # Abort this iteration like a template error: the
                        # request is unsendable. The user lives on and its next
                        # iteration still carries load.
                        stats.total_requests += 1
                        _record_step_request(stats, step_name)
                        _record_step_error(stats, step_name)
                        key = f"HeaderInjection: {exc.template}"
                        stats.error_types[key] += 1
                        stats.errors += 1
                        record_throughput()
                        if stats.error_types[key] == 1:
                            # Every iteration hits the same bad header, so log
                            # the first and let error_types carry the count --
                            # a soak would otherwise emit thousands of copies.
                            logger.warning(
                                "Scenario user %d step '%s': %s",
                                user_id,
                                safe_text(step_name),
                                safe_text(exc),
                            )
                        iteration_aborted = True
                        break
                    except StepPathError as exc:
                        # The rendered path or ws URL would move the request
                        # to another host. Same handling as a header injection: one
                        # counted error, the iteration ends, the user lives on.
                        # The key is fixed: the value may hold a token.
                        _record_unsendable_step(stats, step_name, "StepPathError", exc, user_id)
                        record_throughput()
                        iteration_aborted = True
                        break

                    if step.is_websocket:
                        # A ws: step carries an absolute URL, so it does not get
                        # the scenario's base_url prepended, and it opens its
                        # socket on this user's own session -- which is what
                        # carries the cookies an earlier login step set.
                        errors_before_ws = stats.errors
                        outcome = await _run_ws_step(
                            step,
                            step_path,
                            req_headers,
                            session,
                            backend,
                            stats,
                            step_name,
                            user_id,
                            send,
                            stop_event,
                            client_timeout,
                        )
                        if not outcome.ok:
                            stats.total_requests += 1
                            _record_step_request(stats, step_name)
                            _record_step_error(stats, step_name)
                            if not outcome.hold_failed:
                                stats.error_types[outcome.error or "WsError"] += 1
                            elif step.extract:
                                # The reader recorded the cause. Retain extraction
                                # diagnostics for the reply received before the hold.
                                _, failures = apply_extractors(step.extract, outcome.body, {})
                                if failures:
                                    _record_extract_failures(
                                        stats, failures, step_name, user_id, already_counted=True
                                    )
                            # A handshake failure is already counted in
                            # stats.errors by the ws layer; charge the
                            # attempt once, not twice.
                            if stats.errors == errors_before_ws:
                                stats.errors += 1
                            record_throughput()
                            if outcome.cancelled:
                                return
                            iteration_aborted = True
                            break
                        stats.total_requests += 1
                        record_throughput()
                        _record_step_request(stats, step_name)
                        _record_step_latency(stats, step_name, outcome.latency)
                        stats.latencies.append(outcome.latency)
                        if stats.window_latencies is not None:
                            stats.window_latencies.append(outcome.latency)
                        if step.extract:
                            values, failures = apply_extractors(step.extract, outcome.body, {})
                            variables.update(values)
                            if failures:
                                _record_extract_failures(
                                    stats,
                                    failures,
                                    step_name,
                                    user_id,
                                    stats.errors > errors_before_ws,
                                )
                                iteration_aborted = abort_on_extract_failure
                        if outcome.cancelled:
                            return
                        if iteration_aborted:
                            break
                        if await _think_time_wait(think, config.think_time_jitter, stop_event):
                            return
                        continue

                    try:
                        request_url = make_url(f"{base_url}{step_path}", config.random_param)
                    except ValueError:
                        # Defensive guard: the same-origin check above makes this
                        # unreachable in normal use. urlsplit refuses some rendered
                        # values (an unbalanced "["). Count it rather than end the
                        # virtual user. The message is not kept: it can quote the value.
                        _record_unsendable_step(
                            stats, step_name, "InvalidURL", "the request URL is not valid", user_id
                        )
                        record_throughput()
                        iteration_aborted = True
                        break

                    # Fresh dict per request so TraceConfig callbacks don't
                    # bleed timing from the previous step into this one.
                    trace_ctx = {} if config.latency_breakdown else None

                    result = await _execute_request(
                        session,
                        step.method,
                        request_url,
                        req_headers,
                        body,
                        config.ssl_config.verify,
                        client_timeout,
                        stats,
                        config,
                        trace_ctx,
                        length_refs[step.method, step.path],
                        step_name=step_name,
                        assertions=step.assertions,
                        log_prefix=f"Scenario user {user_id} step '{safe_text(step_name)}' ",
                        capture_response=bool(step.extract),
                        read_body=needs_body(config, step),
                        transport_errors=backend.transport_errors,
                    )
                    if result.cancelled:
                        return

                    record_throughput()

                    if step.extract:
                        if result.error_name is None:
                            values, failures = apply_extractors(
                                step.extract, result.body, result.headers
                            )
                            variables.update(values)
                            if failures:
                                _record_extract_failures(
                                    stats, failures, step_name, user_id, result.counted_error
                                )
                                iteration_aborted = abort_on_extract_failure
                        else:
                            # The request itself failed, so there is no response
                            # to extract from and the transport error is already
                            # counted. Skip the rest of the iteration so later
                            # steps do not run without their variables.
                            iteration_aborted = abort_on_extract_failure

                    if iteration_aborted:
                        break

                    if await _think_time_wait(think, config.think_time_jitter, stop_event):
                        return

                if iteration_aborted and not stop_event.is_set():
                    # Pace the retry like a completed iteration, and always yield
                    # at least once: an iteration that aborts before sending
                    # anything would otherwise monopolise the event loop when
                    # there is no think time.
                    await asyncio.sleep(0)
                    if await _think_time_wait(pace, config.think_time_jitter, stop_event):
                        return

    finally:
        if interval_count > 0:
            stats.rps_timeline.append((interval_start, interval_count))
        active_users.count -= 1
        logger.debug(
            "Scenario user %d finished: %d requests, %d errors",
            user_id,
            stats.total_requests,
            stats.errors,
        )


async def show_progress(
    start: float,
    duration: float | None,
    total_requests: int | None,
    all_stats: list[WorkerStats],
    stop: asyncio.Event,
    active_users: ActiveUsers | None = None,
    on_tick: "Callable[[LiveStats], None] | None" = None,
    silent: bool = False,
) -> None:
    """Display a text-based progress line during benchmark execution.

    *on_tick* receives a :class:`LiveStats` snapshot once a second, which is how
    a library caller subscribes to progress. *silent* suppresses the terminal
    line, so a library run writes nothing to stdout.
    """
    while not stop.is_set():
        # Wait up to 1s but wake immediately when stop is set, so the task
        # exits promptly instead of finishing a full sleep after the run ends.
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=1)
            break
        elapsed = time.monotonic() - start
        total_req = sum(ws.total_requests for ws in all_stats)
        total_err = sum(ws.errors for ws in all_stats)
        rps = total_req / elapsed if elapsed > 0 else 0

        if on_tick is not None:
            # A caller-supplied callback must never take the run down with it.
            try:
                on_tick(
                    LiveStats(
                        elapsed=elapsed,
                        total_requests=total_req,
                        total_errors=total_err,
                        requests_per_sec=rps,
                        active_users=active_users.count if active_users is not None else None,
                    )
                )
            except Exception:
                logger.exception("on_tick callback raised; continuing the run")

        if silent:
            continue

        users_str = ""
        if active_users is not None:
            users_str = f" | {active_users.count:>5} users"

        if duration is not None:
            _, pct = _build_progress_bar(elapsed, duration)
            sys.stdout.write(
                f"\r  [{pct:5.1f}%] {total_req:>8} requests "
                f"| {rps:>8.1f} req/s | {total_err} errors{users_str} "
            )
        elif total_requests is not None:
            _, pct = _build_progress_bar(total_req, total_requests)
            sys.stdout.write(
                f"\r  [{pct:5.1f}%] {total_req:>8}/{total_requests} requests "
                f"| {rps:>8.1f} req/s | {total_err} errors{users_str} "
            )
        sys.stdout.flush()
    if not silent:
        sys.stdout.write("\r" + " " * 80 + "\r")
        sys.stdout.flush()


# ---------------------------------------------------------------------------
# Shared runner helpers
# ---------------------------------------------------------------------------


def _create_streaming_exporter(
    config: BenchmarkConfig,
    all_stats: list[WorkerStats],
    start_time: float,
    *,
    active_users: "ActiveUsers | None" = None,
    rate_limiter: "RateLimiter | None" = None,
    on_snapshot: Callable[[Snapshot], None] | None = None,
) -> "StreamingExporter | None":
    """Build the streaming exporter, or None when nothing asked for one.

    *on_snapshot* is how a distributed worker forwards its interval snapshots
    to the master. It is its own reason to sample, so an exporter is built for
    it even with no OTel/Prometheus endpoint configured -- and it asks for the
    raw samples the master needs, since percentiles cannot be merged across
    nodes by averaging them.
    """
    if not config.export_interval:
        return None
    if not (config.otel_endpoint or config.prom_remote_write) and on_snapshot is None:
        return None
    exporter = StreamingExporter(
        config,
        all_stats,
        config.export_interval,
        active_users=active_users,
        rate_limiter=rate_limiter,
        start_time=start_time,
        keep_samples=on_snapshot is not None,
    )
    if on_snapshot is not None:

        def _forward(snapshot: Snapshot) -> bool:
            on_snapshot(snapshot)
            return True

        exporter.add_sink(_forward)
    return exporter


def _create_rate_limiter(config: BenchmarkConfig, duration: float | None) -> RateLimiter | None:
    """Create a rate limiter from config, or None if rate limiting is disabled."""
    if config.rate is None:
        return None
    ramp_duration = duration if config.rate_ramp is not None else None
    return RateLimiter(
        rate=config.rate,
        end_rate=config.rate_ramp,
        ramp_duration=ramp_duration,
        traffic_profile=config.traffic_profile,
        duration=duration,
        shard=config.rate_shard,
    )


def _create_progress_task(
    config: BenchmarkConfig,
    all_stats: list[WorkerStats],
    start_time: float,
    stop_event: asyncio.Event,
    *,
    duration: float | None = None,
    num_requests: int | None = None,
    active_users: ActiveUsers | None = None,
    quiet: bool = False,
    on_tick: "Callable[[LiveStats], None] | None" = None,
) -> asyncio.Task:
    """Create the progress display or live dashboard task."""
    if quiet and on_tick is None:

        async def _wait_stop(stop):
            await stop.wait()

        return asyncio.create_task(_wait_stop(stop_event))

    if quiet:
        # Silent, but still driving the caller's callback.
        return asyncio.create_task(
            show_progress(
                start_time,
                duration,
                num_requests,
                all_stats,
                stop_event,
                active_users,
                on_tick=on_tick,
                silent=True,
            )
        )

    if config.live_dashboard and RICH_AVAILABLE:
        dashboard = LiveDashboard(all_stats, config, start_time, active_users)
        return asyncio.create_task(dashboard.run(stop_event))

    if config.live_dashboard and not RICH_AVAILABLE:
        logger.warning("--live requires 'rich' package. Install with: pip install pywrkr[tui]")
        logger.warning("Falling back to standard progress display.")

    return asyncio.create_task(
        show_progress(
            start_time,
            duration,
            num_requests,
            all_stats,
            stop_event,
            active_users,
            on_tick=on_tick,
        )
    )


#: How long workers get to finish an in-flight request after a stop is
#: requested, before they are cancelled. Ctrl-C used to wait out the full
#: --timeout (30s by default) on every request still on the wire.
_STOP_GRACE_SECONDS = 2.0


def _task_outcome(task: asyncio.Task) -> object:
    """The task's result or its exception, the way ``gather`` reports them."""
    if task.cancelled():
        return asyncio.CancelledError()
    exc = task.exception()
    return exc if exc is not None else task.result()


async def _wait_for_tail(pending: set[asyncio.Task], tail: StepTail, interrupt: Interrupt) -> None:
    """Give the last requests of an autofind step their grace.

    Sets ``tail.over`` unless a signal ended the wait.
    """
    answered = asyncio.ensure_future(asyncio.wait(pending))
    signalled = asyncio.ensure_future(interrupt.interrupted.wait())
    try:
        await asyncio.wait(
            {answered, signalled}, timeout=tail.grace, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        await _cancel_task(answered)
        await _cancel_task(signalled)
    tail.over = not interrupt.interrupted.is_set()


async def _await_workers(
    tasks: list[asyncio.Task],
    stop_event: asyncio.Event,
    timeout_sec: float,
    force_event: "asyncio.Event | None" = None,
    tail: StepTail | None = None,
    interrupt: "Interrupt | None" = None,
) -> list[object]:
    """Wait for the workers, cancelling stragglers once a stop is requested.

    Workers only notice *stop_event* between requests, so a run against a slow
    or hung target used to sit until every in-flight request reached
    ``timeout_sec``. Once the stop is requested they get a bounded grace period
    to land what is already on the wire, and are cancelled after that --
    ``_execute_request`` turns that cancellation into ``result.cancelled``
    rather than an error, so nothing is miscounted.

    A second signal sets *force_event* and skips the grace entirely.

    An autofind step passes its *tail*. When its deadline ends it, the grace is
    the tail's; a signal, before the deadline or after it, starts the normal one.
    """
    pending = {t for t in tasks if not t.done()}
    waiters = [asyncio.ensure_future(stop_event.wait())]
    if force_event is not None:
        waiters.append(asyncio.ensure_future(force_event.wait()))
    try:
        while pending and not any(w.done() for w in waiters):
            done, _ = await asyncio.wait(
                pending.union(waiters), return_when=asyncio.FIRST_COMPLETED
            )
            pending -= done

        if pending and tail is not None and interrupt is not None:
            await _wait_for_tail(pending, tail, interrupt)
            pending = {t for t in pending if not t.done()}

        if pending:
            forced = (force_event is not None and force_event.is_set()) or (
                tail is not None and tail.over
            )
            grace = 0.0 if forced else max(0.0, min(timeout_sec, _STOP_GRACE_SECONDS))
            if grace > 0:
                # A second signal during the grace period ends it at once.
                grace_end = time.monotonic() + grace
                while pending and not (force_event is not None and force_event.is_set()):
                    remaining = grace_end - time.monotonic()
                    if remaining <= 0:
                        break
                    watch = pending.union(waiters[1:])
                    done, _ = await asyncio.wait(
                        watch, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                    )
                    pending -= done
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending)
    finally:
        for waiter in waiters:
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                _ = await waiter

    return [_task_outcome(task) for task in tasks]


async def _finalize_run(
    tasks: list[asyncio.Task],
    stop_event: asyncio.Event,
    progress_task: asyncio.Task,
    backend: Backend,
    all_stats: list[WorkerStats],
    start_time: float,
    config: BenchmarkConfig,
    rate_limiter: RateLimiter | None,
    concurrency: int,
    *,
    quiet: bool = False,
    on_complete: "Callable[[WorkerStats, float, int], None] | None" = None,
    streaming: "StreamingExporter | None" = None,
    force_event: "asyncio.Event | None" = None,
    deadline_task: "asyncio.Task | None" = None,
    started_at: str | None = None,
    interrupt: "Interrupt | None" = None,
    tail: StepTail | None = None,
) -> tuple[WorkerStats, int]:
    """Await workers, merge stats, print results, and evaluate thresholds.

    *interrupt* says whether a signal (not the run's own deadline) cut the run
    short: it is read once the workers have stopped, reported as ``interrupted``
    and combined into the exit code as 130.

    *on_complete* receives ``(stats, actual_duration, concurrency)`` — the exact
    numbers this run reported with, so a library caller can build the same
    result the CLI prints rather than re-deriving the duration.
    """
    crashed_workers = 0
    interrupted = False
    try:
        results = await _await_workers(
            tasks, stop_event, config.timeout_sec, force_event, tail, interrupt
        )
        # Refusing the next slot can leave a timed run idle well before its
        # deadline. Keep measuring until the deadline or an interrupt. A count
        # cap ends workers without exhausting the schedule.
        if deadline_task is not None and rate_limiter is not None and rate_limiter.exhausted:
            await stop_event.wait()
        # Read here, not from stop_event: the deadline sets that too, and a run
        # that reached its -d is a complete run.
        interrupted = interrupt is not None and interrupt.interrupted.is_set()
        # Sample end_time immediately after the workers finish, BEFORE tearing
        # down the progress task. The progress/dashboard task sleeps in ~1s
        # increments, so awaiting it can block up to ~1s past the real end of
        # load, which would inflate the reported duration and deflate RPS.
        end_time = time.monotonic()
        await _cancel_task(deadline_task)

        # Surface (rather than silently swallow) any unexpected worker crash.
        # _execute_request only catches network errors; any other exception
        # escaping a worker would otherwise be discarded here, masking dropped
        # load as a clean, successful run.
        for i, r in enumerate(results):
            if isinstance(r, BaseException) and not isinstance(r, asyncio.CancelledError):
                crashed_workers += 1
                logger.error("Worker %d crashed: %s: %s", i, type(r).__name__, _redact_urls(str(r)))

        # Signal all workers to stop before accessing shared stats to avoid
        # race conditions where a still-running worker mutates stats during merge.
        stop_event.set()
        _ = await progress_task
    finally:
        # Cancellation-safe teardown: ensure the progress/dashboard task is
        # always stopped (it loops on `while not stop.is_set()`), even if this
        # coroutine is cancelled while awaiting gather above.
        stop_event.set()
        await _cancel_task(deadline_task)
        if not progress_task.done():
            progress_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                _ = await progress_task
        await backend.aclose()

    streaming_errors: list[dict[str, str]] = []
    if streaming is not None:
        # Emits a final snapshot, so a run cut short by SIGINT still leaves its
        # last state in the TSDB.
        await streaming.aclose()
        # Closed, so the counts are final. A push that failed mid-run is a
        # failed export even if the closing push got through.
        streaming_errors = streaming.export_errors()

    actual_duration = end_time - start_time
    merged = merge_stats(all_stats)
    # The limiter's own send span: the window a -n rate run is judged over, and
    # what a distributed worker reports to its master.
    merged.rate_span = rate_limiter.send_span() if rate_limiter is not None else None
    merged.crashed_workers = crashed_workers
    merged.rps_per_second = fit_rps_per_second(
        merged.rps_per_second, rps_slot_duration(config.duration, actual_duration)
    )
    logger.debug(
        "Merged stats from %d workers: %d total requests, %d latency samples, %d breakdown samples",
        len(all_stats),
        merged.total_requests,
        len(merged.latencies),
        len(merged.breakdowns),
    )

    # Observability exports run first so a failure can be shown in the report
    # footer and recorded in --json. The report is still printed in full.
    # Off the loop thread: these do synchronous HTTP with a 10s timeout each,
    # and _finalize_run is a coroutine. Blocking here stalls the streaming
    # exporter and, in distributed mode, the worker connections that the same
    # loop is still servicing.
    final_errors = await asyncio.to_thread(
        run_observability_exports, merged, actual_duration, concurrency, config, rate_limiter
    )
    export_errors = streaming_errors + final_errors
    # Library callers (api.arun) read this; the CLI reads the return value.
    config._export_errors = export_errors  # type: ignore[attr-defined]

    # Evaluated once: the verdicts the JSON records are the ones that gate the
    # exit code, and the latency list is sorted only here.
    th_results = (
        evaluate_thresholds(config.thresholds, merged, actual_duration)
        if config.thresholds
        else None
    )
    # Read before print_results writes --json: a baseline glob must not match this run.
    preloaded = preload_baseline(config)
    outputs_ok = True
    if not quiet:
        outputs_ok = print_results(
            merged,
            actual_duration,
            concurrency,
            start_time,
            config,
            rate_limiter,
            started_at=started_at,
            export_errors=export_errors,
            interrupted=interrupted,
            threshold_results=th_results,
        )
        summary = streaming.summary() if streaming is not None else None
        if summary:
            print(f"\n  {summary}", file=sys.stdout)
    if streaming is not None and not streaming.all_delivered:
        logger.warning(
            "Streaming export incomplete: %d failed, %d never delivered, %d dropped. "
            "The collector was unreachable or could not keep up.",
            streaming.failed,
            streaming.undelivered,
            streaming.dropped,
        )

    codes: list[int] = []
    if th_results is not None:
        if not quiet:
            print_threshold_results(
                th_results,
                file=sys.stdout,
                known_steps=merged.step_requests.keys() | merged.step_latencies.keys(),
                target=f"{config.method} {loggable_url(config.url, keep_query_names=True)}",
            )
        if any(not passed for _, _, passed in th_results):
            codes.append(EXIT_THRESHOLD)

    # Baseline gate. Precedence among the gates is decided once, in
    # combine_exit_codes: threshold (2) > regression (3) > failed (1) > export (4).
    codes.append(
        run_baseline_gate(
            merged,
            actual_duration,
            concurrency,
            config,
            rate_limiter,
            started_at=started_at,
            interrupted=interrupted,
            failure=None if outputs_ok else "an output file could not be written",
            preloaded=preloaded,
        )
    )

    # No threshold needed: a run in which every request failed never reached
    # the target, so a CI gate must not see it as a pass.
    if all_requests_failed(merged):
        logger.warning(
            "Every request to %s failed (%d/%d); exiting non-zero.",
            loggable_url(config.url),
            merged.errors,
            merged.total_requests,
        )
        codes.append(EXIT_FAILED)

    # A crashed worker means load/data was silently dropped.
    if merged.crashed_workers:
        codes.append(EXIT_FAILED)

    # --fail-on-rate: the run carried less load than asked for, so the numbers
    # describe a load that was never applied. Off unless the caller opts in —
    # combine_exit_codes puts a threshold breach (2) above it, so a specific SLO
    # verdict still wins. The assessment is shared with the report and the JSON,
    # so the number that fails the run is the number on screen (#451).
    rate_check = rate_verdict(
        config,
        merged.total_requests,
        actual_duration,
        interrupted=interrupted,
        send_span=merged.rate_span,
    )
    if rate_check is not None and rate_check.floor_failed:
        logger.error(
            "Achieved %.2f rps of the %.2f %starget, below the --fail-on-rate %s%% floor.",
            rate_check.achieved_rps,
            rate_check.target_rps,
            "average " if rate_check.target_rps != config.rate else "",
            f"{rate_check.fail_on_rate:g}",
        )
        codes.append(EXIT_FAILED)

    # An unwritable --json/--csv/--html-report was reported by print_results;
    # it fails the run only after the gates above have had their say.
    if not outputs_ok:
        codes.append(EXIT_FAILED)

    # A dead collector is the weakest signal: it ranks below every verdict about
    # the target, so it only decides the exit code of an otherwise clean run.
    if export_errors:
        codes.append(EXIT_EXPORT_FAILED)
    # Outranks every verdict above: the numbers are partial, so a pass means
    # nothing, and a caller must see that the run was cut short.
    if interrupted:
        codes.append(EXIT_INTERRUPTED)
    exit_code = combine_exit_codes(*codes)

    if on_complete is not None:
        on_complete(merged, actual_duration, concurrency)

    return merged, exit_code


# ---------------------------------------------------------------------------
# Main benchmark runner
# ---------------------------------------------------------------------------


async def run_benchmark(
    config: BenchmarkConfig,
    *,
    on_tick: "Callable[[LiveStats], None] | None" = None,
    install_signal_handlers: bool = True,
    on_complete: "Callable[[WorkerStats, float, int], None] | None" = None,
    on_snapshot: Callable[[Snapshot], None] | None = None,
    interrupt: "Interrupt | None" = None,
) -> tuple[WorkerStats, int]:
    """Run a fixed-concurrency benchmark and return merged stats with exit code.

    Creates N worker tasks distributed across thread groups, each sharing a
    connection pool via aiohttp.TCPConnector. Supports duration-based and
    request-count modes, with optional rate limiting and live dashboard.

    Args:
        config: Full benchmark configuration including URL, concurrency,
            duration/request count, and output options.

    Returns:
        Tuple of (merged_stats, exit_code) where exit_code is 0 for success
        or 2 if any SLO threshold was breached.

    Raises:
        No exceptions are raised to the caller. Network errors, timeouts,
        and HTTP errors are captured in WorkerStats.

    Concurrency notes:
        Workers are distributed across thread groups. Each group shares a
        TCPConnector with a connection limit equal to the number of workers
        in that group. A SIGINT/SIGTERM sets a stop_event that all workers
        check between requests; the run then reports what it measured and
        exits 130. Pass *interrupt* to share one signal state (and one set of
        handlers, which the caller installs) across several runs; without it
        the run installs its own handlers unless *install_signal_handlers* is
        False.
    """
    if interrupt is None:
        # No shared state from a caller: this run owns its signal handlers (unless
        # a library caller asked for none) and tears them down when it ends.
        own_interrupt = Interrupt()
        uninstall = own_interrupt.install() if install_signal_handlers else None
        try:
            return await run_benchmark(
                config,
                on_tick=on_tick,
                install_signal_handlers=False,
                on_complete=on_complete,
                on_snapshot=on_snapshot,
                interrupt=own_interrupt,
            )
        finally:
            if uninstall is not None:
                uninstall()
    # Sub-runs (distributed workers, autofind steps) and library callers set
    # _quiet: they own the reporting, so this one stays silent.
    quiet = getattr(config, "_quiet", False)

    mode_str = (
        f"{config.num_requests} requests" if config.num_requests else f"{config.duration}s duration"
    )
    logger.info("Running benchmark: %s", loggable_url(config.url))
    logger.info(
        "  %d worker groups, %d connections, %s", config.threads, config.connections, mode_str
    )
    logger.info(
        "  Method: %s, Timeout: %ss, Keep-Alive: %s",
        config.method,
        config.timeout_sec,
        "yes" if config.keepalive else "no",
    )
    if config.rate is not None:
        rate_str = f"{config.rate:,.0f} req/s"
        if config.rate_ramp is not None:
            rate_str += f" -> {config.rate_ramp:,.0f} req/s (ramp)"
        logger.info("  Rate Limit: %s", rate_str)
    if config.random_param:
        logger.info("  Cache-Buster: random _cb= parameter per request")
    if config.basic_auth:
        logger.info("  Auth: Basic (user=%s)", config.basic_auth.split(":")[0])
    if config.cookies:
        logger.info("  Cookies: %d", len(config.cookies))
    logger.info("")

    # Per run, because the run's own deadline sets stop_event too and that is not
    # an interrupt. The relay copies a signal onto them.
    stop_event = asyncio.Event()
    force_event = asyncio.Event()

    rate_limiter = _create_rate_limiter(config, config.duration)

    # Distribute connections across worker groups. Do NOT floor the per-group
    # size to 1: with the old `max(1, ...)` floor, when connections < threads
    # every group still got at least 1 worker PLUS the remainder was added,
    # over-provisioning workers (e.g. -c 1 -t 4 spawned 5 workers). The empty
    # groups are skipped below, so this yields exactly `connections` workers.
    conns_per_group = config.connections // config.threads
    remainder = config.connections % config.threads

    # Shared counter for request-count mode
    request_counter: RequestCounter | None = None
    if config.num_requests is not None:
        request_counter = RequestCounter(config.num_requests)

    all_stats: list[WorkerStats] = []
    tasks = []
    start_time = time.monotonic()
    started_at = started_at_now()
    deadline = _run_deadline(config, start_time)
    # One runtime for the whole run so row cursors and counters are shared.
    data_runtime = DataRuntime.for_feeders(config.scenario.data if config.scenario else None)
    length_refs = _LengthRefs(lambda: [None])

    backend = create_backend(config, config.connections)

    # Log actual worker distribution across groups
    group_sizes = []
    for i in range(config.threads):
        n_conns = conns_per_group + (1 if i < remainder else 0)
        if n_conns == 0:
            continue
        group_sizes.append(n_conns)

        for j in range(n_conns):
            ws = WorkerStats()
            all_stats.append(ws)
            if config.scenario:
                _active = ActiveUsers()
                tasks.append(
                    asyncio.create_task(
                        scenario_worker(
                            j,
                            config,
                            ws,
                            backend,
                            stop_event,
                            start_time,
                            _active,
                            request_counter,
                            rate_limiter,
                            data_runtime,
                            deadline,
                            length_refs=length_refs,
                        )
                    )
                )
            else:
                tasks.append(
                    asyncio.create_task(
                        worker(
                            config,
                            ws,
                            backend,
                            stop_event,
                            request_counter,
                            rate_limiter,
                            deadline,
                            start_time,
                            length_refs=length_refs,
                        )
                    )
                )

    logger.debug(
        "Worker distribution: %d groups, sizes=%s, total=%d workers",
        len(group_sizes),
        group_sizes,
        sum(group_sizes),
    )

    progress_task = _create_progress_task(
        config,
        all_stats,
        start_time,
        stop_event,
        duration=config.duration,
        num_requests=config.num_requests,
        quiet=quiet,
        on_tick=on_tick,
    )

    streaming = _create_streaming_exporter(
        config, all_stats, start_time, rate_limiter=rate_limiter, on_snapshot=on_snapshot
    )
    if streaming is not None:
        await streaming.start()

    deadline_task = (
        asyncio.create_task(_stop_at_deadline(deadline, stop_event))
        if deadline is not None
        else None
    )
    relay_task = asyncio.create_task(_relay_interrupt(interrupt, stop_event, force_event))
    try:
        return await _finalize_run(
            tasks,
            stop_event,
            progress_task,
            backend,
            all_stats,
            start_time,
            config,
            rate_limiter,
            config.connections,
            quiet=quiet,
            on_complete=on_complete,
            streaming=streaming,
            force_event=force_event,
            deadline_task=deadline_task,
            started_at=started_at,
            interrupt=interrupt,
        )
    finally:
        # Normal finalization drains the exporter. Cancellation can skip or
        # interrupt that drain, so always reap any tasks still running.
        if streaming is not None:
            await streaming.abort()
        await _cancel_task(deadline_task)
        await _cancel_task(relay_task)


# ---------------------------------------------------------------------------
# User simulation runner
# ---------------------------------------------------------------------------


async def run_user_simulation(
    config: BenchmarkConfig,
    *,
    on_tick: "Callable[[LiveStats], None] | None" = None,
    install_signal_handlers: bool = True,
    on_complete: "Callable[[WorkerStats, float, int], None] | None" = None,
    on_snapshot: Callable[[Snapshot], None] | None = None,
    interrupt: "Interrupt | None" = None,
    tail: StepTail | None = None,
) -> tuple[WorkerStats, int]:
    """Run a virtual-user load test with ramp-up and think time.

    Creates one task per virtual user, optionally staggering their start
    times over a ramp-up period. Each user sends requests with configurable
    think time between them.

    Args:
        config: Benchmark configuration. Must have config.users set.
            config.duration defaults to 60s if not specified.
        tail: Set by autofind: how this step treats its last requests.

    Returns:
        Tuple of (merged_stats, exit_code) where exit_code is 0 for success
        or 2 if any SLO threshold was breached.

    Concurrency notes:
        All users share a single TCPConnector with
        limit=min(num_users, config.connections). Ramp-up is implemented by
        sleeping between task creation calls, so early users begin sending
        requests while later users are still being launched. Signals behave as
        in :func:`run_benchmark`.
    """
    if interrupt is None:
        # No shared state from a caller: this run owns its signal handlers (unless
        # a library caller asked for none) and tears them down when it ends.
        own_interrupt = Interrupt()
        uninstall = own_interrupt.install() if install_signal_handlers else None
        try:
            return await run_user_simulation(
                config,
                on_tick=on_tick,
                install_signal_handlers=False,
                on_complete=on_complete,
                on_snapshot=on_snapshot,
                interrupt=own_interrupt,
                tail=tail,
            )
        finally:
            if uninstall is not None:
                uninstall()
    num_users = config.users
    duration = config.duration or 60.0
    quiet = getattr(config, "_quiet", False)

    if not quiet:
        logger.info("Running user simulation: %s", loggable_url(config.url))
        logger.info("  %d virtual users, %s duration", num_users, format_duration(duration))
        logger.info(
            "  Ramp-up: %s, Think time: %s (jitter: %s)",
            format_duration(config.ramp_up),
            format_duration(config.think_time),
            f"{config.think_time_jitter:.0%}",
        )
        logger.info(
            "  Method: %s, Timeout: %ss, Keep-Alive: %s",
            config.method,
            config.timeout_sec,
            "yes" if config.keepalive else "no",
        )
        if config.rate is not None:
            rate_str = f"{config.rate:,.0f} req/s"
            if config.rate_ramp is not None:
                rate_str += f" -> {config.rate_ramp:,.0f} req/s (ramp)"
            logger.info("  Rate Limit: %s", rate_str)
        if config.random_param:
            logger.info("  Cache-Buster: random _cb= parameter per request")
        logger.info("  Sessions: %s", describe_session_mode(config))
        if config.scenario is not None and config.scenario.data:
            for name, feeder in config.scenario.data.items():
                logger.info(
                    "  Data: %s -- %d rows, strategy=%s", name, len(feeder.rows), feeder.strategy
                )
        logger.info("")

    # Per run, because the run's own deadline sets stop_event too and that is not
    # an interrupt. The relay copies a signal onto them.
    stop_event = asyncio.Event()
    force_event = asyncio.Event()

    rate_limiter = _create_rate_limiter(config, duration)

    # Users make sequential requests with think time, so they don't all need
    # a connection simultaneously.  Cap the pool at the configured connections
    # value (defaults to 10) or num_users, whichever is smaller.
    pool_limit = min(num_users, config.connections)
    backend = create_backend(config, pool_limit)
    logger.debug(
        "User simulation: %d users, pool_limit=%d",
        num_users,
        pool_limit,
    )
    if num_users > pool_limit and (config.think_time <= 0 or config.scenario is not None):
        # Think time is what lets users share a pool smaller than their number.
        # Without it they all want a connection at once, so the surplus users
        # wait in the pool queue -- and that wait is counted as latency.
        logger.warning(
            "%d virtual users share a pool of %d connections with no think time; "
            "users will queue on the client and that wait is measured as latency. "
            "Pass -c %d (or larger) to size the pool to the offered load.",
            num_users,
            pool_limit,
            num_users,
        )

    all_stats: list[WorkerStats] = []
    tasks = []
    active_users = ActiveUsers()
    start_time = time.monotonic()
    started_at = started_at_now()
    deadline = start_time + duration
    deadline_task: asyncio.Task | None = None
    # One runtime for the whole run: row cursors are shared so `unique` is unique
    # across users, and counter() is monotonic across the run rather than per user.
    data_runtime = DataRuntime.for_feeders(config.scenario.data if config.scenario else None)
    length_refs = _LengthRefs(lambda: [None])

    # Ramp-up: stagger user launches
    ramp_delay = config.ramp_up / num_users if config.ramp_up > 0 and num_users > 1 else 0

    progress_task = _create_progress_task(
        config,
        all_stats,
        start_time,
        stop_event,
        duration=duration,
        active_users=active_users,
        quiet=quiet,
        on_tick=on_tick,
    )

    streaming = _create_streaming_exporter(
        config,
        all_stats,
        start_time,
        active_users=active_users,
        rate_limiter=rate_limiter,
        on_snapshot=on_snapshot,
    )
    if streaming is not None:
        await streaming.start()

    # Guard the window between backend creation and _finalize_run (which owns
    # backend close + task teardown on normal completion). If this coroutine is
    # cancelled during ramp-up -- a window that can span seconds to minutes --
    # the pool and already-spawned worker tasks would otherwise be orphaned
    # (leaked sockets, never-cancelled tasks).
    relay_task = asyncio.create_task(_relay_interrupt(interrupt, stop_event, force_event))
    try:
        deadline_task = asyncio.create_task(_stop_at_deadline(deadline, stop_event))
        for i in range(num_users):
            if stop_event.is_set():
                break
            ws = WorkerStats()
            if streaming is not None:
                streaming.enable_window_capture(ws)
            all_stats.append(ws)
            if config.scenario:
                tasks.append(
                    asyncio.create_task(
                        scenario_worker(
                            i,
                            config,
                            ws,
                            backend,
                            stop_event,
                            start_time,
                            active_users,
                            None,
                            rate_limiter,
                            data_runtime,
                            deadline,
                            length_refs=length_refs,
                        )
                    )
                )
            else:
                tasks.append(
                    asyncio.create_task(
                        user_worker(
                            i,
                            config,
                            ws,
                            backend,
                            stop_event,
                            start_time,
                            active_users,
                            rate_limiter,
                            deadline,
                            length_refs=length_refs,
                            tail=tail,
                        )
                    )
                )
            if ramp_delay > 0 and i < num_users - 1:
                # Not a plain sleep: a stop (signal or master) must end the ramp
                # at once instead of holding the run for the rest of the delay.
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=ramp_delay)

        return await _finalize_run(
            tasks,
            stop_event,
            progress_task,
            backend,
            all_stats,
            start_time,
            config,
            rate_limiter,
            num_users,
            quiet=quiet,
            on_complete=on_complete,
            streaming=streaming,
            force_event=force_event,
            deadline_task=deadline_task,
            started_at=started_at,
            interrupt=interrupt,
            tail=tail,
        )
    except BaseException:
        # Cancellation (or any other failure) before/within _finalize_run:
        # stop and reap outstanding worker tasks, cancel the progress task,
        # and close the pool if _finalize_run did not already do so.
        stop_event.set()
        await _cancel_task(deadline_task)
        await _cancel_task(relay_task)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not progress_task.done():
            progress_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                _ = await progress_task
        # aclose() is idempotent on both backends, so no "already closed" check.
        await backend.aclose()
        raise
    finally:
        # Also covers cancellation during ramp-up, before _finalize_run.
        if streaming is not None:
            await streaming.abort()
        await _cancel_task(relay_task)


# ---------------------------------------------------------------------------
# Autofind (auto-ramping / step load)
# ---------------------------------------------------------------------------


def _step_passed(step: StepResult, config: AutofindConfig) -> bool:
    """Check whether a step result meets the autofind thresholds.

    A step that measured nothing cannot pass. Its p95 was 0.0 by substitution,
    which sailed under --max-p95 and let the ramp keep climbing on the strength
    of a load level that never produced a single response. Nor can a step in which
    the target stopped answering (see :meth:`StepTail.stalled`).
    """
    if not step.measured or step.total_requests == 0 or step.stalled:
        return False
    if step.error_rate > config.max_error_rate:
        return False
    if step.p95 > config.max_p95:
        return False
    return True


def _extract_step_result(
    stats: WorkerStats,
    duration: float,
    num_users: int,
    config: AutofindConfig,
    export_errors: "Sequence[Mapping[str, str]] | None" = None,
    tail: StepTail | None = None,
) -> StepResult:
    """Extract a StepResult from merged WorkerStats."""
    rps = stats.total_requests / duration if duration > 0 else 0.0
    error_rate = (stats.errors / stats.total_requests * 100) if stats.total_requests > 0 else 0.0

    pct_map = dict(compute_percentiles(stats.latencies)) if stats.latencies else {}
    p50 = pct_map.get(50, 0.0)
    p95 = pct_map.get(95, 0.0)
    p99 = pct_map.get(99, 0.0)

    result = StepResult(
        users=num_users,
        rps=rps,
        p50=p50,
        p95=p95,
        p99=p99,
        error_rate=error_rate,
        total_requests=stats.total_requests,
        total_errors=stats.errors,
        passed=True,  # will be set below
        measured=bool(stats.latencies),
        latency_samples=len(stats.latencies),
        export_errors=[dict(e) for e in export_errors or ()],
        cut_off=len(tail.cut_waits) if tail is not None else 0,
        stalled=tail is not None and tail.stalled(stats, num_users, config.max_error_rate),
    )
    result.passed = _step_passed(result, config)
    return result


async def run_autofind(config: AutofindConfig) -> list[StepResult]:
    """Auto-ramp load to find maximum sustainable capacity.

    SIGINT/SIGTERM ends the ramp. One handler serves every step (a handler per
    step used to truncate only the step in flight and carry on). The truncated
    step is kept in the results with ``interrupted`` set and is left out of the
    verdict: the summary says the result is inconclusive and the JSON reports no
    sustainable load, because a half-measured step proves nothing either way.

    Starts with start_users, doubles (or multiplies by step_multiplier) each
    step. When a step fails thresholds, binary-searches between the last good
    and first bad user count to refine the answer.

    Raises:
        ValueError: If ``step_multiplier`` is not greater than 1.0,
            ``start_users`` is less than 1, ``step_duration`` is not a
            number greater than 0, ``max_p95``, ``max_error_rate`` or
            ``step_multiplier`` is not finite, or ``timeout_sec`` or
            ``think_time`` is out of range. Validating here (not only in the
            CLI) protects programmatic callers: with step_multiplier <= 1 the
            phase-1 ramp shrinks rather than grows and oscillates 0<->1
            forever, never terminating.
    """
    # NaN compares false with everything, and infinity is never exceeded: either
    # would turn a gate off.
    for name in ("max_p95", "max_error_rate", "step_multiplier"):
        value = getattr(config, name)
        if not -math.inf < value < math.inf:
            raise ValueError(f"{name} must be finite, got {value}")
    if config.timeout_sec is not None and not 0 < config.timeout_sec < math.inf:
        raise ValueError(f"timeout_sec must be finite and greater than 0, got {config.timeout_sec}")
    if not 0 <= config.think_time < math.inf:
        raise ValueError(f"think_time must be finite and >= 0, got {config.think_time}")
    if config.step_multiplier <= 1.0:
        raise ValueError(
            f"step_multiplier ({config.step_multiplier}) must be > 1.0; "
            "values <= 1.0 cause the autofind ramp to never terminate"
        )
    started_at = started_at_now()
    if config.start_users < 1:
        raise ValueError(f"start_users ({config.start_users}) must be >= 1")
    # A step of 0 seconds would fall back to the 60s default of a user run.
    if not 0 < config.step_duration < math.inf:
        raise ValueError(f"step_duration ({config.step_duration}) must be > 0")

    logger.info("Autofind: ramping load on %s", loggable_url(config.url))
    logger.info(
        "  Thresholds: max error rate=%s%%, max p95=%ss", config.max_error_rate, config.max_p95
    )
    logger.info(
        "  Step duration: %ss, start users: %s, max users: %s",
        config.step_duration,
        config.start_users,
        config.max_users,
    )
    logger.info("  Step multiplier: %sx", config.step_multiplier)
    logger.info("")

    interrupt = Interrupt()
    uninstall = interrupt.install()
    try:
        return await _run_autofind(config, started_at, interrupt)
    finally:
        uninstall()


async def _run_autofind(
    config: AutofindConfig, started_at: str, interrupt: Interrupt
) -> list[StepResult]:
    steps: list[StepResult] = []
    last_good: int | None = None
    first_bad: int | None = None
    current_users = config.start_users

    async def _run_step(num_users: int) -> StepResult:
        bench_config = BenchmarkConfig(
            url=config.url,
            users=num_users,
            # Floor the pool at the step's user count. Below it the users queue
            # for a connection, that wait is inside the measured latency, and
            # the step fails --max-p95 because of the client -- reporting a
            # capacity ceiling that the load generator invented.
            connections=max(num_users, config.connections),
            duration=config.step_duration,
            think_time=config.think_time,
            think_time_jitter=config.think_time_jitter,
            timeout_sec=config.timeout_sec,
            keepalive=config.keepalive,
            random_param=config.random_param,
            ramp_up=0.0,
            ssl_config=config.ssl_config,
            otel_endpoint=config.otel_endpoint,
            prom_remote_write=config.prom_remote_write,
            export_interval=config.export_interval,
            # step_users makes the ramp legible in a live dashboard: each step's
            # series is separable instead of one smeared line.
            tags={**config.tags, "step_users": str(num_users)},
            _quiet=True,
        )
        tail = StepTail(config.max_p95, config.timeout_sec)
        stats, _ = await run_user_simulation(bench_config, interrupt=interrupt, tail=tail)
        step_result = _extract_step_result(
            stats,
            config.step_duration,
            num_users,
            config,
            getattr(bench_config, "_export_errors", None),
            tail,
        )
        if interrupt.interrupted.is_set():
            # Partial numbers: neither a pass nor a fail, so out of the verdict.
            step_result.interrupted = True
            step_result.passed = False
            step_result.stalled = False
        return step_result

    # Phase 1: Exponential ramp-up
    while current_users <= config.max_users:
        logger.info("  Step: testing %d users ...", current_users)
        result = await _run_step(current_users)
        steps.append(result)
        status = "INTERRUPTED" if result.interrupted else "OK" if result.passed else "FAIL"
        logger.info(
            "  %s rps, p95=%s, err=%s%% -> %s",
            f"{result.rps:.1f}",
            _format_latency_short(result.p95),
            f"{result.error_rate:.1f}",
            status,
        )

        if result.interrupted:
            break
        if result.passed:
            last_good = current_users
            next_users = int(current_users * config.step_multiplier)
            if next_users == current_users:
                next_users = current_users + 1
            current_users = next_users
        else:
            first_bad = current_users
            break
    else:
        # Reached max_users without failure
        print_autofind_summary(steps, last_good)
        if config.json_output:
            _write_autofind_json(config, steps, last_good, started_at)
        return steps

    # Phase 2: Binary search refinement between last_good and first_bad
    if last_good is not None and first_bad is not None and first_bad - last_good > 1:
        lo, hi = last_good, first_bad
        while hi - lo > max(1, lo // 10):  # refine until gap is <10% of lo
            mid = (lo + hi) // 2
            if mid == lo or mid == hi:
                break
            logger.info("  Refine: testing %d users ...", mid)
            result = await _run_step(mid)
            steps.append(result)
            status = "INTERRUPTED" if result.interrupted else "OK" if result.passed else "FAIL"
            logger.info(
                "  %s rps, p95=%s, err=%s%% -> %s",
                f"{result.rps:.1f}",
                _format_latency_short(result.p95),
                f"{result.error_rate:.1f}",
                status,
            )

            if result.interrupted:
                break
            if result.passed:
                lo = mid
                last_good = mid
            else:
                hi = mid

    # An interrupted ramp has no verdict: the last whole step may well have been
    # sustainable, but the ramp never found where it stops.
    if any(s.interrupted for s in steps):
        last_good = None
    print_autofind_summary(steps, last_good)
    if config.json_output:
        _write_autofind_json(config, steps, last_good, started_at)
    return steps


def _dedupe_step_export_errors(steps: list[StepResult]) -> list[dict]:
    """Flatten the steps' export errors into one entry per exporter/endpoint/phase."""
    merged: dict[tuple[str, str, str], dict] = {}
    for s in steps:
        for err in s.export_errors:
            key = (err.get("exporter", ""), err.get("endpoint", ""), err.get("phase", ""))
            entry = merged.get(key)
            if entry is None:
                entry = merged[key] = dict(err, steps=0, users=[])
            entry["steps"] += 1
            entry["users"].append(s.users)
    return list(merged.values())


def _write_autofind_json(
    config: AutofindConfig,
    steps: list[StepResult],
    max_users: int | None,
    started_at: str | None = None,
) -> None:
    """Write autofind results to a JSON file.

    The document carries the same header keys as the single-run and ``--url-file``
    files: ``schema_version``, a ``config`` block describing the load shape and
    the run's ``--tag``s. Without them a consumer had to special-case the one
    artefact people compare across environments, and ``--tag`` was dropped
    entirely (#460).
    """
    data: dict = {
        "schema_version": SCHEMA_VERSION,
        "pywrkr_version": _pywrkr_version(),
        "url": loggable_url(config.url, keep_query_names=True),
        # The load shape of the ramp, in the same shape the other files use for
        # a run. `connections` is the pool each step offered; `users` is the ramp
        # itself and lives in the step list.
        "config": {
            "mode": "autofind",
            "url": loggable_url(config.url, keep_query_names=True),
            "url_host": _url_host(config.url),
            "connections": config.connections,
            # AutofindConfig does not model the thread count; null means "not
            # compared", as in a user-mode single-run file.
            "threads": None,
            "keep_alive": config.keepalive,
            "timeout_sec": config.timeout_sec,
            "start_users": config.start_users,
            "max_users": config.max_users,
            "step_multiplier": config.step_multiplier,
            "step_duration": config.step_duration,
            "max_error_rate": config.max_error_rate,
            "max_p95": config.max_p95,
            "read_body": True,
        },
        "tags": dict(config.tags),
        "max_error_rate": config.max_error_rate,
        "max_p95": config.max_p95,
        "step_duration": config.step_duration,
        "max_sustainable_users": max_users,
        # True when a signal cut the ramp short: max_sustainable_users is then
        # null (inconclusive), and the last step is partial.
        "interrupted": any(s.interrupted for s in steps),
        "steps": [
            {
                "users": s.users,
                "rps": round(s.rps, 2),
                "p50": round(s.p50, 4),
                "p95": round(s.p95, 4),
                "p99": round(s.p99, 4),
                "error_rate": round(s.error_rate, 2),
                "total_requests": s.total_requests,
                "total_errors": s.total_errors,
                "passed": s.passed,
                "interrupted": s.interrupted,
                # Says whether the p50/p95/p99 above are measurements at all.
                "measured": s.measured,
                "latency_samples": s.latency_samples,
                "cut_off": s.cut_off,
                "stalled": s.stalled,
                "export_errors": [dict(e) for e in s.export_errors],
            }
            for s in steps
        ],
        # Every step's failed exports, so `pywrkr summary` finds them at the top
        # level as in a single-run file. One entry per (exporter, endpoint,
        # phase): the same dead collector fails in every step, and the steps it
        # failed in are listed rather than repeated.
        "export_errors": _dedupe_step_export_errors(steps),
    }
    if started_at is not None:
        data["started_at"] = started_at
    if config.json_output is None:
        return
    try:
        with open(config.json_output, "w") as f:
            json.dump(data, f, indent=2)
    except OSError as exc:
        raise OutputWriteError(
            output_write_message("JSON results", config.json_output, exc), result=steps
        ) from exc
    logger.info("  JSON results written to %s", config.json_output)
