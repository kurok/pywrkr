"""Multi-URL testing mode for pywrkr."""

import io
import logging
import os
import pathlib
import time
from dataclasses import replace

from pywrkr.backends import check_ca_bundle
from pywrkr.config import BenchmarkConfig, Interrupt, WorkerStats, loggable_url
from pywrkr.exit_codes import EXIT_INTERRUPTED, combine_exit_codes
from pywrkr.input_files import read_input_text
from pywrkr.multi_baseline import (
    _save_skip_reason,
    check_multi_url_baseline,
    run_multi_baseline_gate,
    save_multi_url_baseline,
)
from pywrkr.multi_types import HTTP_METHODS, MultiUrlResult, UrlEntry
from pywrkr.reporting import (
    OutputWriteError,
    _reported_write_failures,
    build_multi_url_json,
    check_report_paths,
    evaluate_thresholds,
    output_write_message,
    print_multi_url_summary,
    started_at_now,
    write_json_output,
)
from pywrkr.workers import run_benchmark, run_user_simulation

logger = logging.getLogger(__name__)

__all__ = [
    "HTTP_METHODS",
    "MultiUrlResult",
    "UrlEntry",
    "load_url_file",
    "run_multi_url",
]


_TRAILING_TEXT = (
    "Invalid line {line_num} in URL file (unexpected text after the URL; write a space as %20)"
)


def load_url_file(path: str) -> list[UrlEntry]:
    """Load URLs from a text file.

    Format (one per line, ``[METHOD] URL``, no body):
        http://example.com/api/v1
        POST http://example.com/api/v1/data
        # comments and blank lines are ignored

    Text after the URL is an error, not silently dropped: write a space in a
    URL as ``%20``.
    """
    entries: list[UrlEntry] = []
    with io.StringIO(read_input_text(path, "URL file")) as f:
        for line_num, raw_line in enumerate(f, 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0].upper() in HTTP_METHODS:
                if len(parts[1].split()) > 1:
                    raise ValueError(_TRAILING_TEXT.format(line_num=line_num))
                entries.append(UrlEntry(url=parts[1], method=parts[0].upper()))
            elif len(parts) == 1 and parts[0].upper() in HTTP_METHODS:
                # A bare HTTP method with no URL (e.g. "POST") is malformed.
                raise ValueError(
                    f"Invalid line {line_num} in URL file (HTTP method with no URL): {raw_line!r}"
                )
            elif len(parts) == 2 and parts[0].isalpha() and parts[0].upper() not in HTTP_METHODS:
                # First token looks like a method but is not a recognized one;
                # treating it as the URL would silently drop the real URL in
                # parts[1]. Reject it so the typo is surfaced.
                raise ValueError(
                    f"Invalid line {line_num} in URL file (unknown HTTP method {parts[0]!r})"
                )
            else:
                if len(parts) == 2:
                    raise ValueError(_TRAILING_TEXT.format(line_num=line_num))
                entries.append(UrlEntry(url=parts[0]))

    if not entries:
        raise ValueError(f"URL file is empty: {path}")
    return entries


async def run_multi_url(
    url_entries: list[UrlEntry],
    base_config: BenchmarkConfig,
) -> list[MultiUrlResult]:
    """Run benchmarks sequentially for each URL and collect results.

    One :class:`~pywrkr.config.Interrupt` and one pair of signal handlers serve
    every endpoint. SIGINT/SIGTERM stops the endpoint in flight, skips the rest,
    and the combined summary and ``--json`` still cover the endpoints that ran
    (the last one partial, ``"interrupted": true``). A per-endpoint handler used
    to end only the current endpoint, so the run carried on and never wrote the
    combined file.

    Raises:
        ValueError: ``--baseline``/``--save-baseline`` cannot work for these
            entries: a glob, the same file twice, or two entries with one
            endpoint key (see :func:`pywrkr.multi_baseline.check_multi_url_baseline`).
            Or a CSV or HTML report of an endpoint would replace another file of
            the run (see :func:`pywrkr.reporting.check_report_paths`).
            Raised before any request is sent.
        CABundleError: The CA bundle cannot be used and the run would open it
            (verification on and an https or wss endpoint or step). Raised before
            any endpoint runs.
        OutputWriteError: The combined ``--json`` file could not be written; the
            results are in its ``result`` attribute.
    """
    check_multi_url_baseline(
        url_entries, base_config.baseline, base_config.save_baseline, base_config.json_output
    )
    check_report_paths(
        endpoint_reports(base_config.csv_output, base_config.html_report, len(url_entries)),
        base_config.baseline,
        base_config.save_baseline,
        base_config.json_output,
    )
    check_ca_bundle(
        base_config.ssl_config,
        [e.url for e in url_entries],
        base_config.scenario,
        follow_redirects=base_config.follow_redirects,
    )
    token = _reported_write_failures.set(set())
    interrupt = Interrupt()
    uninstall = interrupt.install()
    try:
        return await _run_multi_url(url_entries, base_config, interrupt)
    finally:
        uninstall()
        _reported_write_failures.reset(token)


