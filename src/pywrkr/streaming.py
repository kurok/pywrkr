"""Streaming metrics export while a run is in flight.

Exporting only at the end leaves the operator blind for exactly the runs where
observability matters most: a 30-minute soak, an autofind ramp, a traffic
profile. There is no live Grafana view to line up against server-side
dashboards, no way to correlate a latency spike with a deploy as it happens,
and a killed run exports nothing at all.

Two properties shape the design:

* **Percentiles are windowed.** A spike 25 minutes ago must not still be
  dragging the current p95 around. Counters stay cumulative and monotonic so
  ``rate()`` works; percentiles describe only the interval just ended.
* **A slow collector must not slow the run.** Sampling and sending are separate
  tasks joined by a bounded queue: if the sender is stuck on an unreachable
  endpoint the queue fills and snapshots are dropped, counted, and reported at
  the end — never blocking a request worker, never silently pretending it all
  went out.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import statistics
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Sequence

from pywrkr.config import LatencySampler, WorkerStats

if TYPE_CHECKING:
    from pywrkr.config import ActiveUsers, BenchmarkConfig
    from pywrkr.traffic_profiles import RateLimiter

logger = logging.getLogger(__name__)

__all__ = [
    "MIN_EXPORT_INTERVAL",
    "Snapshot",
    "PushFailureLog",
    "StreamingExporter",
    "push_results",
    "window_percentiles",
]

#: Anything faster than this is more load on the collector than signal.
MIN_EXPORT_INTERVAL = 1.0

#: Snapshots held for a stuck sender before new ones are dropped. Small on
#: purpose: stale snapshots are worth less than a truthful drop count.
_QUEUE_SIZE = 8

#: Percentiles reported per window.
_WINDOW_PERCENTILES = (50, 95, 99)

#: Cap on raw samples carried with one snapshot. Enough for a stable p99 while
#: keeping a distributed interval's payload bounded regardless of throughput.
_MAX_WIRE_SAMPLES = 1000

#: Most latencies kept from one interval. A snapshot is computed on the event
#: loop that sends the load, so its cost must not grow with the request rate:
#: 260,000 latencies stopped the load for about 150 ms, and the requests in
#: flight were then reported that much slower. The extremes, the mean and the
#: standard deviation still cover every request.
_WINDOW_SAMPLES = 10_000


def window_percentiles(samples: Sequence[float]) -> dict[str, float]:
    """Nearest-rank p50/p95/p99 over one window's samples.

    Deliberately independent of the run-cumulative percentile machinery: this
    describes the interval just ended, which is the whole point of streaming.
    """
    finite = sorted(x for x in samples if math.isfinite(x))
    if not finite:
        return {}
    n = len(finite)
    out: dict[str, float] = {}
    for pct in _WINDOW_PERCENTILES:
        index = min(int(math.ceil(pct / 100 * n)) - 1, n - 1)
        out[f"p{pct}"] = finite[max(index, 0)]
    return out


@dataclass(frozen=True)
class Snapshot:
    """One point-in-time view of a run, ready to export."""

    elapsed: float
    total_requests: int
    total_errors: int
    total_bytes: int
    window_seconds: float
    window_requests: int
    window_errors: int
    window_percentiles: dict[str, float] = field(default_factory=dict)
    window_latency: dict[str, float] = field(default_factory=dict)
    active_users: "int | None" = None
    target_rate: "float | None" = None
    final: bool = False
    #: The interval's raw latency samples, retained only when a sink asks for
    #: them. A distributed master needs them: percentiles cannot be merged
    #: across nodes by averaging, so it has to pool the samples and compute its
    #: own. Off by default -- a single-node run would pay for a copy it never
    #: reads.
    window_samples: tuple[float, ...] = ()
    #: How many latencies the interval had. ``window_samples`` is capped, so a
    #: master needs this to know how many of them each sample stands for.
    window_sample_count: int = 0

    @property
    def requests_per_sec(self) -> float:
        """Throughput over this window, not since the run started."""
        return self.window_requests / self.window_seconds if self.window_seconds > 0 else 0.0

    def to_results_dict(self) -> dict:
        """Shape the snapshot like ``build_results_dict`` output.

        The exporters already know how to walk that structure, so streaming
        reuses them instead of growing a second metric mapping that could drift.
        """
        results: dict = {
            "duration_sec": round(self.elapsed, 3),
            "total_requests": self.total_requests,
            "total_errors": self.total_errors,
            "total_bytes": self.total_bytes,
            "requests_per_sec": round(self.requests_per_sec, 2),
            "transfer_per_sec_bytes": 0.0,
            "status_codes": {},
            "error_types": {},
        }
        if self.active_users is not None:
            results["active_users"] = self.active_users
        if self.target_rate is not None:
            results["target_rate"] = round(self.target_rate, 6)
        if self.window_latency:
            results["latency"] = dict(self.window_latency)
        if self.window_percentiles:
            results["percentiles"] = dict(self.window_percentiles)
        return results


class PushFailureLog:
    """Aggregates streaming push outcomes into ``export_errors`` entries.

    One entry per (exporter, redacted endpoint), however many pushes failed, so
    a 30-minute soak against a dead collector adds two lines to the report, not
    two hundred. :meth:`record` is called from an executor thread, hence the
    lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (exporter, redacted endpoint) -> [pushes, failures, last redacted reason]
        self._stats: dict[tuple[str, str], list] = {}

    def record(self, exporter: str, endpoint: str, ok: bool, reason: str = "") -> None:
        from pywrkr.config import loggable_url
        from pywrkr.reporting import _redact_error

        key = (exporter, loggable_url(endpoint))
        with self._lock:
            entry = self._stats.setdefault(key, [0, 0, ""])
            entry[0] += 1
            if not ok:
                entry[1] += 1
                entry[2] = _redact_error(reason or "export failed", endpoint)

    @property
    def failures(self) -> int:
        with self._lock:
            return sum(entry[1] for entry in self._stats.values())

    def entries(self) -> list[dict[str, str]]:
        with self._lock:
            return [
                {
                    "exporter": exporter,
                    "endpoint": endpoint,
                    "error": f"{failed} of {pushes} streaming pushes failed (last: {last})",
                    "phase": "streaming",
                }
                for (exporter, endpoint), (pushes, failed, last) in self._stats.items()
                if failed
            ]


