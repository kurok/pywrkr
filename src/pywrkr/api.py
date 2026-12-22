"""The public Python API.

pywrkr is pure Python, which is the one thing it has that k6, wrk and Gatling
do not: it can run *inside* a test suite, a notebook, or an orchestration
script rather than only as a subprocess.

    import pywrkr

    result = pywrkr.run("https://api.example.com/health", connections=50, duration=30)
    assert result.percentiles.p95 < 0.3

The CLI and this API are two front-ends over one schema: :meth:`Result.to_dict`
returns exactly what ``--json`` writes, because both are produced by the same
builder. Threshold verdicts come back on the result instead of becoming an
``exit()``; the CLI is what maps them to exit codes.

Nothing here prints, exits, or installs signal handlers.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from pywrkr.backends import (
    check_ca_bundle,
    check_credentials_over_tls,
    credentials_in_use,
)
from pywrkr.config import (
    BenchmarkConfig,
    SSLConfig,
    Threshold,
    WorkerStats,
    check_basic_auth,
    check_scenario_steps,
    check_verbosity,
    validate_target_url,
)
from pywrkr.exit_codes import (
    EXIT_EXPORT_FAILED,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_THRESHOLD,
    combine_exit_codes,
)
from pywrkr.feeders import validate_unique_capacity
from pywrkr.reporting import (
    build_results_dict,
    evaluate_thresholds,
    parse_threshold,
    started_at_now,
)
from pywrkr.workers import LiveStats, run_benchmark, run_user_simulation

__all__ = [
    "EXIT_THRESHOLD_BREACH",
    "Config",
    "Latency",
    "LiveStats",
    "Percentiles",
    "Result",
    "ThresholdVerdict",
    "arun",
    "run",
]

#: The configuration object. Alias rather than a parallel type, so the library
#: and the CLI cannot drift apart in what a run can be asked to do.
Config = BenchmarkConfig

#: Exit code the CLI uses for a breached threshold; mirrored on Result so a
#: caller can reproduce CLI semantics without importing anything else.
EXIT_THRESHOLD_BREACH = EXIT_THRESHOLD


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Latency:
    """Latency summary in seconds."""

    min: float = 0.0
    max: float = 0.0
    mean: float = 0.0
    median: float = 0.0
    stdev: float = 0.0


@dataclass(frozen=True)
class Percentiles:
    """Latency percentiles in seconds.

    Indexable as well as attribute-addressed, so tail percentiles that only
    exist for large samples (``p99.9``) stay reachable::

        result.percentiles.p95
        result.percentiles["p99.9"]
    """

    _values: Mapping[str, float] = field(default_factory=dict)

    def __getitem__(self, key: str) -> float:
        return self._values[key]

    def __contains__(self, key: object) -> bool:
        return key in self._values

    def get(self, key: str, default: "float | None" = None) -> "float | None":
        return self._values.get(key, default)

    def as_dict(self) -> dict[str, float]:
        return dict(self._values)

    @property
    def p50(self) -> float:
        return self._values.get("p50", 0.0)

    @property
    def p75(self) -> float:
        return self._values.get("p75", 0.0)

    @property
    def p90(self) -> float:
        return self._values.get("p90", 0.0)

    @property
    def p95(self) -> float:
        return self._values.get("p95", 0.0)

    @property
    def p99(self) -> float:
        return self._values.get("p99", 0.0)


@dataclass(frozen=True)
class ThresholdVerdict:
    """The outcome of one ``--threshold``-style expression."""

    expression: str
    metric: str
    #: The measured value, or None when the run could not produce this metric.
    #: A threshold on an unmeasurable metric fails; see
    #: :func:`pywrkr.reporting.evaluate_thresholds`.
    actual: "float | None"
    passed: bool

    @property
    def measured(self) -> bool:
        return self.actual is not None


@dataclass(frozen=True)
class Result:
    """Everything one run produced.

    The canonical form is :meth:`to_dict`, which is byte-for-byte the structure
    the CLI writes with ``--json``. The typed accessors below read from it, so
    the two can never disagree.
    """

    _data: Mapping[str, Any]
    stats: WorkerStats
    thresholds: tuple[ThresholdVerdict, ...] = ()

    # -- canonical forms ---------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Return the results as the CLI's ``--json`` structure."""
        return copy.deepcopy(dict(self._data))

    def to_json(self, indent: "int | None" = 2) -> str:
        """Serialize the results exactly as ``--json`` would write them."""
        return json.dumps(self.to_dict(), indent=indent, allow_nan=False)

    # -- headline numbers --------------------------------------------------

    @property
    def duration(self) -> float:
        """Wall-clock seconds the run actually took."""
        return float(self._data.get("duration_sec", 0.0))

    @property
    def total_requests(self) -> int:
        return int(self._data.get("total_requests", 0))

    @property
    def total_errors(self) -> int:
        return int(self._data.get("total_errors", 0))

    @property
    def requests_per_sec(self) -> float:
        return float(self._data.get("requests_per_sec", 0.0))

    @property
    def error_rate(self) -> float:
        """Errors as a percentage of requests."""
        total = self.total_requests
        return (self.total_errors / total * 100) if total else 0.0

    @property
    def total_bytes(self) -> int:
        return int(self._data.get("total_bytes", 0))

    @property
    def latency(self) -> Latency:
        return Latency(**{k: float(v) for k, v in (self._data.get("latency") or {}).items()})

    @property
    def percentiles(self) -> Percentiles:
        return Percentiles({k: float(v) for k, v in (self._data.get("percentiles") or {}).items()})

    @property
    def status_codes(self) -> dict[int, int]:
        return {int(k): int(v) for k, v in (self._data.get("status_codes") or {}).items()}

    @property
    def error_types(self) -> dict[str, int]:
        return dict(self._data.get("error_types") or {})

    @property
    def http_versions(self) -> dict[str, int]:
        """Negotiated protocol counts, e.g. ``{"2": 1000}``."""
        return dict(self._data.get("http_versions") or {})

    @property
    def rps_timeline(self) -> list[tuple[float, int]]:
        """``(seconds_from_start, requests_in_interval)`` pairs, one per worker interval.

        Each worker (connection or virtual user) contributes its own entries, so
        ``-c 2`` gives two entries per interval. An entry is stamped at the start
        of its interval, which closes at the first completion at least a second
        later and so may cover more than one second. Kept for compatibility; use
        :attr:`rps_per_second` for a per-second series.
        """
        return [(float(ts), int(count)) for ts, count in self._data.get("rps_timeline") or []]

    @property
    def rps_per_second(self) -> list[int]:
        """Completed requests per whole second since the run start.

        Index *i* covers second ``[i, i+1)``; idle seconds are ``0`` and the
        length is ``ceil`` of the configured duration for ``-d`` (of the actual
        duration for ``-n``). The last slot includes requests in flight at the
        deadline. Empty when not collected (for example a distributed node that
        predates the field).
        """
        return [int(c) for c in self._data.get("rps_per_second") or []]

    @property
    def steps(self) -> dict[str, dict[str, Any]]:
        """Per-step stats for scenario runs, keyed by step name."""
        return copy.deepcopy(dict(self._data.get("step_stats") or {}))

    # -- verdicts ----------------------------------------------------------

    @property
    def passed(self) -> bool:
        """True when every threshold passed (vacuously true with none).

        Threshold-only: see :attr:`all_failed` for a run where nothing succeeded;
        for the CLI's overall verdict use :attr:`exit_code`.
        """
        return all(v.passed for v in self.thresholds)

    @property
    def all_failed(self) -> bool:
        """True when requests were made and every one of them failed.

        Independent of :attr:`passed`, which only reflects thresholds.
        """
        return self.total_errors > 0 and self.total_errors >= self.total_requests

    @property
    def crashed_workers(self) -> int:
        """Connections or virtual users that died of an unexpected exception.

        Their remaining load was never sent and they add nothing to
        :attr:`total_errors`. Any crash makes :attr:`exit_code` 1 or stronger.
        """
        return int(self._data.get("crashed_workers", 0))

    @property
    def export_errors(self) -> list[dict[str, str]]:
        """Observability exports that failed, as ``{"exporter", "endpoint", "error"}``.

        Endpoints are redacted. Empty when no export was configured or all
        succeeded.
        """
        return [dict(e) for e in self._data.get("export_errors") or []]

    @property
    def exit_code(self) -> int:
        """The exit code the CLI would use for this result.

        Precedence 2 (threshold breached) > 1 (every request failed, a worker
        crashed or the rate floor failed) > 4 (only the metrics export failed)
        > 0. The library does not compute baseline regressions (code 3). See
        :func:`pywrkr.exit_codes.combine_exit_codes`.
        """
        floor_failed = (self._data.get("rate_verdict") or {}).get("floor_failed", False)
        return combine_exit_codes(
            EXIT_OK if self.passed else EXIT_THRESHOLD,
            EXIT_FAILED if self.all_failed or self.crashed_workers or floor_failed else EXIT_OK,
            EXIT_EXPORT_FAILED if self.export_errors else EXIT_OK,
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"Result(requests={self.total_requests}, errors={self.total_errors}, "
            f"rps={self.requests_per_sec:.1f}, p95={self.percentiles.p95:.4f}s, "
            f"passed={self.passed})"
        )


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def _coerce_thresholds(raw: "Iterable[str | Threshold] | None") -> list[Threshold]:
    """Accept threshold expressions as strings or already-parsed objects."""
    parsed: list[Threshold] = []
    for item in raw or ():
        parsed.append(item if isinstance(item, Threshold) else parse_threshold(item))
    return parsed


