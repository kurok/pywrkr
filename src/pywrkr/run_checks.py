"""The rules that run options must keep, shared by the CLI and the library.

Each rule is written once and raises ``ValueError`` before any load is sent. The
CLI turns that into a usage error (exit 64). A message calls an option by its
:class:`~pywrkr.config.BenchmarkConfig` field, or by the name that *names* gives
for the field, so the CLI can show its flags.
"""

from __future__ import annotations

import math
from numbers import Integral, Real
from typing import Mapping
from urllib.parse import urlparse

from pywrkr import reporting
from pywrkr.config import (
    BenchmarkConfig,
    check_cookie,
    check_header,
    check_max_response_bytes,
    check_method,
    check_url_chars,
    check_url_scheme,
    default_step_name,
    loggable_url,
)
from pywrkr.streaming import MIN_EXPORT_INTERVAL

_FIELD_NAMES: Mapping[str, str] = {}


def _check_number(value: object, name: str, *, whole: bool = False) -> None:
    """Refuse a value that is not a number. ``True`` counts as 1 in Python, but not here.

    Raises:
        ValueError: *value* is a bool or no number, or with *whole* no integer.
    """
    kind = Integral if whole else Real
    if isinstance(value, bool) or not isinstance(value, kind):
        noun = "a whole number" if whole else "a number"
        raise ValueError(f"{name} must be {noun}, got {value!r}")


def check_load_options(config: BenchmarkConfig, names: Mapping[str, str] = _FIELD_NAMES) -> None:
    """Refuse load settings that cannot work, alone or together.

    Without this, ``duration=0`` never ends, ``connections=0`` returns an empty
    run that counts as passed, and a ramp longer than the run never reaches its
    users.

    Raises:
        ValueError: A value has the wrong type or is out of range, or two options do not fit.
    """

    def name(field: str) -> str:
        return names.get(field, field)

    # Only these can be left out: a worker compares or divides by the others.
    optional = ("users", "num_requests", "duration")
    for field in ("connections", "threads", "users", "num_requests"):
        value = getattr(config, field)
        if value is None and field in optional:
            continue
        if value is not None:
            _check_number(value, name(field), whole=True)
        if value is None or not 1 <= value < math.inf:
            raise ValueError(f"{name(field)} must be finite and at least 1, got {value}")
    for field in ("duration", "timeout_sec"):
        value = getattr(config, field)
        if value is None and field in optional:
            continue
        if value is not None:
            _check_number(value, name(field))
        if value is None or not 0 < value < math.inf:
            raise ValueError(f"{name(field)} must be finite and greater than 0, got {value}")
    for field in ("ramp_up", "think_time"):
        value = getattr(config, field)
        if value is not None:
            _check_number(value, name(field))
        if value is None or not 0 <= value < math.inf:
            raise ValueError(f"{name(field)} must be finite and >= 0, got {value}")
    if config.think_time_jitter is not None:
        _check_number(config.think_time_jitter, name("think_time_jitter"))
    if config.think_time_jitter is None or not 0.0 <= config.think_time_jitter <= 1.0:
        raise ValueError(
            f"{name('think_time_jitter')} must be between 0 and 1, got {config.think_time_jitter}"
        )

    if config.users is not None:
        if config.num_requests is not None:
            raise ValueError(
                f"{name('users')} cannot be combined with {name('num_requests')}; "
                f"virtual users run for a {name('duration')}"
            )
        if config.duration is None:
            raise ValueError(f"{name('users')} requires {name('duration')}")
    if config.duration is None and config.num_requests is None:
        raise ValueError(
            f"Set {name('duration')} or {name('num_requests')}: nothing would end the run"
        )
    if config.ramp_up and config.duration is not None and config.ramp_up >= config.duration:
        raise ValueError(
            f"{name('ramp_up')} ({config.ramp_up}s) must be less than "
            f"{name('duration')} ({config.duration}s)"
        )
    check_rate_options(config, names)


def check_request_options(config: BenchmarkConfig, names: Mapping[str, str] = _FIELD_NAMES) -> None:
    """Refuse an invalid method, header, static cookie or response limit.

    Raises:
        ValueError: The method, header mapping or list of cookie strings has
            an invalid type or contains malformed request data.
    """
    check_max_response_bytes(
        config.max_response_bytes, names.get("max_response_bytes", "max_response_bytes")
    )
    check_method(config.method, names.get("method", "method"))
    option = names.get("headers", "headers")
    if not isinstance(config.headers, Mapping):
        raise ValueError(f"{option} must be a mapping, got {type(config.headers).__name__}")
    for name, value in config.headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError(f"{option}: names and values must be strings")
        check_header(name, value, option)
    option = names.get("cookies", "cookies")
    if not isinstance(config.cookies, list):
        raise ValueError(f"{option} must be a list of strings")
    for cookie in config.cookies:
        check_cookie(cookie, option)