def push_results(
    results: dict, tags: dict[str, str], config: "BenchmarkConfig", log: PushFailureLog
) -> bool:
    """Push one snapshot to every configured endpoint, recording each outcome.

    Shared by the single-node exporter and the distributed master's, so both
    count and redact failures the same way. Blocking; call it off the loop.
    """
    from pywrkr.reporting import export_to_otel, export_to_prometheus

    ok = True
    targets = (
        ("otel", config.otel_endpoint, export_to_otel),
        ("prometheus", config.prom_remote_write, export_to_prometheus),
    )
    for exporter, endpoint, export in targets:
        if not endpoint:
            continue
        sink: list[str] = []
        pushed = export(results, endpoint, tags, error_sink=sink)
        log.record(exporter, endpoint, pushed, sink[-1] if sink else "")
        ok = pushed and ok
    return ok


class StreamingExporter:
    """Pushes periodic snapshots to the configured OTel/Prometheus endpoints.

    Start it with :meth:`start` once the workers are running and close it with
    :meth:`aclose`, which emits one final snapshot — so an aborted soak still
    leaves its last state in the TSDB.
    """

    def __init__(
        self,
        config: "BenchmarkConfig",
        all_stats: list[WorkerStats],
        interval: float,
        *,
        active_users: ActiveUsers | None = None,
        rate_limiter: "RateLimiter | None" = None,
        start_time: "float | None" = None,
        queue_size: int = _QUEUE_SIZE,
        sinks: "Sequence[Callable[[Snapshot], bool]] | None" = None,
        keep_samples: bool = False,
        max_samples: int = _MAX_WIRE_SAMPLES,
    ) -> None:
        # Its debug tracebacks can quote a credentialed endpoint.
        from pywrkr.reporting import _install_otel_log_redaction

        _install_otel_log_redaction()
        self._config = config
        self._all_stats = all_stats
        self._interval = max(interval, MIN_EXPORT_INTERVAL)
        self._active_users = active_users
        self._rate_limiter = rate_limiter
        self._start = start_time if start_time is not None else time.monotonic()
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=queue_size)
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()
        # Where snapshots go. The default is the OTel/Prometheus push, present
        # only when an endpoint is actually configured; a distributed worker
        # adds one that forwards to the master, so the sampling, the bounded
        # queue and the drop accounting are shared rather than reimplemented
        # alongside it.
        # A flag rather than `self._push` in the list: binding the method here
        # would freeze it, so patching `_push` (which tests and subclasses do)
        # would silently stop taking effect.
        self._push_to_endpoints = bool(config.otel_endpoint or config.prom_remote_write)
        self._sinks: list[Callable[[Snapshot], bool]] = list(sinks) if sinks else []
        if sinks is not None:
            self._push_to_endpoints = False
        self._keep_samples = keep_samples
        self._max_samples = max_samples
        # One sampler for all workers: they share the loop, and a sample of each
        # would have to be merged at every tick.
        self._window = LatencySampler(_WINDOW_SAMPLES)

        self._last_mark = self._start
        self._last_requests = 0
        self._last_errors = 0

        self.queued = 0
        self.dropped = 0
        self.sent = 0
        self.failed = 0
        self._push_log = PushFailureLog()

    # -- lifecycle ---------------------------------------------------------

    def enable_window_capture(self, stats: WorkerStats) -> None:
        """Turn on per-window latency capture for one worker's stats.

        Off by default: the capture costs an append per request, which a run
        without streaming export should not pay.
        """
        if stats.window_latencies is None:
            stats.window_latencies = self._window

    async def start(self) -> None:
        """Spawn the sampler and sender tasks."""
        for stats in self._all_stats:
            self.enable_window_capture(stats)
        self._tasks = [
            asyncio.create_task(self._sample_loop()),
            asyncio.create_task(self._send_loop()),
        ]

    async def aclose(self) -> None:
        """Emit a final snapshot, drain the queue, and stop."""
        self._stop.set()
        try:
            self._queue.put_nowait(self._build_snapshot(final=True))
            self.queued += 1
        except asyncio.QueueFull:
            self.dropped += 1
        # Give the sender a bounded chance to flush what is queued.
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._queue.join(), timeout=self._interval * 2 + 5)
        await self.abort()

    async def abort(self) -> None:
        """Reap sampler and sender without waiting for a final export on cancellation."""
        if not self._tasks:
            return
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    # -- sampling ----------------------------------------------------------

    def _drain_window(self) -> LatencySampler:
        """Take the interval's latencies and give every worker an empty sampler."""
        window, self._window = self._window, LatencySampler(_WINDOW_SAMPLES)
        for stats in self._all_stats:
            buffer = stats.window_latencies
            if buffer is not None and buffer is not window:
                window.extend(buffer)
            # Also for a user that ramped up after the exporter started.
            stats.window_latencies = self._window
        return window

    def _build_snapshot(self, final: bool = False) -> Snapshot:
        now = time.monotonic()
        total_requests = sum(s.total_requests for s in self._all_stats)
        total_errors = sum(s.errors for s in self._all_stats)
        total_bytes = sum(s.total_bytes for s in self._all_stats)
        samples = self._drain_window()
        ordered = sorted(samples)  # once: sorting it again costs almost nothing

        window_seconds = max(now - self._last_mark, 1e-9)
        snapshot = Snapshot(
            elapsed=now - self._start,
            total_requests=total_requests,
            total_errors=total_errors,
            total_bytes=total_bytes,
            window_seconds=window_seconds,
            window_requests=max(total_requests - self._last_requests, 0),
            window_errors=max(total_errors - self._last_errors, 0),
            window_percentiles=window_percentiles(ordered),
            window_latency={**_window_latency(ordered), **_exact_latency(samples)},
            window_samples=self._wire_samples(samples),
            window_sample_count=samples.total_seen,
            active_users=self._active_users.count if self._active_users is not None else None,
            target_rate=_current_target_rate(self._rate_limiter),
            final=final,
        )
        self._last_mark = now
        self._last_requests = total_requests
        self._last_errors = total_errors
        return snapshot

    async def _sample_loop(self) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
                return
            try:
                self._queue.put_nowait(self._build_snapshot())
                self.queued += 1
            except asyncio.QueueFull:
                # The sender is behind, most likely on an unreachable
                # collector. Dropping is the right call -- blocking here would
                # push back onto the run itself -- but it is counted and
                # reported rather than swallowed.
                self.dropped += 1
                logger.debug("Export queue full; dropped a snapshot (%d so far)", self.dropped)

    # -- sending -----------------------------------------------------------

    def add_sink(self, sink: "Callable[[Snapshot], bool]") -> None:
        """Send snapshots here as well as anywhere already configured.

        The sink is called **from an executor thread**, not from the event loop:
        the built-in one does blocking HTTP, which is why the send path runs
        there at all. A sink that touches loop-owned state must bounce it back
        with ``call_soon_threadsafe`` -- an ``asyncio.Queue.put_nowait`` from
        another thread can enqueue without waking the getter.
        """
        self._sinks.append(sink)

    def _wire_samples(self, samples: list[float]) -> tuple[float, ...]:
        """Samples to carry with the snapshot, capped so one interval cannot
        put an unbounded payload on the wire."""
        if not self._keep_samples or not samples:
            return ()
        if len(samples) <= self._max_samples:
            return tuple(samples)
        # Even stride rather than the first N: the first N would be whatever the
        # earliest workers happened to record, which is not the interval.
        step = len(samples) / self._max_samples
        return tuple(samples[int(i * step)] for i in range(self._max_samples))

    async def _send_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            snapshot = await self._queue.get()
            try:
                ok = await loop.run_in_executor(None, self._deliver, snapshot)
                if ok:
                    self.sent += 1
                else:
                    self.failed += 1
            except Exception:  # pragma: no cover - defensive
                self.failed += 1
                logger.debug("Streaming export raised", exc_info=True)
            finally:
                self._queue.task_done()

    def _deliver(self, snapshot: Snapshot) -> bool:
        """Hand the snapshot to every sink. One failing does not skip the rest."""
        ok = True
        if self._push_to_endpoints:
            ok = self._push(snapshot) and ok
        for sink in self._sinks:
            try:
                ok = sink(snapshot) and ok
            except Exception:  # pragma: no cover - a sink must not kill the run
                logger.debug("Streaming sink raised", exc_info=True)
                ok = False
        return ok

    def _push(self, snapshot: Snapshot) -> bool:
        """Blocking push, always called in an executor thread."""
        results = snapshot.to_results_dict()
        tags = dict(self._config.tags)
        tags["export"] = "final" if snapshot.final else "interval"
        return push_results(results, tags, self._config, self._push_log)

    # -- reporting ---------------------------------------------------------

    @property
    def undelivered(self) -> int:
        """Snapshots queued that never reached the collector either way.

        Counted separately from failures: a push still hanging on an
        unreachable endpoint when the run ends has neither succeeded nor
        reported an error, and reporting nothing at all would be the silent
        success this whole path is supposed to avoid.
        """
        return max(self.queued - self.sent - self.failed, 0)

    @property
    def all_delivered(self) -> bool:
        return not (self.failed or self.dropped or self.undelivered)

    def export_errors(self) -> list[dict[str, str]]:
        """``export_errors`` entries for this run's streaming, redacted.

        One per (exporter, endpoint) that failed a push, plus one aggregate
        entry for snapshots that were dropped or never delivered -- a collector
        that hangs is as much a failed export as one that refuses. Forwarding to
        a distributed master (the ``on_snapshot`` sink) is not an export and
        never appears here. Call after :meth:`aclose`.
        """
        from pywrkr.config import loggable_url
        from pywrkr.reporting import _redact_error

        entries = self._push_log.entries()
        endpoints = [e for e in (self._config.otel_endpoint, self._config.prom_remote_write) if e]
        if not endpoints:
            return entries
        if self.failed and not self._push_log.failures:
            # A snapshot failed without a recorded push (a sink raised).
            entries.append(
                {
                    "exporter": "streaming",
                    "endpoint": ", ".join(loggable_url(e) for e in endpoints),
                    "error": f"{self.failed} snapshot(s) failed to export",
                    "phase": "streaming",
                }
            )
        lost = []
        if self.dropped:
            lost.append(f"{self.dropped} snapshot(s) dropped (collector too slow)")
        if self.undelivered:
            lost.append(f"{self.undelivered} never delivered (collector unresponsive)")
        if lost:
            entries.append(
                {
                    "exporter": "streaming",
                    "endpoint": ", ".join(loggable_url(e) for e in endpoints),
                    "error": _redact_error(", ".join(lost), endpoints[0]),
                    "phase": "streaming",
                }
            )
        return entries

    def summary(self) -> "str | None":
        """One line describing what happened, or None when nothing was streamed."""
        if not (self.queued or self.dropped):
            return None
        parts = [f"{self.sent} snapshot(s) exported"]
        if self.failed:
            parts.append(f"{self.failed} failed")
        if self.undelivered:
            parts.append(f"{self.undelivered} never delivered (collector unresponsive)")
        if self.dropped:
            parts.append(f"{self.dropped} dropped (collector too slow)")
        return "Streaming export: " + ", ".join(parts)