def _check_load_options(config: BenchmarkConfig) -> None:
    """Refuse load settings that cannot work, by the rules the CLI applies.

    Without this, ``duration=0`` never ends, ``threads=0`` divides by zero and
    ``connections=0`` returns an empty run that counts as passed.

    Raises:
        ValueError: A value is out of range, or nothing ends the run.
    """
    for name in ("connections", "threads", "users", "num_requests"):
        value = getattr(config, name)
        if value is not None and not 1 <= value < math.inf:
            raise ValueError(f"{name} must be finite and at least 1, got {value}")
    for name in ("duration", "timeout_sec", "rate", "rate_ramp", "export_interval"):
        value = getattr(config, name)
        if value is not None and not 0 < value < math.inf:
            raise ValueError(f"{name} must be finite and greater than 0, got {value}")
    for name in ("ramp_up", "think_time"):
        value = getattr(config, name)
        if not 0 <= value < math.inf:
            raise ValueError(f"{name} must be finite and >= 0, got {value}")
    if config.fail_on_rate is not None:
        if config.rate is None:
            raise ValueError("fail_on_rate requires rate")
        if not 0 < config.fail_on_rate <= 100:
            raise ValueError(f"fail_on_rate must be in (0, 100], got {config.fail_on_rate}")
    if config.rate_ramp is not None:
        if config.rate is None:
            raise ValueError("rate_ramp requires rate")
        if config.duration is None:
            raise ValueError("rate_ramp requires duration")
    if config.traffic_profile is not None:
        if config.rate is None:
            raise ValueError("traffic_profile requires rate")
        if config.duration is None:
            raise ValueError("traffic_profile requires duration")
        if config.rate_ramp is not None:
            raise ValueError("traffic_profile cannot be combined with rate_ramp")
    if not 0.0 <= config.think_time_jitter <= 1.0:
        raise ValueError(
            f"think_time_jitter must be between 0 and 1, got {config.think_time_jitter}"
        )
    if config.users is not None and config.num_requests is not None:
        raise ValueError("users cannot be combined with num_requests")
    if config.duration is None and config.num_requests is None and config.users is None:
        raise ValueError("Set duration or num_requests: nothing would end the run")