def _per_endpoint_path(path: str | None, index: int) -> str | None:
    """Return the per-endpoint variant of an output path, or None.

    ``--html-report`` and ``-e/--csv`` hold one document per run. In
    ``--url-file`` mode every endpoint runs separately and writes its own, so a
    single path would be overwritten once per endpoint and the file that
    survived would describe only the last one. Each endpoint gets ``name-1.ext``,
    ``name-2.ext``, … instead (#449).
    """
    if not path:
        return None
    # A directory (trailing separator or existing) has no name to number: keep
    # it, so the write fails as in single-URL mode instead of writing a sibling.
    seps = {os.sep, "/"} | ({os.altsep} if os.altsep else set())
    if path.endswith(tuple(seps)) or os.path.isdir(path):
        return path
    out = pathlib.Path(path)
    return str(out.with_name(f"{out.stem}-{index}{out.suffix}"))


def endpoint_report_paths(path: str | None, count: int) -> list[str | None]:
    """Return the final report path of each of *count* endpoints, in order.

    A run with one endpoint keeps the path as given.
    """
    if count == 1:
        return [path]
    return [_per_endpoint_path(path, index) for index in range(1, count + 1)]


def endpoint_reports(csv: str | None, html: str | None, count: int = 1) -> list[tuple[str, str]]:
    """List every CSV and HTML report of a run as ``(description, final path)``."""
    reports = []
    for flag, path in (("--csv", csv), ("--html-report", html)):
        for number, final in enumerate(endpoint_report_paths(path, count), 1):
            if final:
                reports.append((flag if count == 1 else f"{flag} for endpoint {number}", final))
    return reports