def check_rate_options(config: BenchmarkConfig, names: Mapping[str, str] = _FIELD_NAMES) -> None:
    """Refuse a rate, ramp, floor or traffic profile that cannot take effect.

    Raises:
        ValueError: A value has the wrong type or is out of range, or an option that it
            needs is missing.
    """

    def name(field: str) -> str:
        return names.get(field, field)

    for field in ("rate", "rate_ramp"):
        value = getattr(config, field)
        if value is None:
            continue
        _check_number(value, name(field))
        if not 0 < value < math.inf:
            raise ValueError(f"{name(field)} must be finite and greater than 0, got {value}")
    for field, needed in (
        ("fail_on_rate", ("rate",)),
        ("rate_ramp", ("rate", "duration")),
        ("traffic_profile", ("rate", "duration")),
    ):
        if getattr(config, field) is None:
            continue
        for other in needed:
            if getattr(config, other) is None:
                raise ValueError(f"{name(field)} requires {name(other)}")
    if config.fail_on_rate is not None:
        _check_number(config.fail_on_rate, name("fail_on_rate"))
    if config.fail_on_rate is not None and not 0 < config.fail_on_rate <= 100:
        raise ValueError(
            f"{name('fail_on_rate')} must be a percentage of {name('rate')} above 0 and up to "
            f"100, got {float(config.fail_on_rate):g}"
        )
    if config.traffic_profile is not None and config.rate_ramp is not None:
        raise ValueError(f"{name('traffic_profile')} cannot be combined with {name('rate_ramp')}")


def check_export_options(config: BenchmarkConfig, names: Mapping[str, str] = _FIELD_NAMES) -> None:
    """Refuse a metrics export that cannot work, before the run instead of after it.

    A message shows an endpoint only through :func:`loggable_url`, because it can
    carry credentials.

    Raises:
        ValueError: The interval has nowhere to export to or is too short, an
            endpoint is not a usable URL, or the OpenTelemetry packages are missing.
    """

    def name(field: str) -> str:
        return names.get(field, field)

    if config.otel_endpoint and not reporting.OTEL_AVAILABLE:
        raise ValueError(
            f"{name('otel_endpoint')} requires the OpenTelemetry packages, which are not "
            "installed. Install them with: pip install 'pywrkr[otel]'"
        )

    interval = config.export_interval
    if interval is not None:
        if not (config.otel_endpoint or config.prom_remote_write):
            raise ValueError(
                f"{name('export_interval')} needs somewhere to export to; add "
                f"{name('otel_endpoint')} and/or {name('prom_remote_write')}"
            )
        _check_number(interval, name("export_interval"))
        if not MIN_EXPORT_INTERVAL <= interval < math.inf:
            raise ValueError(
                f"{name('export_interval')} must be finite and at least "
                f"{MIN_EXPORT_INTERVAL:g}s, got {float(interval):g}s"
            )

    for field in ("otel_endpoint", "prom_remote_write"):
        value = getattr(config, field)
        if not value:
            continue
        option = name(field)
        # The messages hold a position or loggable_url text, never the value.
        check_url_chars(value, f" in {option}")
        check_url_scheme(value, f" in {option}")
        parts = urlparse(value)
        has_host = bool(parts.hostname)
        try:
            port_ok = parts.port is None or parts.port >= 1
        except ValueError:  # not a number, or outside 0-65535
            port_ok = False
        if not port_ok:
            raise ValueError(f"{option} has an invalid port, got {loggable_url(value)}")
        if not has_host:
            raise ValueError(f"{option} needs a host, got {loggable_url(value)}")


def check_step_thresholds(config: BenchmarkConfig, names: Mapping[str, str] = _FIELD_NAMES) -> None:
    """Refuse a ``step:`` threshold that cannot mean anything.

    A name that the scenario does not define is a typo, while no scenario at all
    is the wrong mode, so they get separate messages. Leaving either to the gate
    would report an unmeasured metric after a run that need not have happened.

    Raises:
        ValueError: A threshold names a step that the run does not have.
    """
    option = names.get("thresholds", "thresholds")
    wanted = {step for t in config.thresholds if (step := getattr(t, "step", None)) is not None}
    if not wanted:
        return
    if config.scenario is None:
        raise ValueError(
            f"{option} 'step:{', '.join(sorted(wanted))} ...' needs "
            f"{names.get('scenario', 'scenario')}: there are no steps to measure without one"
        )
    known = {
        step.name or default_step_name(step.method, step.path) for step in config.scenario.steps
    }
    unknown = sorted(wanted - known)
    if unknown:
        raise ValueError(
            f"{option} names step(s) the scenario does not define: "
            + ", ".join(repr(step) for step in unknown)
            + ". Known steps: "
            + ", ".join(repr(step) for step in sorted(known))
        )