def _window_latency(samples: Sequence[float]) -> dict[str, float]:
    """Min/max/mean/median over one window, mirroring the results schema."""
    finite = [x for x in samples if math.isfinite(x)]
    if not finite:
        return {}
    # Not statistics.mean and stdev: they are exact, and ten times slower.
    try:
        mean = math.fsum(finite) / len(finite)
        spread = math.fsum((x - mean) ** 2 for x in finite)
        stdev = math.sqrt(spread / (len(finite) - 1)) if len(finite) > 1 else 0.0
    except (ArithmeticError, ValueError):
        # Samples near the float limit overflow the variance.
        mean, stdev = statistics.mean(finite), 0.0
    return {
        "min": min(finite),
        "max": max(finite),
        "mean": mean,
        "median": statistics.median(finite),
        "stdev": stdev,
    }


def _exact_latency(samples: LatencySampler) -> dict[str, float]:
    """The values that cover every latency of the interval, if *samples* left some out."""
    from pywrkr.reporting import LatencySummary

    summary = LatencySummary(samples)
    if not summary.sampled:
        return {}
    return {
        "min": summary.min,
        "max": summary.max,
        "mean": summary.mean,
        "stdev": summary.stdev,
    }


def pooled_window(
    parts: "Sequence[tuple[Sequence[float], int]]",
) -> tuple[dict[str, float], dict[str, float]]:
    """Percentiles and latency summary of several capped samples together.

    Args:
        parts: For each source, its samples and the number of latencies that
            they stand for. A source has the weight of that number: a busy
            worker sends no more samples than a quiet one, so counting every
            sample the same let the quiet one set the percentiles.

    Returns:
        The values of :func:`window_percentiles` and :func:`_window_latency`.
    """
    weighted: list[tuple[float, float]] = []
    for samples, count in parts:
        finite = [x for x in samples if math.isfinite(x)]
        if finite:
            weight = max(count, len(finite)) / len(finite)
            weighted.extend((x, weight) for x in finite)
    values = [x for x, _ in weighted]
    if len({weight for _, weight in weighted}) <= 1:
        return window_percentiles(values), _window_latency(values)

    weighted.sort()
    total = math.fsum(weight for _, weight in weighted)
    percentiles: dict[str, float] = {}
    seen = 0.0
    wanted = list(_WINDOW_PERCENTILES)
    for value, weight in weighted:
        seen += weight
        # The tolerance absorbs the rounding of the running sum.
        while wanted and seen >= wanted[0] / 100 * total * (1 - 1e-9):
            percentiles[f"p{wanted.pop(0)}"] = value
    mean = math.fsum(value * weight for value, weight in weighted) / total
    variance = math.fsum(weight * (value - mean) ** 2 for value, weight in weighted) / total
    return percentiles, {
        "min": weighted[0][0],
        "max": weighted[-1][0],
        "mean": mean,
        "median": percentiles["p50"],
        "stdev": math.sqrt(variance),
    }


def _current_target_rate(rate_limiter: "RateLimiter | None") -> "float | None":
    """The rate the limiter is aiming for right now.

    Under a ramp or a traffic profile this moves during the run, which is
    exactly what makes it worth graphing next to the achieved rate: the gap
    between the two is where the target stops being met.
    """
    if rate_limiter is None:
        return None
    live = getattr(rate_limiter, "_current_rate", None)
    if callable(live):
        now = time.monotonic()
        started = rate_limiter._start_time
        if started is not None and rate_limiter.duration > 0:
            # The closing snapshot is taken just after the end, where a cyclic
            # profile has already jumped back to the start of its cycle.
            now = min(now, started + rate_limiter.duration - 0.001)
        try:
            return float(live(now))
        except Exception:  # pragma: no cover - falls back to the base rate
            logger.debug("Could not read the live target rate", exc_info=True)
    base = getattr(rate_limiter, "start_rate", None)
    return float(base) if isinstance(base, (int, float)) else None