async def _run_multi_url(
    url_entries: list[UrlEntry],
    base_config: BenchmarkConfig,
    interrupt: Interrupt,
) -> list[MultiUrlResult]:
    results: list[MultiUrlResult] = []
    html_reports = endpoint_report_paths(base_config.html_report, len(url_entries))
    csv_outputs = endpoint_report_paths(base_config.csv_output, len(url_entries))

    for i, entry in enumerate(url_entries, 1):
        if interrupt.interrupted.is_set():
            break
        sep = "\u2500" * 70
        logger.info("\n%s", sep)
        logger.info(
            "  Endpoint %s/%s: %s %s",
            i,
            len(url_entries),
            entry.method,
            loggable_url(entry.url),
        )
        logger.info("%s\n", sep)

        # Clone config with this URL and method, deep-copying all mutable
        # fields so in-place mutation in one iteration cannot leak into the
        # base config or sibling endpoints.
        config = replace(
            base_config,
            url=entry.url,
            method=entry.method,
            headers=dict(base_config.headers),
            cookies=list(base_config.cookies),
            tags=dict(base_config.tags),
            thresholds=list(base_config.thresholds),
            ssl_config=replace(base_config.ssl_config),
            # The combined file is written once, below. Leaving the path on the
            # endpoint would rewrite it per endpoint with that endpoint's data
            # (the last write wins anyway) and report a bad path once per URL.
            json_output=None,
            # --html-report and -e/--csv are one document per run and have no
            # combined form yet, so each endpoint writes its own suffixed file
            # instead of overwriting one path N times (#449). A single-entry file
            # keeps the path as given.
            html_report=html_reports[i - 1],
            csv_output=csv_outputs[i - 1],
            # The baseline is applied once per endpoint after the run (see
            # run_multi_baseline_gate). A single-run gate here would compare every
            # endpoint with the whole baseline file and save it per endpoint (#412).
            baseline=None,
            save_baseline=None,
            fail_on=[],
            strict_config=False,
        )

        started_at = started_at_now()
        # The gate's own stats and duration, so the recorded verdicts are the
        # ones that set the exit code (not the wall time including reporting).
        reported: dict = {}

        def _capture(stats: WorkerStats, duration: float, concurrency: int) -> None:
            reported.update(stats=stats, duration=duration)

        start = time.monotonic()
        if config.users is not None:
            stats, exit_code = await run_user_simulation(
                config, interrupt=interrupt, on_complete=_capture
            )
        else:
            stats, exit_code = await run_benchmark(
                config, interrupt=interrupt, on_complete=_capture
            )
        duration = time.monotonic() - start
        measured = reported.get("duration")
        verdicts = None
        if config.thresholds:
            verdicts = evaluate_thresholds(
                config.thresholds,
                reported.get("stats", stats),
                float(measured if measured is not None else duration),
            )

        results.append(
            MultiUrlResult(
                url=entry.url,
                method=entry.method,
                stats=stats,
                duration=duration,
                exit_code=exit_code,
                started_at=started_at,
                export_errors=list(getattr(config, "_export_errors", None) or []),
                interrupted=interrupt.interrupted.is_set(),
                config=config,
                thresholds=verdicts,
                measured_duration=None if measured is None else float(measured),
            )
        )

    interrupted = interrupt.interrupted.is_set()
    if interrupted and results and not any(r.exit_code == EXIT_INTERRUPTED for r in results):
        # A signal can land between endpoints or during final reporting after a
        # runner returned without the interrupted exit code. The truncated run
        # must still exit 130.
        last = results[-1]
        last.exit_code = combine_exit_codes(last.exit_code, EXIT_INTERRUPTED)

    # Print comparison summary
    print_multi_url_summary(results, interrupted=interrupted)

    # Judge save eligibility on the benchmark's results before applying the gate.
    save_baseline = bool(results and base_config.save_baseline)
    skip_reason = None
    if save_baseline:
        skip_reason = _save_skip_reason(
            results, interrupted, output_write_failed=bool(_reported_write_failures.get())
        )

    # Before --json, so the recorded exit codes include the gate's verdict.
    if results and base_config.baseline:
        run_multi_baseline_gate(results, url_entries, base_config, interrupted)

    json_output = base_config.json_output
    if json_output:
        try:
            _write_multi_url_json(json_output, results, base_config, interrupted)
        except OutputWriteError:
            if save_baseline:
                save_multi_url_baseline(
                    results,
                    base_config,
                    interrupted,
                    "the combined JSON report could not be written",
                )
            raise
        logger.info("  JSON results written to: %s", json_output)

    if save_baseline:
        prior_exit_code = results[-1].exit_code
        save_multi_url_baseline(results, base_config, interrupted, skip_reason)
        if (
            json_output
            and results[-1].exit_code != prior_exit_code
            and _can_refresh_json_output(json_output)
        ):
            _write_multi_url_json(json_output, results, base_config, interrupted)

    return results


def _write_multi_url_json(
    path: str, results: list[MultiUrlResult], config: BenchmarkConfig, interrupted: bool
) -> None:
    data = build_multi_url_json(results, interrupted=interrupted, config=config)
    try:
        write_json_output(path, data)
    except OSError as exc:
        raise OutputWriteError(
            output_write_message("JSON results", path, exc), result=results
        ) from exc


def _can_refresh_json_output(path: str) -> bool:
    """Refresh regular files only, excluding stdout even when it is redirected."""
    if not os.path.isfile(path):
        return False
    # On macOS /dev/stdout resolves to /dev/fd/1. Its device number
    # differs from fstat(1) even when both share a regular file's offset.
    if os.path.realpath(path) == "/dev/fd/1":
        return False
    try:
        return not os.path.samefile(path, 1)
    except OSError:
        # Stdout can be closed even when a report path is writable.
        return True