def _build_config(target: "str | BenchmarkConfig", kwargs: dict[str, Any]) -> BenchmarkConfig:
    """Turn a URL plus keywords, or a ready-made Config, into a run config."""
    thresholds = _coerce_thresholds(kwargs.pop("thresholds", None))

    if isinstance(target, BenchmarkConfig):
        if kwargs:
            raise TypeError(
                f"arun(config) takes no other keyword arguments; got {', '.join(sorted(kwargs))}. "
                f"Set them on the Config instead."
            )
        config = copy.copy(target)
        if config.ssl_config == SSLConfig():
            # Untouched default: the environment applies, as for a bare URL.
            # An explicitly set ssl_config is used as given.
            config.ssl_config = SSLConfig.from_env()
        if thresholds:
            config.thresholds = thresholds
    else:
        if not isinstance(target, str):
            raise TypeError("The first argument must be a target URL or a pywrkr.Config")
        # dataclasses.fields, not hasattr: a field declared with
        # field(default_factory=...) is not a class attribute, so hasattr said
        # headers/cookies/tags/thresholds/ssl_config/fail_on did not exist and
        # the public API rejected every one of them.
        known = {f.name for f in dataclasses.fields(BenchmarkConfig)}
        unknown = [k for k in kwargs if k not in known or k == "url"]
        if unknown:
            message = f"Unknown option(s): {', '.join(sorted(unknown))}"
            if "url" in unknown:
                # Previously this slipped through and surfaced as
                # "got multiple values for keyword argument 'url'".
                message += ". The target URL is the first argument."
            raise TypeError(message)
        if "ssl_config" not in kwargs:
            # Like the CLI, read PYWRKR_SSL_VERIFY / PYWRKR_CA_BUNDLE /
            # PYWRKR_ALLOW_INSECURE_CREDENTIALS when the caller gave no setting.
            kwargs["ssl_config"] = SSLConfig.from_env()
        config = BenchmarkConfig(url=target, thresholds=thresholds, **kwargs)

    # arun never runs the WebSocket runner, so ws:// and wss:// are refused.
    validate_target_url(config.url)
    # A scenario base_url is not checked: like the CLI, which reads it only when
    # no target URL is given, the library always has a target URL, so it is unused.
    check_scenario_steps(config)
    if config.basic_auth is not None:
        check_basic_auth(config.basic_auth)
    check_verbosity(config.verbosity)
    _check_load_options(config)
    if config.scenario is not None and config.scenario.data:
        validate_unique_capacity(
            config.scenario.data,
            config.users or config.connections,
            config.num_requests,
            len(config.scenario.steps),
        )
    check_ca_bundle(config.ssl_config, [config.url], config.scenario)
    check_credentials_over_tls(config, [config.url])
    if config.ssl_config.allow_insecure_credentials and credentials_in_use(config, [config.url]):
        logger.warning(
            "Credentials are sent without certificate verification "
            "(allow_insecure_credentials is set)."
        )

    # Library mode: no banner and no result printing. Quiet mode also skips
    # print_results, so the json/csv/html-report paths on a Config are not
    # written.
    config._quiet = True
    return config


