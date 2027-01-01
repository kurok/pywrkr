"""The start and the end of a run, written once for every mode (#709).

HTTP runs, WebSocket runs and the distributed master share the rules here: the
order of the steps after the load, which gates exist, and the exit code. The
runners keep what is their own: how they collect the results, and what they say
about workers or sockets.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import logging
import os
import signal
import sys
import threading
from typing import Any, Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence, TypeVar

from pywrkr.config import BenchmarkConfig, Interrupt, WorkerStats, loggable_url
from pywrkr.exit_codes import (
    EXIT_EXPORT_FAILED,
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_THRESHOLD,
    combine_exit_codes,
)
from pywrkr.reporting import (
    RunStatistics,
    _redact_urls,
    all_requests_failed,
    describe_session_mode,
    evaluate_thresholds,
    preload_baseline,
    print_results,
    print_threshold_results,
    rate_verdict,
    run_baseline_gate,
    run_observability_exports,
)
from pywrkr.terminal import safe_text
from pywrkr.traffic_profiles import RateLimiter

logger = logging.getLogger(__name__)

_Result = TypeVar("_Result")


async def join_cleanup(tasks: list[asyncio.Task]) -> asyncio.CancelledError | None:
    """Wait for all children and return the first cancellation of the caller."""
    cancelled = None
    while any(not task.done() for task in tasks):
        try:
            # Unlike awaiting a child directly, wait() neither propagates its
            # cancellation to us nor forwards our cancellation to its siblings.
            await asyncio.wait(tasks)
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
    return cancelled


async def finish_cleanup(
    cleanup: Coroutine[object, object, None], log: logging.Logger, *, rollback: bool = False
) -> None:
    """Finish cleanup despite repeated cancellations, preserving the first failure."""
    task = asyncio.create_task(cleanup)
    cancelled = await join_cleanup([task])
    try:
        task.result()
    except (Exception, asyncio.CancelledError) as exc:
        if not rollback and cancelled is None:
            raise
        # A transport exception can contain private connection details.
        log.warning("Run cleanup failed (%s)", type(exc).__name__)
    if not rollback and cancelled is not None:
        raise cancelled


async def run_with_own_interrupt(
    run: Callable[[Interrupt], Awaitable[_Result]], *, install_signal_handlers: bool
) -> _Result:
    """Call *run* with an :class:`Interrupt` of its own.

    For a run whose caller shares no signal state. The handlers (none, if a
    library caller asked for none) are removed when the run ends.
    """
    interrupt = Interrupt()
    uninstall = interrupt.install() if install_signal_handlers else None
    try:
        return await run(interrupt)
    finally:
        if uninstall is not None:
            uninstall()


def run_then_exit(run: Coroutine[Any, Any, _Result]) -> _Result:
    """``asyncio.run`` for the command line, which exits right after.

    The handlers of a run are removed when it ends, but an interrupted process
    still needs some milliseconds to exit. With the default handlers back, a second
    Ctrl-C in that time would end it by the signal instead of with exit code 130.
    So after an interrupted run the next signal is ignored. One more exits at once,
    in case something hangs. A run without an interrupt leaves the handlers alone, and
    so does any run where the caller of ``main()`` has handlers of its own.
    """
    if sys.platform == "win32" or threading.current_thread() is not threading.main_thread():
        return asyncio.run(run)
    signums = (signal.SIGINT, signal.SIGTERM)
    previous: dict[int, Any] = {signum: signal.getsignal(signum) for signum in signums}
    late = 0

    def handle(signum: int, _frame: object) -> None:
        nonlocal late
        if not Interrupt.seen:  # no run has its own handlers yet, or it is complete
            signal.signal(signum, previous[signum])
            signal.raise_signal(signum)
            return
        late += 1
        if late > 1:
            for stream in (sys.stdout, sys.stderr):
                with contextlib.suppress(Exception):
                    stream.flush()
            os._exit(EXIT_INTERRUPTED)

    def ignore() -> None:
        # Python puts the default action back before its last steps, but not for
        # a signal that is ignored.
        for signum in signums:
            if signal.getsignal(signum) is handle:
                signal.signal(signum, signal.SIG_IGN)

    Interrupt.seen = False
    for signum in signums:
        if previous[signum] in (signal.default_int_handler, signal.SIG_DFL):
            signal.signal(signum, handle)
    try:
        return asyncio.run(run)
    finally:
        if Interrupt.seen:
            atexit.register(ignore)
        else:
            for number, handler in previous.items():
                if handler is not None:
                    signal.signal(number, handler)


def log_run_settings(config: BenchmarkConfig, title: str, load: Sequence[str]) -> None:
    """Log what is about to run: *title*, the *load* lines, then the shared settings.

    Silent for a run whose caller owns the reporting (``_quiet``).
    """
    if config._quiet:
        return
    logger.info("%s: %s", title, loggable_url(config.url))
    for line in load:
        logger.info("  %s", line)
    logger.info(
        "  Method: %s, Timeout: %ss, Keep-Alive: %s",
        config.method,
        config.timeout_sec,
        "yes" if config.keepalive else "no",
    )
    if config.rate is not None:
        rate = f"{config.rate:,.0f} req/s"
        if config.rate_ramp is not None:
            rate += f" -> {config.rate_ramp:,.0f} req/s (ramp)"
        logger.info("  Rate Limit: %s", rate)
    if config.random_param:
        logger.info("  Cache-Buster: random _cb= parameter per request")
    if config.basic_auth:
        logger.info("  Auth: Basic (user=%s)", safe_text(config.basic_auth.split(":")[0]))
    if config.cookies:
        logger.info("  Cookies: %d", len(config.cookies))
    logger.info("  Sessions: %s", describe_session_mode(config))
    if config.scenario is not None and config.scenario.data:
        for name, feeder in config.scenario.data.items():
            logger.info(
                "  Data: %s -- %d rows, strategy=%s", name, len(feeder.rows), feeder.strategy
            )
    logger.info("")


def report_crashes(results: Iterable[object], what: str, log: logging.Logger) -> int:
    """Log each task result that is an unexpected exception; return their number.

    *what* names the task (``"Worker"``). The text of an exception can quote a
    URL, so credentials and query values in it are redacted.
    """
    crashed = 0
    for i, result in enumerate(results):
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            crashed += 1
            log.error(
                "%s %d crashed: %s: %s", what, i, type(result).__name__, _redact_urls(str(result))
            )
    return crashed


def _target(config: BenchmarkConfig) -> str:
    url = loggable_url(config.url, keep_query_names=True)
    return url if config.websocket is not None else f"{config.method} {url}"


async def finish_run(
    stats: WorkerStats,
    duration: float,
    concurrency: int,
    config: BenchmarkConfig,
    *,
    start_time: float,
    started_at: str | None,
    interrupted: bool,
    quiet: bool = False,
    rate_limiter: RateLimiter | None = None,
    export_errors: Sequence[dict[str, str]] = (),
    export_tags: Mapping[str, str] | None = None,
    nothing_worked: bool | None = None,
    nothing_worked_text: str | None = None,
    failure: str | None = None,
    after_report: Callable[[], None] | None = None,
) -> int:
    """Export, report and judge a run whose load has ended; return its exit code.

    Args:
        stats: The merged results.
        duration: How long the load ran, in seconds.
        concurrency: The connections, users or sockets to report.
        config: What to report, export and check.
        start_time: Passed on to :func:`~pywrkr.reporting.print_results`, which ignores it.
        started_at: The wall-clock start for the report.
        interrupted: Whether a signal cut the run short.
        quiet: Print no report and no threshold table.
        rate_limiter: The limiter of the run, if it had one.
        export_errors: Exports that already failed while the load ran.
        export_tags: Tags for the exported metrics only.
        nothing_worked: Whether the target was never reached. ``None`` applies
            :func:`pywrkr.reporting.all_requests_failed`.
        nothing_worked_text: The message for that case; ``None`` for the one about
            requests, ``""`` for none.
        failure: The caller's own reason why the run failed, if it has one.
        after_report: Called after the report and before the gates, for output
            of the caller.
    """
    # Every output below reads the same statistics.
    measured = RunStatistics(stats, duration)
    # Exports run first, so a failure shows in the report footer and in --json.
    # Off the loop thread: they do synchronous HTTP with a 10s timeout each, and
    # the loop may still serve the streaming exporter or worker connections.
    failed_exports = list(export_errors) + await asyncio.to_thread(
        run_observability_exports,
        stats,
        duration,
        concurrency,
        config,
        rate_limiter,
        extra_tags=export_tags,
        measured=measured,
    )
    # Library callers (api.arun) read this; the CLI reads the return value.
    config._export_errors = failed_exports  # type: ignore[attr-defined]

    # Evaluated once: the verdicts the JSON records are the ones that gate the
    # exit code.
    verdicts = (
        evaluate_thresholds(config.thresholds, stats, duration, measured)
        if config.thresholds
        else None
    )
    # Read before print_results writes --json: a baseline glob must not match this run.
    preloaded = preload_baseline(config)
    outputs_ok = True
    if not quiet:
        outputs_ok = print_results(
            stats,
            duration,
            concurrency,
            start_time,
            config,
            rate_limiter,
            started_at=started_at,
            export_errors=failed_exports,
            interrupted=interrupted,
            threshold_results=verdicts,
            measured=measured,
        )
    if after_report is not None:
        after_report()

    # Precedence among the codes is decided once, in combine_exit_codes.
    codes: list[int] = []
    if verdicts is not None:
        if not quiet:
            print_threshold_results(
                verdicts,
                file=sys.stdout,
                known_steps=stats.step_requests.keys() | stats.step_latencies.keys(),
                target=_target(config),
            )
        if any(not passed for _, _, passed in verdicts):
            codes.append(EXIT_THRESHOLD)

    if nothing_worked is None:
        nothing_worked = all_requests_failed(stats)

    # The report and the JSON use the same assessment. A missed floor also
    # blocks a baseline save: the requested load was never applied.
    rate = rate_verdict(
        config,
        stats.total_requests,
        duration,
        interrupted=interrupted,
        send_span=stats.rate_span,
    )
    if failure is None:
        if not outputs_ok:
            failure = "an output file could not be written"
        elif rate is not None and rate.floor_failed:
            failure = "the achieved rate was below the --fail-on-rate floor"
    codes.append(
        run_baseline_gate(
            stats,
            duration,
            concurrency,
            config,
            rate_limiter,
            started_at=started_at,
            interrupted=interrupted,
            failure=failure,
            preloaded=preloaded,
            all_failed=nothing_worked,
            measured=measured,
            export_errors=failed_exports,
        )
    )

    # No threshold needed: a run that never reached the target must not look
    # like a pass to a CI gate.
    if nothing_worked:
        if nothing_worked_text is None:
            nothing_worked_text = (
                f"Every request to {loggable_url(config.url)} failed "
                f"({stats.errors}/{stats.total_requests}); exiting non-zero."
            )
        if nothing_worked_text:
            logger.warning("%s", nothing_worked_text)
        codes.append(EXIT_FAILED)

    if rate is not None and rate.floor_failed:
        logger.error(
            "Achieved %.2f rps of the %.2f %starget, below the --fail-on-rate %s%% floor.",
            rate.achieved_rps,
            rate.target_rps,
            "average " if rate.target_rps != config.rate else "",
            f"{rate.fail_on_rate:g}",
        )

    # A crashed worker means load was silently dropped.
    if failure is not None or stats.crashed_workers:
        codes.append(EXIT_FAILED)
    # The weakest signal: it only decides the exit code of an otherwise clean run.
    if failed_exports:
        codes.append(EXIT_EXPORT_FAILED)
    # Outranks every verdict above: the numbers are partial, so a pass means nothing.
    if interrupted:
        codes.append(EXIT_INTERRUPTED)
    return combine_exit_codes(*codes)
