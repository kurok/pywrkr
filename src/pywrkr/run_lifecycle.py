"""The start and the end of a run, written once for every mode (#709).

HTTP runs, WebSocket runs and the distributed master share the rules here: the
order of the steps after the load, which gates exist, and the exit code. The
runners keep what is their own: how they collect the results, and what they say
about workers or sockets.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Awaitable, Callable, Iterable, Mapping, Sequence, TypeVar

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
from pywrkr.traffic_profiles import RateLimiter

logger = logging.getLogger(__name__)

_Result = TypeVar("_Result")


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
        logger.info("  Auth: Basic (user=%s)", config.basic_auth.split(":")[0])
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
    if failure is None and not outputs_ok:
        failure = "an output file could not be written"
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

    # --fail-on-rate: the run carried less load than asked for, so the numbers
    # describe a load that was never applied. The assessment is shared with the
    # report and the JSON, so the number that fails the run is the one on screen.
    rate = rate_verdict(
        config,
        stats.total_requests,
        duration,
        interrupted=interrupted,
        send_span=stats.rate_span,
    )
    if rate is not None and rate.floor_failed:
        logger.error(
            "Achieved %.2f rps of the %.2f %starget, below the --fail-on-rate %s%% floor.",
            rate.achieved_rps,
            rate.target_rps,
            "average " if rate.target_rps != config.rate else "",
            f"{rate.fail_on_rate:g}",
        )
        codes.append(EXIT_FAILED)

    # *failure* covers an output file that print_results could not write. A
    # crashed worker means load was silently dropped.
    if failure is not None or stats.crashed_workers:
        codes.append(EXIT_FAILED)
    # The weakest signal: it only decides the exit code of an otherwise clean run.
    if failed_exports:
        codes.append(EXIT_EXPORT_FAILED)
    # Outranks every verdict above: the numbers are partial, so a pass means nothing.
    if interrupted:
        codes.append(EXIT_INTERRUPTED)
    return combine_exit_codes(*codes)