async def arun(
    target: "str | BenchmarkConfig",
    *,
    on_tick: Callable[[LiveStats], None] | None = None,
    **kwargs: Any,
) -> Result:
    """Run a benchmark and return its :class:`Result`.

    Safe to await from inside an existing event loop — it never calls
    ``asyncio.run``. Nothing is printed, no signal handlers are installed, and
    a breached threshold comes back as a verdict rather than an exit.

    Args:
        target: A URL, or a fully built :class:`Config`.
        on_tick: Called about once a second with a :class:`LiveStats` snapshot.
            An exception from it is logged and the run continues.
        **kwargs: Any :class:`Config` field, when *target* is a URL.
            ``thresholds`` also accepts expression strings such as
            ``"p95 < 300ms"``.

    Returns:
        A :class:`Result` whose ``to_dict()`` matches the CLI's JSON output.

    Raises:
        TypeError: The target or an option is not usable.
        ValueError: The target URL is not usable (blank, a scheme other than
            http or https, no host, or a port outside 1-65535), or a load
            option is out of range (for example ``duration=0``).
        InsecureCredentialsError: Credentials (basic auth, cookies, credential
            headers, URL userinfo) would go to an https target without
            verification. Verify (``PYWRKR_SSL_VERIFY=1`` is read when no
            ``ssl_config`` is given) or set
            ``SSLConfig(allow_insecure_credentials=True)``.
        CABundleError: ``ssl_config.ca_bundle`` cannot be used and the run would
            open it (verification on and an https or wss target or step).
    """
    config = _build_config(target, dict(kwargs))
    reported: dict[str, Any] = {}

    def _capture(stats: WorkerStats, duration: float, concurrency: int) -> None:
        reported.update(stats=stats, duration=duration, concurrency=concurrency)

    started_at = started_at_now()
    runner = run_user_simulation if config.users is not None else run_benchmark
    stats, _ = await runner(
        config,
        on_tick=on_tick,
        install_signal_handlers=False,
        on_complete=_capture,
    )

    # The run reports against its measured wall clock, not the configured
    # duration; taking the number it used keeps rps identical to the CLI's.
    return build_result(
        reported.get("stats", stats),
        config,
        float(reported.get("duration", config.duration or 0.0)),
        connections=reported.get("concurrency"),
        started_at=started_at,
        export_errors=getattr(config, "_export_errors", None),
    )


def run(
    target: "str | BenchmarkConfig",
    *,
    on_tick: Callable[[LiveStats], None] | None = None,
    **kwargs: Any,
) -> Result:
    """Blocking wrapper around :func:`arun`, for scripts and test suites.

    Raises:
        CABundleError: As for :func:`arun`.
        RuntimeError: Called from a running event loop, where it would deadlock
            or nest ``asyncio.run``. Await :func:`arun` there instead.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(
            "pywrkr.run() cannot be called from a running event loop. "
            "Use `await pywrkr.arun(...)` instead."
        )
    return asyncio.run(arun(target, on_tick=on_tick, **kwargs))


def build_result(
    stats: WorkerStats,
    config: BenchmarkConfig,
    duration: float,
    connections: "int | None" = None,
    started_at: "str | None" = None,
    export_errors: "Sequence[Mapping[str, str]] | None" = None,
) -> Result:
    """Assemble a :class:`Result` from raw stats.

    Exposed for callers that drive the worker coroutines themselves and still
    want the typed result object.
    """
    concurrency = connections if connections is not None else (config.users or config.connections)
    evaluated = evaluate_thresholds(config.thresholds, stats, duration)
    data = build_results_dict(
        stats,
        duration,
        concurrency,
        config,
        started_at=started_at,
        export_errors=export_errors,
        threshold_results=evaluated,
    )
    verdicts = tuple(
        ThresholdVerdict(
            expression=threshold.raw_expr,
            metric=threshold.metric,
            actual=actual,
            passed=passed,
        )
        for threshold, actual, passed in evaluated
    )
    return Result(_data=data, stats=stats, thresholds=verdicts)
