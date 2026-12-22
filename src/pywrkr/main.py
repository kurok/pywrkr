#!/usr/bin/env python3
"""
pywrkr - A Python HTTP benchmarking tool inspired by wrk and Apache ab,
with extended statistics.

Usage:
    python pywrkr.py -c 100 -d 10 -t 4 http://localhost:8080/
    python pywrkr.py -n 1000 -c 50 http://localhost:8080/
"""

import argparse
import asyncio
import dataclasses
import glob
import json
import logging
import math
import os
import stat
import sys
from typing import NoReturn
from urllib.parse import urlparse

from pywrkr import ci, reporting
from pywrkr.backends import (
    HTTP2_INSTALL_HINT,
    CABundleError,
    InsecureCredentialsError,
    check_ca_bundle,
    check_credentials_over_tls,
    credentials_in_use,
    http2_available,
    run_uses_tls,
)
from pywrkr.compare import (
    COMPARE_FORMATS,
    EXIT_REGRESSION,
    ResultsError,
    compare_results,
    is_autofind_result,
    load_baseline,
    load_results,
    parse_fail_on,
    render_report,
)
from pywrkr.config import (
    DEFAULT_CONNECTIONS,
    DEFAULT_DURATION,
    DEFAULT_MASTER_PORT,
    DEFAULT_THREADS,
    DEFAULT_TIMEOUT,
    DEFAULT_WS_CLOSE_TIMEOUT,
    DEFAULT_WS_MAX_MESSAGE_SIZE,
    DEFAULT_WS_MESSAGE_INTERVAL,
    DEFAULT_WS_RECONNECT_DELAY,
    AutofindConfig,
    BenchmarkConfig,
    Interrupt,
    Scenario,
    ScenarioParseError,
    SSLConfig,
    Threshold,
    WebSocketConfig,
    check_basic_auth,
    check_url_chars,
    check_url_scheme,
    check_verbosity,
    default_step_name,
    load_scenario,
    loggable_url,
    validate_scenario_templates,
    validate_target_url,
)
from pywrkr.distributed import (
    DEFAULT_WORKER_WAIT_TIMEOUT,
    check_master_auth,
    check_worker_auth,
    normalize_host,
    run_master,
    run_worker_node,
)
from pywrkr.exit_codes import (
    EXIT_EXPORT_FAILED,
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_THRESHOLD,
    EXIT_USAGE,
    autofind_exit_code,
    combine_exit_codes,
)
from pywrkr.feeders import FEEDER_STRATEGIES, load_feeder, validate_unique_capacity
from pywrkr.har_import import HarImportConfig, convert_har
from pywrkr.multi_baseline import check_multi_url_baseline, load_multi_baseline
from pywrkr.multi_url import _per_endpoint_path, load_url_file, run_multi_url
from pywrkr.netguard import DENY_PRIVATE_ENV, deny_private_targets
from pywrkr.openapi_import import (
    SAFE_METHODS,
    OpenApiImportConfig,
    SpecError,
    SpecFetchError,
    convert_openapi,
)
from pywrkr.reporting import OutputWriteError, check_baseline_paths, parse_threshold
from pywrkr.streaming import MIN_EXPORT_INTERVAL
from pywrkr.terminal import safe_text
from pywrkr.traffic_profiles import parse_traffic_profile
from pywrkr.websockets import is_websocket_url, run_websocket_benchmark
from pywrkr.workers import (
    apply_verbosity_logging,
    run_autofind,
    run_benchmark,
    run_user_simulation,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


_FLAG_BASIC_AUTH = "--basic-auth (-A)"
_FLAG_HEADER = "--header (-H)"
_FLAG_COOKIE = "--cookie (-C)"

#: Largest ``@FILE`` credential file read; a real one holds a few lines.
_CRED_FILE_MAX = 65536

_CTRL_MESSAGE = "may not contain CR, LF or NUL"


def _header_check(s: str) -> tuple[str, str]:
    """Split a 'Name: Value' header line into a (name, value) tuple.

    Raises:
        ValueError: the line has no colon, or holds CR, LF or NUL. The message
            never contains the line, because it may carry a token.
    """
    if ":" not in s:
        raise ValueError("Invalid header format (expected 'Name: Value')")
    name, value = s.split(":", 1)
    name, value = name.strip(), value.strip()
    # An embedded CR/LF survives .strip() and is a header-injection attempt as
    # far as the HTTP client is concerned. Refusing it here beats failing every
    # request once the run is underway.
    if any(c in name or c in value for c in "\r\n\0"):
        raise ValueError(f"Invalid header: names and values {_CTRL_MESSAGE}")
    return name, value


def parse_header(s: str) -> tuple[str, str]:
    """Parse a 'Name: Value' header string into a (name, value) tuple."""
    try:
        return _header_check(s)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _check_cookie(value: str, where: str) -> None:
    """Refuse a cookie with CR, LF or NUL (header injection), whatever its source.

    Raises:
        ValueError: naming *where* the value came from, never the value.
    """
    if any(c in value for c in "\r\n\0"):
        raise ValueError(f"{where}: a cookie {_CTRL_MESSAGE}")


def _split_credential_lines(text: str, where: str) -> list[tuple[int, str]]:
    """Split *text* into (line number, line) pairs for a credential source.

    Only ``\\n`` separates lines (a vertical tab or form feed is data), and one
    trailing CR is dropped. A CR or NUL left inside a line is refused, with the
    line number and never the value. Whitespace-only lines are skipped.
    """
    lines = []
    for number, line in enumerate(text.split("\n"), start=1):
        line = line.removesuffix("\r")
        if "\r" in line or "\0" in line:
            raise argparse.ArgumentTypeError(
                f"{where} line {number}: contains a CR or NUL character"
            )
        if line.strip():
            lines.append((number, line))
    return lines


def _read_credential_lines(path: str, flag: str) -> list[tuple[int, str]]:
    """Read the lines of a credential file, as (line number, line) pairs.

    The file is read as UTF-8 (a BOM is dropped), at most ``_CRED_FILE_MAX``
    bytes. A pipe or ``/dev/fd/N`` works. Nothing in an error holds the content.

    Raises:
        argparse.ArgumentTypeError: the file cannot be read, is too large, is not
            UTF-8, or has no line.
    """

    def fail(reason: str) -> argparse.ArgumentTypeError:
        return argparse.ArgumentTypeError(f"{flag}: cannot read {path}: {reason}")

    try:
        with open(path, "rb") as handle:
            data = handle.read(_CRED_FILE_MAX + 1)
            mode = os.fstat(handle.fileno()).st_mode
    except OSError as e:
        raise fail(e.strerror or type(e).__name__) from None
    except ValueError:  # an embedded NUL in the path
        raise fail("invalid path") from None
    if len(data) > _CRED_FILE_MAX:
        raise fail(f"file too large (more than {_CRED_FILE_MAX} bytes)")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise fail("not valid UTF-8") from None
    lines = _split_credential_lines(text, f"{flag}: {path}")
    if not lines:
        raise fail("file is empty")
    if os.name == "posix" and stat.S_ISREG(mode) and mode & 0o044:
        print(
            f"WARNING: {flag}: {path} is readable by other users; run chmod 600 on it",
            file=sys.stderr,
        )
    return lines


def _basic_auth_arg(s: str) -> str:
    """``-A`` converter: ``user:pass``, or ``@FILE`` holding one such line."""
    if not s.startswith("@") or ":" in s:
        return s
    lines = _read_credential_lines(s[1:], _FLAG_BASIC_AUTH)
    if len(lines) != 1:
        raise argparse.ArgumentTypeError(
            f"{_FLAG_BASIC_AUTH}: {s[1:]} must hold exactly one user:pass line"
        )
    return lines[0][1]


def _header_arg(s: str) -> list[tuple[str, str]]:
    """``-H`` converter: ``Name: Value``, or ``@FILE`` with one such line each."""
    if not s.startswith("@") or ":" in s:
        try:
            return [_header_check(s)]
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e)) from None
    path = s[1:]
    headers = []
    for number, line in _read_credential_lines(path, _FLAG_HEADER):
        try:
            headers.append(_header_check(line))
        except ValueError as e:
            raise argparse.ArgumentTypeError(f"{_FLAG_HEADER}: {path} line {number}: {e}") from None
    return headers


def _cookie_arg(s: str) -> list[str]:
    """``-C`` converter: ``name=value``, or ``@FILE`` with one such line each."""
    if not s.startswith("@") or "=" in s:
        try:
            _check_cookie(s, _FLAG_COOKIE)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e)) from None
        return [s]
    path = s[1:]
    cookies = []
    for number, line in _read_credential_lines(path, _FLAG_COOKIE):
        try:
            _check_cookie(line, f"{_FLAG_COOKIE}: {path} line {number}")
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e)) from None
        cookies.append(line)
    return cookies


class _Parser(argparse.ArgumentParser):
    """ArgumentParser whose usage errors exit ``EXIT_USAGE`` (64) rather than 2.

    Exit 2 belongs to a breached ``--threshold`` or an unsustainable
    ``--autofind``; a CI job must be able to tell "the target is too slow" from
    "the command line is wrong". Every ``parser.error`` call, argparse's own
    failures, and any subparser built with ``parser_class=_Parser`` land here.
    """

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def _finite_float(raw: str) -> float:
    """Parse a load parameter before any mode can start a runner."""
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from None
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"must be finite, got {raw!r}")
    return value


def _add_core_options(parser: argparse.ArgumentParser) -> None:
    """Add core HTTP and connection options to the parser."""
    parser.add_argument("url", nargs="?", default=None, help="Target URL to benchmark")
    parser.add_argument(
        "-c",
        "--connections",
        type=int,
        default=DEFAULT_CONNECTIONS,
        help=f"Number of concurrent connections (default: {DEFAULT_CONNECTIONS})",
    )
    parser.add_argument(
        "-d",
        "--duration",
        type=_finite_float,
        default=None,
        help="Duration of test in seconds (default: 10; mutually exclusive with -n)",
    )
    parser.add_argument(
        "-n",
        "--num-requests",
        type=int,
        default=None,
        help="Total number of requests to make (ab-style; mutually exclusive with -d)",
    )
    parser.add_argument(
        "-t",
        "--threads",
        type=int,
        default=DEFAULT_THREADS,
        help=f"Number of worker groups (default: {DEFAULT_THREADS})",
    )
    parser.add_argument("-m", "--method", default="GET", help="HTTP method (default: GET)")
    parser.add_argument(
        "-H",
        "--header",
        action="extend",
        type=_header_arg,
        default=[],
        dest="headers",
        metavar="HEADER",
        help="HTTP header (e.g. -H 'Content-Type: application/json'), repeatable. "
        "-H @FILE reads one 'Name: Value' per line. A value on the command line is "
        "visible to other local users; use @FILE or PYWRKR_HEADERS for a token",
    )
    parser.add_argument("-b", "--body", default=None, help="Request body string")
    parser.add_argument(
        "-p", "--post-file", default=None, help="File containing POST body data (ab-style)"
    )
    parser.add_argument(
        "-A",
        "--basic-auth",
        default=None,
        type=_basic_auth_arg,
        metavar="user:pass",
        help="Basic HTTP authentication (ab-style); the password may be empty (user:). "
        "-A @FILE reads one user:pass line. A value on the command line is visible to "
        "other local users; use @FILE or PYWRKR_BASIC_AUTH for a password",
    )
    parser.add_argument(
        "-C",
        "--cookie",
        action="extend",
        type=_cookie_arg,
        default=[],
        dest="cookies",
        metavar="name=value",
        help="Cookie 'name=value' (repeatable, ab-style). -C @FILE reads one "
        "name=value per line (a value with no '=' that starts with @ is a file). "
        "A value on the command line is visible to other local users; use @FILE or "
        "PYWRKR_COOKIE for a session cookie",
    )
    parser.add_argument(
        "--no-session-cookies",
        action="store_false",
        dest="session_cookies",
        default=True,
        help="Do not honor Set-Cookie. By default each virtual user keeps its own "
        "cookie jar, so N users look like N sessions; use this to send only the "
        "static -C cookies (e.g. when benchmarking a cache or CDN layer).",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        default=False,
        help="Distributed master: report a run as a success even when some "
        "workers never returned results. Off by default -- a run missing nodes "
        "carried less load than asked for and exits 1",
    )
    parser.add_argument(
        "--follow-redirects",
        action="store_true",
        default=False,
        help="Follow 3xx responses (up to the client's hop limit) instead of "
        "measuring them. Off by default, as in wrk and ab: a followed redirect "
        "never appears in the status-code distribution, its latency covers the "
        "whole chain, and the server chooses which host is actually benchmarked. "
        "Custom headers are not sent to another scheme, host or port",
    )
    parser.add_argument(
        "--http2",
        action="store_true",
        default=False,
        help="Use the HTTP/2-capable backend (requires the extra: "
        f"{HTTP2_INSTALL_HINT}). Over https:// the protocol is negotiated by ALPN "
        "and an HTTP/1.1-only server is reported, not silently accepted; over "
        "http:// HTTP/2 is used with prior knowledge (h2c). Note that -c then "
        "bounds concurrent streams rather than connections",
    )
    parser.add_argument(
        "-k",
        "--keepalive",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable keep-alive (default: on); use --no-keepalive to disable "
        "(close connection after each request). Last flag wins.",
    )
    parser.add_argument(
        "-l",
        "--verify-length",
        action="store_true",
        default=False,
        help="Verify response Content-Length consistency (ab-style)",
    )
    parser.add_argument(
        "-v",
        "--verbosity",
        type=int,
        default=0,
        help=(
            "Verbosity level: 0=quiet (default; 1 is the same), 2=warnings, "
            "3=status code per request, 4=method, URL, status, size, latency per "
            "request (stderr) (0-4)"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=_finite_float,
        default=DEFAULT_TIMEOUT,
        help=f"Request timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--ssl-verify",
        action="store_true",
        default=False,
        help="Verify SSL certificates (default: off, or set PYWRKR_SSL_VERIFY=1)",
    )
    parser.add_argument(
        "--allow-insecure-credentials",
        action="store_true",
        default=False,
        help="Lab use only: allow credentials (-A, -C, credential headers, URL userinfo) "
        "over https/wss without certificate verification. Without it such a run is "
        "refused (or set PYWRKR_ALLOW_INSECURE_CREDENTIALS=1)",
    )
    parser.add_argument(
        "--ca-bundle",
        default=None,
        metavar="FILE",
        help="Path to CA bundle for SSL verification; implies --ssl-verify "
        "(or set PYWRKR_CA_BUNDLE)",
    )
    parser.add_argument(
        "--no-read-body",
        action="store_true",
        default=False,
        help="Release the connection instead of reading the response body. "
        "Opt-in because it changes what is measured: a released response's "
        "latency excludes receiving it, and total_bytes counts only what was "
        "read. Steps that inspect the body still read it. See docs/load-modes.md",
    )
    parser.add_argument(
        "-R",
        "--random-param",
        action="store_true",
        default=False,
        help="Append a unique random query parameter (_cb=<uuid>) to each request "
        "URL to bypass HTTP caching",
    )


def _add_output_options(parser: argparse.ArgumentParser) -> None:
    """Add output format and reporting options to the parser."""
    parser.add_argument(
        "-e",
        "--csv",
        default=None,
        metavar="FILE",
        help="Write CSV percentile table to FILE (ab-style)",
    )
    parser.add_argument(
        "-w",
        "--html",
        action="store_true",
        default=False,
        help="Print results as HTML table (ab-style)",
    )
    parser.add_argument("--json", default=None, metavar="FILE", help="Write JSON results to FILE")
    parser.add_argument(
        "--html-report",
        default=None,
        metavar="FILE",
        help="Generate interactive Gatling-style HTML report to FILE",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Show a live TUI dashboard during the benchmark "
        "(requires rich: pip install pywrkr[tui])",
    )
    parser.add_argument(
        "--latency-breakdown",
        action="store_true",
        default=False,
        help="Show detailed latency breakdown per phase (DNS, TCP connect, TLS, TTFB, transfer)",
    )
    parser.add_argument(
        "--tag",
        action="append",
        default=[],
        dest="tags",
        help="Metadata tag as key=value (repeatable, e.g. --tag environment=prod)",
    )
    parser.add_argument(
        "--otel-endpoint",
        default=None,
        metavar="URL",
        help=(
            "Export metrics to an OpenTelemetry collector via OTLP/HTTP: the collector's "
            "base URL (http://collector:4318; /v1/metrics is added when the URL has no "
            "path) or the full metrics endpoint"
        ),
    )
    parser.add_argument(
        "--prom-remote-write",
        default=None,
        metavar="URL",
        help="Push metrics to a Prometheus Pushgateway-compatible endpoint",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        metavar="FILE_OR_GLOB",
        help="Compare this run against previous --json results and apply --fail-on "
        "rules. A glob (e.g. 'baselines/*.json') averages the runs it matches. With "
        "--url-file: one file saved by a --url-file run (no glob), compared per endpoint",
    )
    parser.add_argument(
        "--save-baseline",
        default=None,
        metavar="FILE",
        help="Write this run's results to FILE for a later --baseline comparison. FILE is "
        "left as it was when the run was interrupted or failed. It must not be the "
        "--baseline or --json file. With --url-file the file holds every endpoint",
    )
    parser.add_argument(
        "--fail-on",
        action="append",
        default=[],
        dest="fail_on",
        metavar="EXPR",
        help="Regression rule against the baseline delta (repeatable), e.g. "
        "--fail-on 'p95 > +10%%' --fail-on 'rps < -5%%'. Exit code 3 when one fires",
    )
    parser.add_argument(
        "--strict-config",
        action="store_true",
        default=False,
        help="Fail (exit 1) instead of warning when the baseline run used a "
        "different load shape (users, connections, duration, host)",
    )
    parser.add_argument(
        "--compare-format",
        choices=list(COMPARE_FORMATS),
        default="table",
        help="Baseline comparison output format (default: table)",
    )
    parser.add_argument(
        "--export-interval",
        type=_finite_float,
        default=None,
        metavar="SECONDS",
        help="Stream metric snapshots to the configured OTel/Prometheus endpoint every "
        "SECONDS instead of only at the end, so a long run is visible live. Counters "
        "stay cumulative; percentiles describe the last interval",
    )
    parser.add_argument(
        "--threshold",
        "--th",
        action="append",
        default=[],
        dest="thresholds",
        help="SLO threshold expression (repeatable, e.g. --threshold 'p95 < 300ms'). "
        "Exit code 2 if any threshold is breached.",
    )


def _add_user_simulation_options(parser: argparse.ArgumentParser) -> None:
    """Add user simulation mode options to the parser."""
    parser.add_argument(
        "-u",
        "--users",
        type=int,
        default=None,
        help="Number of virtual users (enables user simulation mode)",
    )
    parser.add_argument(
        "--ramp-up",
        type=_finite_float,
        default=0,
        help="Ramp-up period in seconds to start all users (default: 0)",
    )
    parser.add_argument(
        "--think-time",
        type=_finite_float,
        default=1.0,
        help="Mean think time in seconds between requests per user (default: 1.0)",
    )
    parser.add_argument(
        "--think-jitter",
        type=_finite_float,
        default=0.5,
        help="Think time jitter factor 0-1 (default: 0.5, e.g. 1s +/-50%%)",
    )


def _add_rate_and_traffic_options(parser: argparse.ArgumentParser) -> None:
    """Add rate limiting and traffic shaping options to the parser."""
    parser.add_argument(
        "--rate",
        type=_finite_float,
        default=None,
        help="Target requests per second (constant rate mode)",
    )
    parser.add_argument(
        "--fail-on-rate",
        type=_finite_float,
        default=None,
        metavar="PERCENT",
        help=(
            "Fail the run (exit 1) when the achieved rate is below PERCENT%% of the "
            "--rate target, e.g. --fail-on-rate 95. Off by default: a run that carried "
            "less load than asked for is reported, but does not fail the build unless "
            "you ask it to. Requires --rate"
        ),
    )
    parser.add_argument(
        "--rate-ramp",
        type=_finite_float,
        default=None,
        help="Linearly ramp rate from --rate to this value over the duration",
    )
    parser.add_argument(
        "--traffic-profile",
        default=None,
        metavar="PROFILE",
        help="Traffic shaping profile. Built-in: sine, step, sawtooth, "
        "square, spike, business-hours. CSV replay: csv:file.csv. "
        "Parameters: 'sine:cycles=3,min=0.2', "
        "'step:levels=100,500,1000', 'spike:interval=10,multiplier=5'. "
        "Requires --rate (used as base/peak rate)",
    )
    parser.add_argument(
        "--scenario",
        default=None,
        metavar="FILE",
        help="Path to a JSON/YAML scenario file for scripted multi-step requests",
    )
    parser.add_argument(
        "--data",
        action="append",
        default=[],
        dest="data",
        metavar="NAME=FILE",
        help="Attach a CSV/JSON data set to the scenario, referenced as "
        "${NAME.column} (repeatable). Overrides a set of the same name in the "
        "scenario file. Requires --scenario",
    )
    parser.add_argument(
        "--data-strategy",
        action="append",
        default=[],
        dest="data_strategies",
        metavar="NAME=STRATEGY",
        help=f"How rows are handed out for a data set (repeatable): "
        f"{', '.join(FEEDER_STRATEGIES)} (default: {FEEDER_STRATEGIES[0]})",
    )


def _add_autofind_options(parser: argparse.ArgumentParser) -> None:
    """Add autofind capacity-testing options to the parser."""
    parser.add_argument(
        "--autofind",
        action="store_true",
        default=False,
        help="Auto-ramp load to find maximum sustainable capacity",
    )
    parser.add_argument(
        "--max-error-rate",
        type=_finite_float,
        default=1.0,
        help="Autofind: stop when error rate exceeds this percent (default: 1.0)",
    )
    parser.add_argument(
        "--max-p95",
        type=_finite_float,
        default=5.0,
        help="Autofind: stop when p95 latency exceeds this in seconds (default: 5.0)",
    )
    parser.add_argument(
        "--step-duration",
        type=_finite_float,
        default=30.0,
        help="Autofind: duration of each step test in seconds (default: 30)",
    )
    parser.add_argument(
        "--start-users",
        type=int,
        default=10,
        help="Autofind: starting number of users (default: 10)",
    )
    parser.add_argument(
        "--max-users",
        type=int,
        default=10000,
        help="Autofind: maximum users to try (default: 10000)",
    )
    parser.add_argument(
        "--step-multiplier",
        type=_finite_float,
        default=2.0,
        help="Autofind: multiply users by this each step (default: 2.0)",
    )


def _add_distributed_options(parser: argparse.ArgumentParser) -> None:
    """Add distributed mode and multi-URL options to the parser."""
    parser.add_argument(
        "--url-file",
        default=None,
        metavar="FILE",
        help="File with URLs to benchmark (one per line, optional METHOD prefix). "
        "Runs each URL sequentially with the same settings and prints a comparison.",
    )
    parser.add_argument(
        "--master",
        action="store_true",
        default=False,
        help="Run as master node in distributed mode",
    )
    parser.add_argument(
        "--expect-workers",
        type=int,
        default=None,
        metavar="N",
        help="Number of workers the master should wait for (required with --master)",
    )
    parser.add_argument(
        "--bind",
        default="0.0.0.0",
        metavar="HOST",
        help=(
            "Master bind address (default: 0.0.0.0). A non-loopback address "
            "requires --worker-secret."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_MASTER_PORT,
        metavar="PORT",
        help=f"Master/worker port (default: {DEFAULT_MASTER_PORT})",
    )
    parser.add_argument(
        "--worker",
        default=None,
        metavar="HOST:PORT",
        help=(
            "Run as worker node, connecting to master at HOST:PORT. A non-loopback "
            "master requires --worker-secret."
        ),
    )
    parser.add_argument(
        "--worker-wait-timeout",
        type=_finite_float,
        default=None,
        metavar="SECONDS",
        help=(
            "Distributed master: how long to wait for all --expect-workers workers "
            "to connect and authenticate before giving up "
            f"(default: {DEFAULT_WORKER_WAIT_TIMEOUT:g}). Also read from "
            "PYWRKR_WORKER_WAIT_TIMEOUT"
        ),
    )
    parser.add_argument(
        "--worker-secret",
        default=None,
        metavar="SECRET",
        help=(
            "Shared secret for authenticating distributed workers (HMAC-SHA256). "
            "Can also be set via the PYWRKR_WORKER_SECRET environment variable. "
            "Master and all workers must use the same secret. "
            "Required for a master on a non-loopback --bind and for a worker "
            "connecting to a non-loopback master."
        ),
    )


def _build_har_import_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the har-import subcommand."""
    parser = _Parser(
        prog="pywrkr har-import",
        description="Convert a HAR file (browser recording) into a pywrkr scenario or URL file",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Convert HAR to scenario JSON:
  pywrkr har-import recording.har -o scenario.json

  # Convert HAR to URL file for --url-file mode:
  pywrkr har-import recording.har --format url-file -o urls.txt

  # Filter to specific domain, include static assets:
  pywrkr har-import recording.har --domain api.example.com --include-static -o scenario.json

  # Exclude patterns, preserve original headers:
  pywrkr har-import recording.har --exclude '/analytics' --exclude '/tracking' \\
      --preserve-headers -o scenario.json

  # Assert recorded status codes, custom think time multiplier:
  pywrkr har-import recording.har --assert-status --think-time-multiplier 0.5 -o scenario.json
        """,
    )
    parser.add_argument("har_file", help="Path to the HAR file to convert")
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        metavar="FILE",
        help="Output file path (default: print to stdout)",
    )
    parser.add_argument(
        "--format",
        choices=["scenario", "url-file"],
        default="scenario",
        help="Output format (default: scenario)",
    )
    parser.add_argument(
        "--name", default=None, help="Scenario name (default: derived from HAR filename)"
    )
    parser.add_argument(
        "--include-static",
        action="store_true",
        default=False,
        help="Include static assets (CSS, JS, images, fonts)",
    )
    parser.add_argument(
        "--domain",
        action="append",
        default=[],
        dest="domains",
        help=(
            "Only include requests to this host and its subdomains (repeatable); "
            "host:port also requires that port, a bare host matches any port"
        ),
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        dest="exclude_patterns",
        help=(
            "Exclude URLs matching this regex pattern (repeatable). "
            "WARNING: patterns with catastrophic backtracking (e.g. '(a+)+') "
            "matched against long URLs will hang the process. Use simple, "
            "anchored patterns such as r'^https://example\\.com/api'."
        ),
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        dest="include_patterns",
        help=(
            "Only include URLs matching this regex pattern (repeatable). "
            "WARNING: patterns with catastrophic backtracking (e.g. '(a+)+') "
            "matched against long URLs will hang the process. Use simple, "
            "anchored patterns such as r'^https://example\\.com/api'."
        ),
    )
    parser.add_argument(
        "--skip-headers",
        action="append",
        default=None,
        metavar="NAME",
        help=(
            "Do not copy this request header into the generated steps, even with "
            "--preserve-headers (repeatable, case-insensitive). Adds to the "
            "default skip list (host, connection, content-length, user-agent, "
            "referer, origin, accept-encoding and the sec-* fetch hints)"
        ),
    )
    parser.add_argument(
        "--keep-header",
        action="append",
        default=None,
        metavar="NAME",
        help=(
            "Keep this request header even though the default skip list or "
            "--skip-headers drops it, e.g. Referer or Origin for CSRF/origin "
            "checks (repeatable, case-insensitive). Needs --preserve-headers"
        ),
    )
    parser.add_argument(
        "--preserve-headers",
        action="store_true",
        default=False,
        help="Preserve request headers from the HAR recording "
        "(default: only keep Content-Type for POST/PUT)",
    )
    parser.add_argument(
        "--no-think-time",
        action="store_true",
        default=False,
        help="Don't derive think times from recorded request timing",
    )
    parser.add_argument(
        "--think-time-multiplier",
        type=float,
        default=1.0,
        help="Multiply derived think times by this factor (default: 1.0)",
    )
    parser.add_argument(
        "--assert-status",
        action="store_true",
        default=False,
        help="Add status code assertions from recorded responses",
    )
    return parser


def _build_compare_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the `compare` subcommand."""
    parser = _Parser(
        prog="pywrkr compare",
        description="Compare two pywrkr --json result files and gate on the deltas",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Delta table only (never fails)
  pywrkr compare baseline.json current.json

  # Gate a PR: fail if p95 got 10%% worse or throughput dropped 5%%
  pywrkr compare baseline.json current.json \\
      --fail-on 'p95 > +10%%' --fail-on 'rps < -5%%'

  # Absolute deltas, and a per-step metric
  pywrkr compare base.json cur.json --fail-on 'p99 > +50ms' \\
      --fail-on 'step:checkout.mean > +20ms'

  # Average several baseline runs to ride out single-run noise
  pywrkr compare 'baselines/*.json' current.json --fail-on 'p95 > +10%%'

  # Ready to paste into a PR comment
  pywrkr compare base.json cur.json --fail-on 'p95 > +10%%' --format markdown

Exit codes: 0 = no regression, 3 = a --fail-on rule fired or could not be evaluated,
64 = bad command line, missing or invalid file,
1 = --strict-config and the run configurations differ.
""",
    )
    parser.add_argument("baseline", help="Baseline --json file, or a glob to average")
    parser.add_argument("current", help="Current --json file")
    parser.add_argument(
        "--fail-on",
        action="append",
        default=[],
        dest="fail_on",
        metavar="EXPR",
        help="Regression rule (repeatable), e.g. 'p95 > +10%%', 'rps < -5%%', 'p99 > +50ms'",
    )
    parser.add_argument(
        "--format",
        choices=list(COMPARE_FORMATS),
        default="table",
        dest="format",
        help="Output format (default: table)",
    )
    parser.add_argument(
        "--strict-config",
        action="store_true",
        default=False,
        help="Fail (exit 1) instead of warning when the two runs used different load shapes",
    )
    return parser


def _run_compare(args: argparse.Namespace) -> None:
    """Execute the compare subcommand."""
    rules = []
    for expr in args.fail_on:
        try:
            rules.append(parse_fail_on(expr))
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(EXIT_USAGE)

    try:
        baseline, sources = load_baseline(args.baseline)
        current = load_results(args.current)
    except ResultsError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(EXIT_USAGE)

    report = compare_results(baseline, current, rules, sources, strict_config=args.strict_config)
    render_report(report, args.format)

    if report.config_warnings and args.strict_config:
        # A verdict about the data, not a malformed command: same as a live run.
        print(
            "Error: --strict-config is set and the run configurations differ",
            file=sys.stderr,
        )
    sys.exit(report.exit_code)


def _build_summary_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the `summary` subcommand."""
    parser = _Parser(
        prog="pywrkr summary",
        description="Render a CI job summary / PR comment from a --json results file",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  pywrkr summary results.json
  pywrkr summary results.json --threshold 'p95 < 500ms' --threshold 'error_rate < 1%%'
  pywrkr summary results.json --baseline .perf/baseline.json --fail-on 'p95 > +10%%'

Exit codes: 0 = all checks passed, 2 = a threshold was breached,
3 = a --fail-on rule fired or could not be evaluated,
64 = bad command line, missing or invalid file.
""",
    )
    parser.add_argument("results", help="Results file written by --json")
    parser.add_argument(
        "--threshold",
        "--th",
        action="append",
        default=[],
        dest="thresholds",
        metavar="EXPR",
        help="Threshold to re-check against the results (repeatable)",
    )
    parser.add_argument(
        "--baseline", default=None, metavar="FILE_OR_GLOB", help="Baseline to compare against"
    )
    parser.add_argument(
        "--fail-on",
        action="append",
        default=[],
        dest="fail_on",
        metavar="EXPR",
        help="Regression rule against the baseline delta (repeatable)",
    )
    parser.add_argument("--title", default="pywrkr performance report", help="Heading to use")
    parser.add_argument("--target", default=None, help="Target label shown under the heading")
    parser.add_argument(
        "--marker",
        action="store_true",
        default=False,
        help="Prepend the hidden marker the GitHub Action uses to edit its own comment",
    )
    parser.add_argument("-o", "--output", default=None, metavar="FILE", help="Write here")
    parser.add_argument(
        "--github-output",
        default=None,
        metavar="FILE",
        help="Append key=value action outputs to this file (usually $GITHUB_OUTPUT)",
    )
    return parser


def _run_summary(args: argparse.Namespace) -> None:
    """Execute the summary subcommand."""
    outputs = (("the report", args.output), ("the action outputs", args.github_output))
    for kind, path in outputs:
        if path and not os.path.isdir(os.path.dirname(path) or "."):
            print(
                f"Error: cannot write {kind} to {path}: parent directory does not exist",
                file=sys.stderr,
            )
            sys.exit(EXIT_USAGE)

    try:
        results = ci.load_results(args.results)
    except (OSError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(EXIT_USAGE)

    try:
        thresholds = [parse_threshold(expr) for expr in args.thresholds]
        rules = [parse_fail_on(expr) for expr in args.fail_on]
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(EXIT_USAGE)

    if rules and not args.baseline:
        print("Error: --fail-on requires --baseline", file=sys.stderr)
        sys.exit(EXIT_USAGE)

    if is_autofind_result(results) and (thresholds or args.baseline):
        print(
            f"Error: {args.results}: is an --autofind result; --threshold, --baseline and "
            "--fail-on take a single-run file. Save a normal run at the user count you chose "
            "(-u N, without --autofind) instead.",
            file=sys.stderr,
        )
        sys.exit(EXIT_USAGE)

    if results.get("mode") == "multi_url" and (args.baseline or args.fail_on):
        endpoints = results.get("endpoints")
        count = len(endpoints) if isinstance(endpoints, list) else results.get("endpoint_count")
        noun = "endpoint" if count == 1 else "endpoints"
        print(
            f"Error: {args.results}: is a --url-file result ({count} {noun}); --baseline and "
            "--fail-on take a single-run file. Extract one endpoint, e.g. "
            f"jq '.endpoints[0]' {args.results}",
            file=sys.stderr,
        )
        sys.exit(EXIT_USAGE)

    comparison = None
    if args.baseline:
        try:
            baseline, sources = load_baseline(args.baseline)
        except ResultsError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(EXIT_USAGE)
        comparison = compare_results(baseline, results, rules, sources)

    # A --url-file document has no latency fields at the top level, so
    # evaluating the thresholds there reported "not measured" for every one of
    # them and a passing multi-URL run could never pass (#459). Each endpoint is
    # a full single-run document; gate on it and report per endpoint.
    endpoint_rows = None
    if results.get("mode") == "multi_url":
        try:
            endpoint_rows = ci.endpoint_outcomes(results, thresholds)
        except ValueError as e:
            print(f"Error: {args.results}: {e}", file=sys.stderr)
            sys.exit(EXIT_USAGE)
        if endpoint_rows:
            outcomes = [outcome for _, rows in endpoint_rows for outcome in rows]
        else:
            # No endpoint produced a measurement, even for a count threshold.
            outcomes = ci.evaluate_from_results({}, thresholds)
    else:
        outcomes = ci.evaluate_from_results(results, thresholds)
    markdown = ci.render_markdown(
        results,
        outcomes,
        comparison,
        title=args.title,
        target=args.target,
        include_marker=args.marker,
        endpoint_rows=endpoint_rows,
    )

    try:
        if args.output:
            with open(args.output, "w", encoding="utf-8") as handle:
                handle.write(markdown)
        else:
            print(markdown, end="")

        if args.github_output:
            with open(args.github_output, "a", encoding="utf-8") as handle:
                for key, value in ci.summary_outputs(results, outcomes).items():
                    handle.write(f"{key}={value}\n")
    except OSError as e:
        print(f"Error: cannot write output: {e}", file=sys.stderr)
        sys.exit(EXIT_USAGE)

    # Same precedence as a live run: 2 > 3 > 4. A failed metrics export only
    # decides the verdict when nothing else fired (verdict "export-failed").
    codes = [
        EXIT_THRESHOLD if any(not outcome.passed for outcome in outcomes) else 0,
        EXIT_REGRESSION if comparison is not None and comparison.regressed else 0,
        EXIT_EXPORT_FAILED if results.get("export_errors") else 0,
    ]
    # An --autofind file has no threshold of its own: its verdict is whether a
    # sustainable user count was found (0) or not (2). An interrupted ramp is
    # inconclusive and does not gate here; the run itself exited 130.
    if is_autofind_result(results) and not results.get("interrupted"):
        if not isinstance(results.get("max_sustainable_users"), int):
            codes.append(EXIT_THRESHOLD)
    code = combine_exit_codes(*codes)
    if code:
        sys.exit(code)


def _add_websocket_options(parser: argparse.ArgumentParser) -> None:
    """Options that only apply to ``ws://``/``wss://`` targets."""
    group = parser.add_argument_group("websocket options (ws:// and wss:// targets)")
    group.add_argument(
        "--ws-message",
        action="append",
        default=[],
        dest="ws_messages",
        metavar="TEXT",
        help="Payload to send on each socket; repeat to cycle several. "
        "Without any, the run connects and listens (connection/fan-out test)",
    )
    group.add_argument(
        "--ws-message-interval",
        type=_finite_float,
        default=DEFAULT_WS_MESSAGE_INTERVAL,
        metavar="SECONDS",
        help=f"Seconds between sends on one socket (default: {DEFAULT_WS_MESSAGE_INTERVAL}); "
        "0 sends as fast as the socket allows",
    )
    group.add_argument(
        "--ws-expect-reply",
        action="store_true",
        help="Wait for a reply to each message and report round-trip latency. "
        "Without this the reported latency is the handshake",
    )
    group.add_argument(
        "--ws-reply-timeout",
        type=_finite_float,
        default=None,
        metavar="SECONDS",
        help="Seconds to wait for a reply (default: --timeout)",
    )
    group.add_argument(
        "--ws-subprotocol",
        action="append",
        default=[],
        dest="ws_subprotocols",
        metavar="NAME",
        help="Sec-WebSocket-Protocol to offer; repeatable",
    )
    group.add_argument(
        "--ws-ping-interval",
        type=_finite_float,
        default=None,
        metavar="SECONDS",
        help="Send a ping every SECONDS to keep idle sockets alive",
    )
    group.add_argument(
        "--ws-max-message-size",
        type=int,
        default=DEFAULT_WS_MAX_MESSAGE_SIZE,
        metavar="BYTES",
        help=f"Reject frames larger than this (default: {DEFAULT_WS_MAX_MESSAGE_SIZE})",
    )
    group.add_argument(
        "--ws-close-timeout",
        type=_finite_float,
        default=DEFAULT_WS_CLOSE_TIMEOUT,
        metavar="SECONDS",
        help=f"Seconds to wait for the peer's close frame (default: {DEFAULT_WS_CLOSE_TIMEOUT})",
    )
    group.add_argument(
        "--ws-reconnect",
        action="store_true",
        help="Reopen a socket the server closed instead of leaving the slot empty",
    )
    group.add_argument(
        "--ws-reconnect-delay",
        type=_finite_float,
        default=DEFAULT_WS_RECONNECT_DELAY,
        metavar="SECONDS",
        help=f"Pause before every reconnect (default: {DEFAULT_WS_RECONNECT_DELAY})",
    )


def _build_openapi_import_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the `openapi-import` subcommand."""
    parser = _Parser(
        prog="pywrkr openapi-import",
        description="Generate a load-test scenario from an OpenAPI 3.x document",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Safe methods from a local spec
  pywrkr openapi-import openapi.json -o scenario.json

  # Straight from a running FastAPI app
  pywrkr openapi-import http://localhost:8000/openapi.json -o scenario.json

  # Filter, and opt in to mutating methods
  pywrkr openapi-import spec.yaml --include '/api/v2' --exclude '/admin' \\
      --method GET --method POST --tag public -o scenario.json

Only GET and HEAD are generated unless you name more with --method:
benchmarking a DELETE endpoint should be a conscious choice.

Values the spec does not supply become ${placeholder} and are listed at the
end. Nothing is guessed into looking like real data, and no credentials are
invented.
""",
    )
    parser.add_argument("spec", help="Path or http(s) URL of the OpenAPI document")
    parser.add_argument(
        "-o", "--output", default=None, metavar="FILE", help="Write here instead of stdout"
    )
    parser.add_argument(
        "--format",
        choices=("scenario", "url-file"),
        default="scenario",
        help="Output format (default: scenario)",
    )
    parser.add_argument("--name", default=None, help="Scenario name (default: the spec's title)")
    parser.add_argument(
        "--method",
        action="append",
        default=[],
        dest="methods",
        metavar="METHOD",
        help=f"HTTP method to include; repeatable (default: {', '.join(SAFE_METHODS)})",
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        dest="include_patterns",
        metavar="REGEX",
        help="Only include paths matching this pattern; repeatable",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        dest="exclude_patterns",
        metavar="REGEX",
        help="Exclude paths matching this pattern; repeatable",
    )
    parser.add_argument(
        "--tag",
        "--tag-filter",
        action="append",
        default=[],
        dest="tags",
        metavar="TAG",
        help="Only include operations carrying this tag; repeatable",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Override the spec's servers[] entry",
    )
    parser.add_argument(
        "--assert-status",
        action="store_true",
        default=False,
        help="Add assert_status from each operation's documented success response",
    )
    parser.add_argument(
        "--think-time",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Scenario-wide think time between steps",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        metavar="SECONDS",
        help="Timeout for fetching a remote spec (default: 30)",
    )
    parser.add_argument(
        "--ssl-verify",
        action="store_true",
        default=False,
        help="Verify TLS certificates when fetching a remote spec "
        "(default: off, or set PYWRKR_SSL_VERIFY=1)",
    )
    parser.add_argument(
        "--ca-bundle",
        default=None,
        metavar="FILE",
        help="CA bundle for the remote spec fetch; implies --ssl-verify (or PYWRKR_CA_BUNDLE)",
    )
    parser.add_argument(
        "--allow-insecure-credentials",
        action="store_true",
        default=False,
        help="Lab use only: send user:password@ from an https spec URL without "
        "certificate verification (or set PYWRKR_ALLOW_INSECURE_CREDENTIALS=1)",
    )
    return parser


def _resolve_ssl_config(args: argparse.Namespace) -> tuple[SSLConfig, SSLConfig]:
    """Merge the TLS flags with the ``PYWRKR_*`` environment (#492).

    Shared by the main command and ``openapi-import``, so both read
    ``PYWRKR_SSL_VERIFY``, ``PYWRKR_CA_BUNDLE`` and
    ``PYWRKR_ALLOW_INSECURE_CREDENTIALS`` the same way.

    Returns:
        ``(ssl_config, env_ssl)``: the merged settings, and what the
        environment alone gave (the caller reports a missing bundle itself).
        Exits 64 when the environment contradicts itself.
    """
    try:
        env_ssl = SSLConfig.from_env(warn_missing_bundle=False)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    # A --ca-bundle implies verification (SSLConfig.__post_init__), so it also
    # wins over PYWRKR_SSL_VERIFY=0.
    ssl_config = SSLConfig(
        verify=args.ssl_verify or env_ssl.verify,
        ca_bundle=args.ca_bundle or env_ssl.ca_bundle,
        allow_insecure_credentials=args.allow_insecure_credentials
        or env_ssl.allow_insecure_credentials,
    )
    return ssl_config, env_ssl


def _run_openapi_import(args: argparse.Namespace) -> None:
    """Execute the openapi-import subcommand."""
    config = OpenApiImportConfig(
        methods=tuple(m.upper() for m in args.methods) or SAFE_METHODS,
        include_patterns=args.include_patterns,
        exclude_patterns=args.exclude_patterns,
        tags=args.tags,
        base_url=args.base_url,
        assert_status=args.assert_status,
        think_time=args.think_time,
    )
    ssl_config, _ = _resolve_ssl_config(args)
    try:
        spec_url = urlparse(args.spec)
    except ValueError:
        spec_url = None  # load_spec reports it
    if spec_url is not None and spec_url.scheme == "https" and not ssl_config.verify:
        # Off by default for consistency with the benchmark (#491); say so once.
        print(
            "NOTE: the spec host's TLS certificate is not verified (the default). "
            "Use --ssl-verify, PYWRKR_SSL_VERIFY=1 or --ca-bundle FILE.",
            file=sys.stderr,
        )
        if ssl_config.allow_insecure_credentials and "@" in spec_url.netloc:
            userinfo = spec_url.netloc.rpartition("@")[0]
            if userinfo.strip(":"):
                print(
                    "WARNING: the spec URL's user name and password are sent without "
                    "certificate verification (--allow-insecure-credentials). They may be "
                    "exposed to a man-in-the-middle attack.",
                    file=sys.stderr,
                )
    try:
        content, report = convert_openapi(
            spec_source=args.spec,
            output_path=args.output,
            output_format=args.format,
            config=config,
            name=args.name,
            ssl_config=ssl_config,
            timeout=args.timeout,
        )
    except SpecFetchError as e:
        # The spec's host failed to answer: transient, not a malformed command.
        print(f"Error: {safe_text(str(e))}", file=sys.stderr)
        sys.exit(EXIT_FAILED)
    except SpecError as e:
        print(f"Error: {safe_text(str(e))}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    except OSError as e:
        _exit_for_import_oserror(e, args.output)

    if args.output:
        label = "scenario" if args.format == "scenario" else "URL file"
        print(f"Wrote {label} to {args.output} ({len(report.scenario.get('steps', []))} steps)")
    else:
        print(content, end="")

    summary = report.summary_lines()
    if summary:
        print("", file=sys.stderr)
        for line in summary:
            print(line, file=sys.stderr)


def _build_parser() -> argparse.ArgumentParser:
    """Create and configure the argument parser."""
    parser = _Parser(
        description="pywrkr - HTTP benchmarking tool with extended statistics (wrk + ab features)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Duration mode (wrk-style):
  %(prog)s http://localhost:8080/
  %(prog)s -c 200 -d 30 http://localhost:8080/api

  # Request-count mode (ab-style):
  %(prog)s -n 1000 -c 50 http://localhost:8080/

  # POST with auth, cookies, and JSON output:
  %(prog)s -n 500 -c 20 -m POST -b '{"key":"val"}' \\
      -H "Content-Type: application/json" \\
      -A user:pass -C "session=abc123" \\
      --json results.json http://localhost:8080/api

  # User simulation: 1500 users, 5 min, 30s ramp-up, 1s think time:
  %(prog)s -u 1500 -d 300 --ramp-up 30 --think-time 1.0 http://localhost:8080/

  # Cache-busting: append random query param to bypass HTTP caches:
  %(prog)s -R -c 100 -d 10 http://localhost:8080/
  %(prog)s -R -u 300 -d 300 --think-time 1.0 https://example.com/

  # WebSocket: 500 sockets, one message each per second, measure round-trip:
  %(prog)s wss://ws.example.com/feed -c 500 -d 60 \\
      --ws-message '{"op":"ping"}' --ws-message-interval 1 --ws-expect-reply

  # HAR import: convert browser recording to scenario:
  %(prog)s har-import recording.har -o scenario.json
  %(prog)s har-import recording.har --format url-file -o urls.txt
        """,
    )
    _add_core_options(parser)
    _add_output_options(parser)
    _add_user_simulation_options(parser)
    _add_rate_and_traffic_options(parser)
    _add_autofind_options(parser)
    _add_distributed_options(parser)
    _add_websocket_options(parser)
    return parser


def _require_http_scheme(
    parser: argparse.ArgumentParser,
    url: str,
    context: str,
    allow_websocket: bool = False,
) -> None:
    """Reject a target URL with a bad scheme, no host or a bad port.

    ``context`` is woven into the error message so the user knows which input
    was rejected (positional URL, url-file entry, or scenario base_url).
    WebSocket URLs are accepted only for the positional target: a url-file or a
    scenario ``base_url`` drives the HTTP path, where a ws:// scheme would fail
    later and less clearly.
    """
    try:
        validate_target_url(url, allow_ws=allow_websocket, context=context)
    except ValueError as e:
        parser.error(str(e))


#: Flags that describe an HTTP request/response exchange and have no WebSocket
#: meaning. Silently ignoring them would let ``-m POST`` look like it did
#: something. Each entry is (argparse dest, user-facing flag, default).
_HTTP_ONLY_IN_WS_MODE = (
    ("method", "-m/--method", "GET"),
    ("body", "-b/--body", None),
    ("post_file", "-p/--post-file", None),
    ("num_requests", "-n/--num-requests", None),
    ("http2", "--http2", False),
    ("latency_breakdown", "--latency-breakdown", False),
    ("random_param", "-R/--random-param", False),
    ("verify_length", "-l/--verify-length", False),
    ("rate", "--rate", None),
    ("rate_ramp", "--rate-ramp", None),
    ("traffic_profile", "--traffic-profile", None),
    ("users", "-u/--users", None),
    ("cookies", "-C/--cookie", None),
)

#: Load and connection flags that the WebSocket runner does not read.
_NO_EFFECT_IN_WS_MODE = (
    ("threads", "-t/--threads"),
    ("think_time", "--think-time"),
    ("think_jitter", "--think-jitter"),
    ("keepalive", "--no-keepalive"),
    ("session_cookies", "--no-session-cookies"),
    ("no_read_body", "--no-read-body"),
)

#: Whole modes that are not implemented over WebSockets. Rejected up front
#: rather than half-working: a distributed WS run needs a wire-protocol change,
#: and autofind ramps virtual users, which WS mode does not have.
_MODES_UNSUPPORTED_IN_WS = (
    ("autofind", "--autofind"),
    ("master", "--master"),
    ("url_file", "--url-file"),
    ("scenario", "--scenario"),
)


def _validate_websocket_mode(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> None:
    """Reject HTTP-only flags and unsupported modes against a ws:// target."""
    for dest, flag in _MODES_UNSUPPORTED_IN_WS:
        if getattr(args, dest, None):
            parser.error(
                f"{flag} is not supported for ws:// or wss:// targets. "
                "Use a scenario `ws:` step for mixed HTTP/WebSocket flows"
            )

    rejected = [
        _credential_label(args, dest, flag) if dest == "cookies" else flag
        for dest, flag, default in _HTTP_ONLY_IN_WS_MODE
        if getattr(args, dest, default) not in (default, [] if default is None else default)
    ]
    if rejected:
        many = len(rejected) > 1
        parser.error(
            f"{', '.join(rejected)} {'describe' if many else 'describes'} an HTTP request "
            f"and {'do' if many else 'does'} not apply to a ws:// or wss:// target"
        )

    ignored = [
        flag
        for dest, flag in _NO_EFFECT_IN_WS_MODE
        if getattr(args, dest) != parser.get_default(dest)
    ]
    if ignored:
        parser.error(f"{', '.join(ignored)}: no effect on a ws:// or wss:// target")

    streaming = [
        flag
        for flag, used in (
            ("--export-interval", args.export_interval is not None),
            ("--live", args.live),
        )
        if used
    ]
    if streaming:
        parser.error(
            f"{', '.join(streaming)}: not supported for ws:// or wss:// targets. "
            "Metrics are exported once, at the end of the run"
        )

    if args.ws_message_interval < 0:
        parser.error("--ws-message-interval must be >= 0")
    if args.ws_reply_timeout is not None and args.ws_reply_timeout <= 0:
        parser.error("--ws-reply-timeout must be > 0")
    if args.ws_ping_interval is not None and args.ws_ping_interval <= 0:
        parser.error("--ws-ping-interval must be > 0")
    if args.ws_max_message_size <= 0:
        parser.error("--ws-max-message-size must be > 0")
    if args.ws_close_timeout <= 0:
        parser.error("--ws-close-timeout must be > 0")
    if args.ws_expect_reply and not args.ws_messages:
        parser.error("--ws-expect-reply needs at least one --ws-message to reply to")


def _websocket_flags_used(args: argparse.Namespace) -> list[str]:
    """WebSocket flags the user set on a non-WebSocket target."""
    used = []
    if args.ws_messages:
        used.append("--ws-message")
    if args.ws_subprotocols:
        used.append("--ws-subprotocol")
    if args.ws_expect_reply:
        used.append("--ws-expect-reply")
    if args.ws_reconnect:
        used.append("--ws-reconnect")
    if args.ws_reply_timeout is not None:
        used.append("--ws-reply-timeout")
    if args.ws_ping_interval is not None:
        used.append("--ws-ping-interval")
    if args.ws_message_interval != DEFAULT_WS_MESSAGE_INTERVAL:
        used.append("--ws-message-interval")
    if args.ws_max_message_size != DEFAULT_WS_MAX_MESSAGE_SIZE:
        used.append("--ws-max-message-size")
    if args.ws_close_timeout != DEFAULT_WS_CLOSE_TIMEOUT:
        used.append("--ws-close-timeout")
    if args.ws_reconnect_delay != DEFAULT_WS_RECONNECT_DELAY:
        used.append("--ws-reconnect-delay")
    return used


def _validate_mode_conflicts(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> None:
    """Reject incompatible mode-flag combinations instead of silently resolving them.

    Mode dispatch (``_determine_and_run_mode``) picks a single mode by if/elif
    order, which would otherwise drop the other flags without warning. Surface
    those conflicts as clear ``parser.error`` (exit 64) failures.
    """
    # --autofind drives its own user ramp and ignores all load-shape flags.
    if args.autofind:
        ignored = []
        if args.num_requests is not None:
            ignored.append("-n/--num-requests")
        if args.rate is not None:
            ignored.append("--rate")
        if args.rate_ramp is not None:
            ignored.append("--rate-ramp")
        if args.traffic_profile is not None:
            ignored.append("--traffic-profile")
        if args.users is not None:
            ignored.append("-u/--users")
        if args.duration is not None:
            ignored.append("-d/--duration")
        if ignored:
            parser.error(
                "--autofind manages its own user ramp and cannot be combined with "
                f"{', '.join(ignored)}; use --start-users/--max-users/--step-duration instead"
            )
        # --threshold cannot be evaluated in autofind mode (AutofindConfig carries
        # no thresholds), so reject it rather than silently ignoring it. Use
        # --max-p95/--max-error-rate as the autofind pass/fail gate instead.
        if args.thresholds:
            parser.error(
                "--threshold is not supported with --autofind; "
                "use --max-p95/--max-error-rate as the capacity gate"
            )

    # --master and --url-file are standalone modes; reject overlap.
    if args.master and args.autofind:
        parser.error("--master cannot be combined with --autofind")
    if args.master and args.url_file is not None:
        parser.error("--master cannot be combined with --url-file")
    if args.url_file is not None and args.autofind:
        parser.error("--url-file cannot be combined with --autofind")
    # --allow-partial relaxes a master-side gate, so it means nothing anywhere
    # else. Say so rather than accepting a flag that cannot do anything.
    if args.allow_partial and not args.master:
        parser.error("--allow-partial only applies to a distributed master (--master)")


def _resolve_worker_wait_timeout(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> float:
    """--worker-wait-timeout, else PYWRKR_WORKER_WAIT_TIMEOUT, else the default."""
    value: float | None = args.worker_wait_timeout
    source = "--worker-wait-timeout"
    if value is None:
        raw = os.environ.get("PYWRKR_WORKER_WAIT_TIMEOUT") or None
        if raw is None:
            return DEFAULT_WORKER_WAIT_TIMEOUT
        source = "PYWRKR_WORKER_WAIT_TIMEOUT"
        try:
            value = float(raw)
        except ValueError:
            parser.error(f"{source} must be a number of seconds, got {raw!r}")
    if not (value > 0 and math.isfinite(value)):
        parser.error(f"{source} must be a positive number of seconds, got {value!r}")
    return value


def _resolve_worker_secret(args: argparse.Namespace) -> str | None:
    """Return the distributed secret from --worker-secret or PYWRKR_WORKER_SECRET."""
    return args.worker_secret or os.environ.get("PYWRKR_WORKER_SECRET") or None


def _apply_credential_env(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Fill ``-A``, ``-C`` and ``-H`` from PYWRKR_BASIC_AUTH, PYWRKR_COOKIE and PYWRKR_HEADERS.

    A flag on the command line wins: ``-A`` over the variable, any ``-C`` replaces
    the variable, and headers merge with the command line winning for a name
    (ignoring case). An empty variable is unset. Errors name the variable and
    the line, never the value. The names used are kept in
    ``args.credential_env_sources``.
    """
    sources: list[str] = []
    args.credential_cli_headers = bool(args.headers)
    args.credential_cli_cookies = bool(args.cookies)

    basic = os.environ.get("PYWRKR_BASIC_AUTH", "")
    if basic.strip() and args.basic_auth is None:
        try:
            check_basic_auth(basic)
        except ValueError:
            parser.error("PYWRKR_BASIC_AUTH expects user:pass (no ':' found)")
        if any(c in basic for c in "\r\n\0"):
            parser.error(f"PYWRKR_BASIC_AUTH: a value {_CTRL_MESSAGE}")
        args.basic_auth = basic
        sources.append("PYWRKR_BASIC_AUTH")

    cookie = os.environ.get("PYWRKR_COOKIE", "")
    if cookie.strip() and not args.cookies:
        try:
            _check_cookie(cookie, "PYWRKR_COOKIE")
        except ValueError as e:
            parser.error(str(e))
        args.cookies = [cookie]
        sources.append("PYWRKR_COOKIE")

    raw_headers = os.environ.get("PYWRKR_HEADERS", "")
    if raw_headers.strip():
        try:
            lines = _split_credential_lines(raw_headers, "PYWRKR_HEADERS")
        except argparse.ArgumentTypeError as e:
            parser.error(str(e))
        env_headers = []
        for number, line in lines:
            try:
                env_headers.append(_header_check(line))
            except ValueError as e:
                parser.error(f"PYWRKR_HEADERS line {number}: {e}")
        taken = {name.lower() for name, _ in args.headers}
        kept = [(name, value) for name, value in env_headers if name.lower() not in taken]
        if env_headers:
            # Named even when the command line overrides every name, so a later
            # error lists both sources.
            sources.append("PYWRKR_HEADERS")
        args.headers = kept + list(args.headers)
    args.credential_env_sources = sources


def _credential_label(args: argparse.Namespace, dest: str, flag: str) -> str:
    """Name the source of a credential for an error: the flag, or the variable."""
    sources = getattr(args, "credential_env_sources", [])
    env = {
        "headers": "PYWRKR_HEADERS",
        "basic_auth": "PYWRKR_BASIC_AUTH",
        "cookies": "PYWRKR_COOKIE",
    }[dest]
    if env not in sources:
        return flag
    if dest == "headers" and getattr(args, "credential_cli_headers", False):
        return f"{flag} and {env}"
    return env


def _validate_url_and_mode(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> None:
    """Validate URL, worker/master mode, and mutually exclusive options."""
    # Checked before the worker branch, which exits early: a worker has its
    # own receive timeout, and this flag would silently do nothing there.
    if args.worker_wait_timeout is not None and not args.master:
        parser.error("--worker-wait-timeout only applies to --master")

    # Early exit: worker mode connects to a master and needs no URL
    if args.worker is not None:
        if ":" not in args.worker:
            parser.error("--worker requires HOST:PORT format (e.g. --worker 192.168.1.1:9220)")
        host, port_str = args.worker.rsplit(":", 1)
        try:
            w_port = int(port_str)
        except ValueError:
            parser.error(f"Invalid port in --worker: {port_str}")
        if not 1 <= w_port <= 65535:
            parser.error(f"--worker port must be between 1 and 65535, got {port_str}")
        host = normalize_host(host)
        worker_secret = _resolve_worker_secret(args)
        try:
            check_worker_auth(host, worker_secret)
        except ValueError as e:
            parser.error(f"--worker: {e}")
        try:
            # Every give-up path returns 1: an orchestrator cannot otherwise
            # tell a completed benchmark from a five-minute wait for a master
            # that never appeared.
            sys.exit(asyncio.run(run_worker_node(host, w_port, worker_secret=worker_secret)))
        except KeyboardInterrupt:
            # 130 is the shell's convention for SIGINT, and beats printing a
            # KeyboardInterrupt traceback at whoever pressed Ctrl-C.
            print("\nWorker: interrupted.", file=sys.stderr)
            sys.exit(EXIT_INTERRUPTED)

    # After the --worker exit, which takes the request settings from the master,
    # and before every check that looks at the final credentials.
    _apply_credential_env(parser, args)

    _validate_mode_conflicts(parser, args)

    # Multi-URL mode: URLs come from a file. Parse exactly once and reuse the
    # parsed entries for scheme validation and execution (avoids redundant I/O
    # and the TOCTOU window between validation and run).
    if args.url_file is not None:
        try:
            entries = load_url_file(args.url_file)
        except (FileNotFoundError, ValueError) as e:
            parser.error(str(e))  # exits; never returns
        else:
            for entry in entries:
                _require_http_scheme(parser, entry.url, " in url-file")
            args.url_entries = entries
            # Before any request: a baseline that cannot match one endpoint to one
            # entry would compare the wrong ones (or overwrite the wrong file).
            try:
                check_multi_url_baseline(
                    entries,
                    getattr(args, "baseline", None),
                    getattr(args, "save_baseline", None),
                    getattr(args, "json", None),
                )
            except ValueError as e:
                parser.error(str(e))

    # Master mode needs both a URL and a worker count
    if args.master:
        if args.expect_workers is None or args.expect_workers < 1:
            parser.error("--master requires --expect-workers N (N >= 1)")
        if args.url is None:
            parser.error("--master requires a target URL")
        if not 1 <= args.port <= 65535:
            parser.error(f"--port must be between 1 and 65535, got {args.port}")
        args.worker_wait_timeout = _resolve_worker_wait_timeout(parser, args)

    # URL is required for all remaining modes
    if args.url is None and args.url_file is None and not args.scenario:
        parser.error("the following arguments are required: url (or --url-file or --scenario)")

    if args.url is not None:
        _require_http_scheme(parser, args.url, "", allow_websocket=True)
        if is_websocket_url(args.url):
            _validate_websocket_mode(parser, args)

    # After the mode checks, so a master that is invalid for another reason (a
    # ws:// target, --autofind) reports that; before any body, scenario or data
    # file is read.
    if args.master:
        # Normalised once, so the address checked is the address bound:
        # start_server rejects "[::1]" and padded values.
        args.bind = normalize_host(args.bind)
        try:
            check_master_auth(args.bind, _resolve_worker_secret(args))
        except ValueError as e:
            parser.error(f"--master: {e}")


def _validate_export_interval(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject a streaming interval that cannot do anything useful.

    Both failures are silent no-ops otherwise: an interval with nowhere to push
    exports nothing, and a sub-second cadence is more load on the collector than
    signal.
    """
    interval = getattr(args, "export_interval", None)
    if interval is None:
        return
    if not (args.otel_endpoint or args.prom_remote_write):
        parser.error(
            "--export-interval needs somewhere to export to; add --otel-endpoint "
            "and/or --prom-remote-write"
        )
    if interval < MIN_EXPORT_INTERVAL:
        parser.error(
            f"--export-interval must be at least {MIN_EXPORT_INTERVAL:g}s, got {interval:g}s"
        )


def _validate_export_endpoints(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject an export endpoint that cannot work, before the run starts.

    Without this a bad endpoint is found only when the final export fails, after
    the whole benchmark. The message names the option and shows the value only
    through :func:`loggable_url`, because an endpoint can carry credentials.
    """
    for option, value in (
        ("--otel-endpoint", getattr(args, "otel_endpoint", None)),
        ("--prom-remote-write", getattr(args, "prom_remote_write", None)),
    ):
        if not value:
            continue
        try:
            check_url_chars(value, f" in {option}")
            check_url_scheme(value, f" in {option}")
            parts = urlparse(value)
            has_host = bool(parts.hostname)
        except ValueError as e:
            # The messages hold a position or loggable_url text, never the value.
            parser.error(str(e))
        try:
            port_ok = parts.port is None or parts.port >= 0
        except ValueError:  # not a number, or outside 0-65535
            port_ok = False
        if not port_ok:
            parser.error(f"{option} has an invalid port, got {loggable_url(value)}")
        if not has_host:
            parser.error(f"{option} needs a host, got {loggable_url(value)}")


def _validate_http2(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject --http2 when the optional backend is not installed.

    Failing here, by name, beats an ImportError surfacing from inside a worker
    once the run is already under way.
    """
    if not getattr(args, "http2", False):
        return
    try:
        guarded = deny_private_targets()
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if guarded:
        # httpx has no hook to check the address of a connection (#485).
        print(f"Error: {DENY_PRIVATE_ENV} does not support --http2", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if not http2_available():
        parser.error(
            f"--http2 requires the HTTP/2 backend, which is not installed. "
            f"Install it with: {HTTP2_INSTALL_HINT}"
        )
    if args.latency_breakdown:
        logger.warning(
            "--latency-breakdown with --http2 reports only TTFB and transfer: the "
            "HTTP/2 backend has no hooks for the DNS, TCP and TLS phases, so those "
            "are omitted rather than reported as zero."
        )


def _validate_optional_extras(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject --otel-endpoint and --live when their optional extra is missing.

    Without this the run went ahead and the missing package surfaced only
    afterwards -- an OTel export that never happened, a dashboard that fell
    back to plain progress -- so a report looked complete when it was not
    (#340). --http2 has its own check in :func:`_validate_http2`.
    """
    if getattr(args, "otel_endpoint", None) and not reporting.OTEL_AVAILABLE:
        parser.error(
            "--otel-endpoint requires the OpenTelemetry packages, which are not "
            "installed. Install them with: pip install 'pywrkr[otel]'"
        )
    if getattr(args, "live", False) and not reporting.RICH_AVAILABLE:
        parser.error(
            "--live requires the 'rich' package, which is not installed. "
            "Install it with: pip install 'pywrkr[tui]'"
        )


#: Options that AutofindConfig does not carry. Dropping them silently would report
#: the capacity of a load that was not tested, or pass a gate that never ran.
_IGNORED_BY_AUTOFIND = (
    ("scenario", "--scenario"),
    ("data", "--data"),
    ("data_strategies", "--data-strategy"),
    ("ramp_up", "--ramp-up"),
    ("http2", "--http2"),
    ("follow_redirects", "--follow-redirects"),
    ("no_read_body", "--no-read-body"),
    ("session_cookies", "--no-session-cookies"),
    ("latency_breakdown", "--latency-breakdown"),
    ("live", "--live"),
    ("csv", "--csv"),
    ("html", "-w/--html"),
    ("html_report", "--html-report"),
    ("baseline", "--baseline"),
    ("save_baseline", "--save-baseline"),
    ("fail_on", "--fail-on"),
    ("strict_config", "--strict-config"),
    ("compare_format", "--compare-format"),
)


def _validate_load_params(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> float | None:
    """Validate load mode options and return effective duration."""
    if args.connections < 1:
        parser.error(f"--connections (-c) must be at least 1, got {args.connections}")
    if args.threads < 1:
        parser.error(f"--threads (-t) must be at least 1, got {args.threads}")
    if args.duration is not None and args.duration <= 0:
        parser.error(f"--duration (-d) must be greater than 0, got {args.duration}")
    if args.num_requests is not None and args.num_requests < 1:
        parser.error(f"--num-requests (-n) must be at least 1, got {args.num_requests}")
    if args.timeout <= 0:
        parser.error(f"--timeout must be greater than 0, got {args.timeout}")
    if args.ramp_up < 0:
        parser.error(f"--ramp-up must be >= 0, got {args.ramp_up}")
    if args.think_time < 0:
        parser.error(f"--think-time must be >= 0, got {args.think_time}")
    if not 0.0 <= args.think_jitter <= 1.0:
        parser.error(f"--think-jitter must be between 0 and 1, got {args.think_jitter}")

    if args.autofind:
        if args.start_users < 1:
            parser.error(f"--start-users must be at least 1, got {args.start_users}")
        if not 0 < args.step_duration < math.inf:
            parser.error(f"--step-duration must be greater than 0, got {args.step_duration}")
        # NaN compares false with everything: it would turn a gate off.
        if not args.max_p95 > 0:
            parser.error(f"--max-p95 must be greater than 0, got {args.max_p95}")
        if not args.max_error_rate >= 0:
            parser.error(f"--max-error-rate must be >= 0, got {args.max_error_rate}")
        if args.max_users <= args.start_users:
            parser.error(
                f"--max-users ({args.max_users}) must be greater than "
                f"--start-users ({args.start_users})"
            )
        if not 1.0 < args.step_multiplier < math.inf:
            parser.error(f"--step-multiplier ({args.step_multiplier}) must be greater than 1.0")
        # Autofind capacity-tests a plain GET; request-shaping flags would be
        # silently dropped (AutofindConfig carries none of them), producing
        # misleading capacity numbers. Reject the combination explicitly.
        unsupported = []
        if args.method != "GET":
            unsupported.append("-m/--method")
        if args.headers:
            unsupported.append(_credential_label(args, "headers", "-H/--header"))
        if args.body:
            unsupported.append("-b/--body")
        if args.post_file:
            unsupported.append("-p/--post-file")
        if args.basic_auth:
            unsupported.append(_credential_label(args, "basic_auth", "-A/--basic-auth"))
        if args.cookies:
            unsupported.append(_credential_label(args, "cookies", "-C/--cookie"))
        if args.verify_length:
            unsupported.append("-l/--verify-length")
        for dest, flag in _IGNORED_BY_AUTOFIND:
            if getattr(args, dest, None) not in (None, parser.get_default(dest)):
                unsupported.append(flag)
        if unsupported:
            parser.error(
                "--autofind only supports plain unauthenticated GET load; "
                f"{', '.join(unsupported)} are not supported in autofind mode"
            )
    elif args.users is not None:
        if args.users < 1:
            parser.error(f"--users (-u) must be at least 1, got {args.users}")
        if args.num_requests is not None:
            parser.error("Cannot use -n with -u (user simulation). Use -d for duration.")
        if args.duration is None:
            parser.error("User simulation mode (-u) requires -d (duration).")
    elif args.num_requests is not None and args.duration is not None:
        parser.error("Cannot use both -n (request count) and -d (duration). Pick one.")

    try:
        if args.basic_auth is not None:
            check_basic_auth(args.basic_auth)
        check_verbosity(args.verbosity)
    except ValueError as e:
        parser.error(str(e))

    if args.rate is not None and args.rate <= 0:
        parser.error("--rate must be greater than 0")

    if args.fail_on_rate is not None:
        if args.rate is None:
            parser.error("--fail-on-rate requires --rate (there is no target to fall short of)")
        if not 0 < args.fail_on_rate <= 100:
            parser.error(
                f"--fail-on-rate must be between 0 and 100 (a percentage of --rate), "
                f"got {args.fail_on_rate:g}"
            )

    duration = args.duration
    if args.users is None and args.num_requests is None and duration is None:
        duration = DEFAULT_DURATION

    if args.ramp_up and duration is not None and args.ramp_up >= duration:
        parser.error(f"--ramp-up ({args.ramp_up}s) must be less than duration ({duration}s)")

    return duration


def _validate_step_thresholds(parser: argparse.ArgumentParser, config: BenchmarkConfig) -> None:
    """Reject a `step:` threshold that cannot mean anything.

    Both failures are caught here, before any load is applied, and they are
    reported separately because they need different fixes: a name the scenario
    does not define is a typo, while no scenario at all is the wrong mode.
    Leaving either to the gate would report it as an unmeasured metric at the
    end of a run that need not have happened.
    """
    step_thresholds = [t for t in config.thresholds if t.step is not None]
    if not step_thresholds:
        return

    if config.scenario is None:
        names = ", ".join(sorted({t.step or "" for t in step_thresholds}))
        parser.error(
            f"--threshold 'step:{names} ...' needs --scenario: there are no steps to measure "
            "without one"
        )

    known = {
        step.name or default_step_name(step.method, step.path) for step in config.scenario.steps
    }
    unknown = sorted({t.step or "" for t in step_thresholds if t.step not in known})
    if unknown:
        parser.error(
            "--threshold names step(s) the scenario does not define: "
            + ", ".join(repr(name) for name in unknown)
            + ". Known steps: "
            + ", ".join(repr(name) for name in sorted(known))
        )


def _validate_rate_and_traffic(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    config: BenchmarkConfig,
) -> None:
    """Validate rate limiting and traffic profile cross-field constraints."""
    if config.rate_ramp is not None and config.rate is None:
        parser.error("--rate-ramp requires --rate")
    if config.rate_ramp is not None and config.duration is None:
        parser.error("--rate-ramp requires -d (duration)")
    if config.rate_ramp is not None and config.rate_ramp <= 0:
        parser.error(f"--rate-ramp must be greater than 0, got {config.rate_ramp}")

    if args.traffic_profile is not None:
        if config.rate is None:
            parser.error("--traffic-profile requires --rate (used as base/peak rate)")
        if config.duration is None:
            parser.error("--traffic-profile requires -d (duration)")
        if config.rate_ramp is not None:
            parser.error("--traffic-profile cannot be combined with --rate-ramp")
        try:
            config.traffic_profile = parse_traffic_profile(args.traffic_profile)
        except (ValueError, FileNotFoundError, OSError) as e:
            parser.error(f"Invalid --traffic-profile: {e}")


def _resolve_body(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> bytes | None:
    """Resolve request body from --post-file or --body."""
    if args.post_file:
        if not os.path.isfile(args.post_file):
            parser.error(f"Post file not found: {args.post_file}")
        with open(args.post_file, "rb") as f:
            return f.read()
    elif args.body:
        return args.body.encode()
    return None


def _parse_tags_and_thresholds(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> tuple[dict[str, str], list[Threshold]]:
    """Parse and validate --tag and --threshold CLI values."""
    tags: dict[str, str] = {}
    for tag_str in args.tags:
        if "=" not in tag_str:
            parser.error(f"Invalid tag format: {tag_str!r} (expected 'key=value')")
        key, value = tag_str.split("=", 1)
        tags[key.strip()] = value.strip()

    thresholds: list[Threshold] = []
    for expr in args.thresholds:
        try:
            thresholds.append(parse_threshold(expr))
        except ValueError as e:
            parser.error(str(e))

    return tags, thresholds


def _parse_baseline_options(parser: argparse.ArgumentParser, args: argparse.Namespace) -> list:
    """Validate the baseline gate flags and compile the --fail-on rules."""
    rules = []
    for expr in getattr(args, "fail_on", []) or []:
        try:
            rules.append(parse_fail_on(expr))
        except ValueError as e:
            parser.error(str(e))

    if rules and not args.baseline:
        parser.error("--fail-on requires --baseline (there is nothing to compare against)")
    if args.strict_config and not args.baseline:
        parser.error("--strict-config requires --baseline")
    if args.baseline and not rules:
        # Still useful: the delta table is printed, the gate just never fails.
        logger.warning(
            "--baseline given without --fail-on: the comparison is reported but "
            "cannot fail the build. Add e.g. --fail-on 'p95 > +10%%'."
        )
    return rules


def _split_named_option(parser: argparse.ArgumentParser, raw: str, flag: str) -> tuple[str, str]:
    """Split a ``NAME=VALUE`` CLI option, erroring out on a malformed one."""
    if "=" not in raw:
        parser.error(f"Invalid {flag} value {raw!r} (expected 'NAME=VALUE')")
    name, value = raw.split("=", 1)
    name, value = name.strip(), value.strip()
    if not name or not value:
        parser.error(f"Invalid {flag} value {raw!r} (expected 'NAME=VALUE')")
    return name, value


def _apply_data_options(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    scenario: "Scenario | None",
    data_options: list[tuple[str, str]],
) -> None:
    """Merge ``--data`` / ``--data-strategy`` into the loaded scenario.

    CLI data sets override same-named ones from the scenario file, and a
    strategy may be given for a set the file already declares. Everything is
    resolved here so a bad path or an unknown strategy is a startup error.
    """
    strategy_args = getattr(args, "data_strategies", []) or []
    if not data_options and not strategy_args:
        # The scenario's data sets are final, so an undeclared one can be refused.
        if scenario is not None:
            try:
                validate_scenario_templates(scenario)
            except ValueError as e:
                parser.error(str(e))
        return
    if scenario is None:
        parser.error(
            "--data/--data-strategy require --scenario: data sets feed "
            "${name.column} placeholders in scenario steps"
        )

    strategies: dict[str, str] = {}
    for raw in strategy_args:
        name, strategy = _split_named_option(parser, raw, "--data-strategy")
        strategies[name] = strategy

    for name, path in data_options:
        try:
            scenario.data[name] = load_feeder(
                name, path, strategies.pop(name, FEEDER_STRATEGIES[0])
            )
        except ValueError as e:
            parser.error(f"Invalid --data: {e}")

    # Leftover strategies must name a set the scenario file declared, otherwise
    # the flag silently does nothing.
    for name, strategy in strategies.items():
        feeder = scenario.data.get(name)
        if feeder is None:
            known = ", ".join(sorted(scenario.data)) or "none"
            parser.error(
                f"--data-strategy names unknown data set {name!r} "
                f"(declared: {known}); add it with --data {name}=FILE"
            )
        if strategy not in FEEDER_STRATEGIES:
            parser.error(
                f"--data-strategy {name}={strategy!r}: unknown strategy; "
                f"expected one of {', '.join(FEEDER_STRATEGIES)}"
            )
        # Only the strategy changes; the rows are already loaded.
        scenario.data[name] = dataclasses.replace(feeder, strategy=strategy)

    try:
        validate_scenario_templates(scenario)
    except ValueError as e:
        parser.error(str(e))


def _check_report_collisions(args: argparse.Namespace) -> None:
    """Check actual output names, including every numbered endpoint, before starting load."""
    if not (args.csv or args.html_report):
        return
    names: dict[str, str] = {}
    inodes: dict[tuple[int, int], str] = {}

    def register(flag: str, path: str | None) -> None:
        if not path:
            return
        try:
            info = os.stat(path)
        except OSError:
            info = None
        if info is not None and not stat.S_ISREG(info.st_mode):
            return  # Multiple writers may intentionally share a sink such as /dev/null.
        previous = names.setdefault(os.path.realpath(path), flag)
        if info is not None:
            previous = inodes.setdefault((info.st_dev, info.st_ino), flag)
        if previous != flag:
            raise ValueError(f"{previous} and {flag} name the same file: {path}")

    if args.baseline:
        matches = [args.baseline] if os.path.isfile(args.baseline) else glob.glob(args.baseline)
        for path in matches or [args.baseline]:
            register("--baseline", path)
    register("--save-baseline", args.save_baseline)
    register("--json", args.json)
    entries = getattr(args, "url_entries", None)
    for flag, path in (("--csv", args.csv), ("--html-report", args.html_report)):
        if entries:
            for index in range(1, len(entries) + 1):
                register(f"{flag} (endpoint {index})", _per_endpoint_path(path, index))
        else:
            register(flag, path)


def _check_output_paths(args: argparse.Namespace) -> None:
    """Fail before the run when an output file's directory cannot exist.

    Only the cheap, certain case: the parent directory is missing or is not a
    directory. Writability is not probed (``os.access`` lies under ACLs, read-only
    mounts and containers); a write that still fails after the run is reported
    cleanly by the reporting layer.
    """
    for kind, path in (
        ("JSON results", args.json),
        ("CSV percentile data", args.csv),
        ("HTML report", args.html_report),
        ("baseline", args.save_baseline),
    ):
        if not path:
            continue
        parent = os.path.dirname(path) or "."
        if not os.path.isdir(parent):
            print(
                f"Error: cannot write {kind} to {path}: parent directory does not exist",
                file=sys.stderr,
            )
            sys.exit(EXIT_USAGE)


def _check_baseline_input(args: argparse.Namespace) -> None:
    """Fail before the run when ``--baseline`` names a file that is malformed.

    Only a file that exists and cannot be parsed (bad JSON, wrong shape, newer
    schema) is rejected up front. A baseline that is *missing* is left to the
    post-run check (exit 1): a rolling ``runs/*.json`` glob matches nothing on
    the first run, and another job may create the file while this run is going.
    So is one file for two of ``--baseline``, ``--save-baseline`` and ``--json``
    (``--json`` would replace the baseline). An autofind run, which never gates on a
    baseline, skips the check.
    """
    spec = getattr(args, "baseline", None)
    if getattr(args, "autofind", False):
        return
    try:
        check_baseline_paths(
            spec, getattr(args, "save_baseline", None), getattr(args, "json", None)
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if not spec:
        return
    if any(ch in spec for ch in "*?[") and not os.path.isfile(spec):
        paths = sorted(glob.glob(spec))
    else:
        paths = [spec]
    for path in paths:
        if not os.path.isfile(path):
            continue
        try:
            if getattr(args, "url_file", None) is not None:
                load_multi_baseline(path)
            else:
                load_results(path)
        except ResultsError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(EXIT_USAGE)


def _parse_and_validate_args(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> tuple[BenchmarkConfig, argparse.Namespace]:
    """Validate parsed CLI arguments and build a BenchmarkConfig.

    Delegates to focused sub-validators, then constructs the config object.
    Returns both the config and the raw namespace (needed by
    _determine_and_run_mode for mode-specific fields).
    """
    _validate_url_and_mode(parser, args)
    _check_output_paths(args)
    try:
        _check_report_collisions(args)
    except ValueError as exc:
        parser.error(str(exc))
    _validate_http2(parser, args)
    _validate_optional_extras(parser, args)
    _validate_export_interval(parser, args)
    _validate_export_endpoints(parser, args)

    duration = _validate_load_params(parser, args)
    body = _resolve_body(parser, args)
    tags, thresholds = _parse_tags_and_thresholds(parser, args)

    data_options = [
        _split_named_option(parser, raw, "--data") for raw in (getattr(args, "data", []) or [])
    ]
    # Load scenario file (JSON or YAML) if provided
    scenario = None
    if hasattr(args, "scenario") and args.scenario:
        try:
            scenario = load_scenario(
                args.scenario, skip_data=frozenset(name for name, _ in data_options)
            )
        except (json.JSONDecodeError, ScenarioParseError) as e:
            parser.exit(EXIT_USAGE, f"Error: could not parse scenario file {args.scenario}: {e}\n")
        except (OSError, ValueError, ImportError) as e:
            parser.error(f"Invalid --scenario: {e}")

    _apply_data_options(parser, args, scenario, data_options)

    # Scenario mode: use scenario's base_url as fallback when no positional URL given
    if scenario and args.url is None:
        if scenario.base_url:
            args.url = scenario.base_url
            # base_url is assigned after _validate_url_and_mode ran (args.url was
            # None then), so re-validate the scheme here to avoid bypass.
            _require_http_scheme(parser, args.url, " in scenario base_url")
        else:
            parser.error(
                "--scenario requires a target base URL because scenario steps contain "
                "relative paths. Either pass a URL argument "
                "(e.g. pywrkr http://host --scenario file.json) or include "
                "'base_url' in the scenario file."
            )

    # A typo in the guard's variable must not turn it off silently (#485).
    try:
        deny_private_targets()
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)

    # Build SSL config from CLI args + environment
    # The CLI reports a missing bundle itself (below) when the run would use it.
    ssl_config, env_ssl = _resolve_ssl_config(args)

    # Every target this run will reach: the URL (or scenario base_url) and
    # each --url-file entry.
    targets = [args.url] if args.url else []
    targets += [entry.url for entry in getattr(args, "url_entries", None) or []]

    # Only a run that will open the bundle looks at it: a TLS target with
    # verification on. Otherwise the setting is ignored, as it always was.
    try:
        checked = check_ca_bundle(
            ssl_config,
            targets,
            scenario,
            "--ca-bundle" if args.ca_bundle else "PYWRKR_CA_BUNDLE",
        )
    except CABundleError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if (
        not checked
        and not args.ca_bundle
        and env_ssl.ca_bundle
        and not os.path.isfile(env_ssl.ca_bundle)
    ):
        logger.warning("PYWRKR_CA_BUNDLE path does not exist: %s", env_ssl.ca_bundle)
    tls_unverified = run_uses_tls(targets, scenario) and not ssl_config.verify

    credential_check = BenchmarkConfig(
        url=args.url or "",
        headers=dict(args.headers),
        basic_auth=args.basic_auth,
        cookies=args.cookies,
        scenario=scenario,
        ssl_config=ssl_config,
    )
    try:
        check_credentials_over_tls(credential_check, targets)
    except InsecureCredentialsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    if (
        tls_unverified
        and ssl_config.allow_insecure_credentials
        and credentials_in_use(credential_check, targets)
    ):
        print(
            "WARNING: SSL verification is disabled while credentials are in use "
            "(--allow-insecure-credentials). Your credentials may be exposed to a "
            "man-in-the-middle attack.",
            file=sys.stderr,
        )
    elif tls_unverified:
        # Off by default for compatibility (#309); say so once, so an https://
        # run is not mistaken for one that checked who it was talking to.
        print(
            "NOTE: the target's TLS certificate is not verified (the default). "
            "Use --ssl-verify, or PYWRKR_SSL_VERIFY=1, to verify it.",
            file=sys.stderr,
        )

    config = BenchmarkConfig(
        url=args.url or "",
        connections=args.connections,
        duration=duration,
        num_requests=args.num_requests,
        threads=args.threads,
        method=args.method.upper(),
        headers=dict(args.headers),
        body=body,
        timeout_sec=args.timeout,
        keepalive=args.keepalive,
        ssl_config=ssl_config,
        basic_auth=args.basic_auth,
        cookies=args.cookies,
        session_cookies=args.session_cookies,
        http2=args.http2,
        follow_redirects=args.follow_redirects,
        allow_partial=args.allow_partial,
        verify_content_length=args.verify_length,
        verbosity=args.verbosity,
        csv_output=args.csv,
        html_output=args.html,
        json_output=args.json,
        html_report=args.html_report,
        users=args.users,
        ramp_up=args.ramp_up,
        think_time=args.think_time,
        think_time_jitter=args.think_jitter,
        random_param=args.random_param,
        live_dashboard=args.live,
        rate=args.rate,
        fail_on_rate=args.fail_on_rate,
        rate_ramp=args.rate_ramp,
        traffic_profile=None,
        scenario=scenario,
        latency_breakdown=args.latency_breakdown,
        tags=tags,
        otel_endpoint=args.otel_endpoint,
        prom_remote_write=args.prom_remote_write,
        export_interval=args.export_interval,
        thresholds=thresholds,
        baseline=args.baseline,
        save_baseline=args.save_baseline,
        fail_on=_parse_baseline_options(parser, args),
        strict_config=args.strict_config,
        compare_format=args.compare_format,
        websocket=_build_websocket_config(parser, args),
        read_body=not args.no_read_body,
    )

    _validate_step_thresholds(parser, config)
    _validate_rate_and_traffic(parser, args, config)

    # Scenario mode defaults to 10s if no duration/count is specified
    if (
        config.scenario
        and config.users is None
        and config.duration is None
        and config.num_requests is None
    ):
        config.duration = 10.0

    if config.scenario is not None and config.scenario.data:
        # Checked here rather than at scenario load: capacity depends on the
        # user count, request budget, and worker count, none of which the
        # scenario file knows.
        try:
            validate_unique_capacity(
                config.scenario.data,
                # Without -u, each of the -c connections is a virtual user.
                config.users or config.connections,
                config.num_requests,
                len(config.scenario.steps),
                nodes=max(1, getattr(args, "expect_workers", 1) or 1) if args.master else 1,
            )
        except ValueError as e:
            parser.error(str(e))

    # Last, so a malformed flag is reported as such before a file is opened.
    _check_baseline_input(args)
    return config, args


def _build_websocket_config(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> "WebSocketConfig | None":
    """Assemble the WebSocket settings, or None for an ordinary HTTP run.

    A ``--ws-*`` flag on an http:// target is an error rather than a no-op:
    silently ignoring it is how a run ends up not testing what was asked for.
    """
    if args.url is None or not is_websocket_url(args.url):
        used = _websocket_flags_used(args)
        if used:
            parser.error(f"{', '.join(used)} only apply to a ws:// or wss:// target")
        return None
    return WebSocketConfig(
        messages=list(args.ws_messages),
        message_interval=args.ws_message_interval,
        expect_reply=args.ws_expect_reply,
        reply_timeout=(
            args.ws_reply_timeout if args.ws_reply_timeout is not None else args.timeout
        ),
        subprotocols=list(args.ws_subprotocols),
        ping_interval=args.ws_ping_interval,
        max_message_size=args.ws_max_message_size,
        close_timeout=args.ws_close_timeout,
        reconnect=args.ws_reconnect,
        reconnect_delay=args.ws_reconnect_delay,
    )


def _determine_and_run_mode(config: BenchmarkConfig, args: argparse.Namespace) -> None:
    """Determine which mode to run and execute."""
    try:
        _run_mode(config, args)
    except CABundleError as exc:
        # Checked up front for every target we can see; this is the net for a
        # bundle that went bad (or a URL built from a template) mid-run.
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_FAILED)
    except OutputWriteError as exc:
        # A runner that returns a list rather than an exit code reports an
        # unwritable output by raising; the work it did rides along.
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(combine_exit_codes(_exit_code_of(exc.result, args), EXIT_FAILED))


def _exit_code_of(result: object, args: argparse.Namespace) -> int:
    """The exit code the finished work would have had without the write failure."""
    items = result if isinstance(result, list) else []
    if args.autofind:
        return autofind_exit_code(items)
    return combine_exit_codes(*(getattr(r, "exit_code", 0) for r in items))


async def _run_master_with_signals(
    config: BenchmarkConfig,
    args: argparse.Namespace,
    worker_secret: "str | None",
    *,
    worker_wait_timeout: float,
):
    """Run the master with SIGINT/SIGTERM handled.

    The first signal makes the master report what it has and exit 130 (see
    ``run_master``). A second one exits at once: no report, no traceback.
    """
    interrupt = Interrupt()
    # The uninstall callback is dropped on purpose: this process exits right after
    # the master returns, and putting the default SIGINT handler back would let a
    # late second Ctrl-C kill it with a traceback (exit -2) instead of 130.
    interrupt.install()

    async def _exit_on_second_signal() -> None:
        await interrupt.force.wait()
        sys.stdout.flush()
        sys.stderr.flush()
        # Not sys.exit: this is a task, and the master may be stuck in a socket
        # call that cancellation would only abandon. The OS closes the sockets.
        os._exit(EXIT_INTERRUPTED)

    watcher = asyncio.create_task(_exit_on_second_signal())
    try:
        return await run_master(
            config,
            args.bind,
            args.port,
            args.expect_workers,
            worker_secret=worker_secret,
            worker_wait_timeout=worker_wait_timeout,
            interrupt=interrupt,
        )
    finally:
        watcher.cancel()


def _run_mode(config: BenchmarkConfig, args: argparse.Namespace) -> None:
    """Run the selected mode and exit with its code."""
    if config.websocket is not None:
        _, exit_code = asyncio.run(run_websocket_benchmark(config))
        sys.exit(exit_code)
    elif args.url_file is not None:
        # Reuse the entries parsed during validation (see _validate_url_and_mode)
        # to avoid a redundant re-parse and the TOCTOU window. Fall back to a
        # fresh parse only if validation did not run (e.g. direct unit calls).
        url_entries = getattr(args, "url_entries", None)
        if url_entries is None:
            url_entries = load_url_file(args.url_file)
        results = asyncio.run(run_multi_url(url_entries, config))
        exit_code = combine_exit_codes(*(r.exit_code for r in results))
        sys.exit(exit_code)
    elif args.master:
        worker_secret = _resolve_worker_secret(args)
        result = asyncio.run(
            _run_master_with_signals(
                config,
                args,
                worker_secret,
                # Resolved during validation; a hand-built Namespace may lack it.
                worker_wait_timeout=(
                    DEFAULT_WORKER_WAIT_TIMEOUT
                    if getattr(args, "worker_wait_timeout", None) is None
                    else args.worker_wait_timeout
                ),
            )
        )
        if result:
            _, exit_code = result
            sys.exit(exit_code)
        sys.exit(1)
    elif args.autofind:
        af_config = AutofindConfig(
            url=args.url,
            max_error_rate=args.max_error_rate,
            max_p95=args.max_p95,
            step_duration=args.step_duration,
            start_users=args.start_users,
            max_users=args.max_users,
            step_multiplier=args.step_multiplier,
            think_time=args.think_time,
            think_time_jitter=args.think_jitter,
            random_param=args.random_param,
            timeout_sec=args.timeout,
            keepalive=config.keepalive,
            connections=config.connections,
            ssl_config=config.ssl_config,
            json_output=args.json,
            tags=config.tags,
            otel_endpoint=config.otel_endpoint,
            prom_remote_write=config.prom_remote_write,
            export_interval=config.export_interval,
        )
        steps = asyncio.run(run_autofind(af_config))
        # Autofind must be usable as a CI gate: 1 when every step failed, 2 when
        # no step passed the --max-p95/--max-error-rate gate, 4 for an export-only
        # failure, 0 otherwise.
        sys.exit(autofind_exit_code(steps))
    elif config.users is not None:
        _, exit_code = asyncio.run(run_user_simulation(config))
        sys.exit(exit_code)
    else:
        _, exit_code = asyncio.run(run_benchmark(config))
        sys.exit(exit_code)


def _exit_for_import_oserror(exc: OSError, output: "str | None") -> NoReturn:
    """Exit for an OS error from har-import / openapi-import.

    A failure on the OUTPUT file is a failed run (1); anything else is the named
    input that cannot be read (64).
    """
    print(f"Error: {exc}", file=sys.stderr)
    on_output = bool(output) and exc.filename is not None and str(exc.filename) == str(output)
    # A missing output directory is a bad path on the command line (as in the
    # main command's pre-flight); any other write failure is a failed run.
    missing_dir = isinstance(exc, FileNotFoundError)
    sys.exit(EXIT_FAILED if on_output and not missing_dir else EXIT_USAGE)


def _har_skip_headers(skip: list[str] | None, keep: list[str] | None) -> list[str]:
    """Effective har-import skip list: defaults plus --skip-headers minus --keep-header."""
    kept = {name.strip().lower() for name in (keep or [])}
    names = [*HarImportConfig().skip_headers, *(name.strip().lower() for name in (skip or []))]
    return [name for name in dict.fromkeys(names) if name and name not in kept]


def _run_har_import(args: argparse.Namespace) -> None:
    """Execute the har-import subcommand."""
    config = HarImportConfig(
        include_static=args.include_static,
        exclude_patterns=args.exclude_patterns,
        include_patterns=args.include_patterns,
        allowed_domains=args.domains,
        preserve_headers=args.preserve_headers,
        skip_headers=_har_skip_headers(
            getattr(args, "skip_headers", None), getattr(args, "keep_header", None)
        ),
        add_think_time=not args.no_think_time,
        think_time_multiplier=args.think_time_multiplier,
        assert_status=args.assert_status,
    )
    try:
        content = convert_har(
            har_path=args.har_file,
            output_path=args.output,
            output_format=args.format,
            config=config,
            name=args.name,
        )
    # TypeError as well: a HAR whose fields are the wrong type should be
    # reported the same way as one that is malformed, not as a traceback.
    except (FileNotFoundError, TypeError, ValueError) as e:
        print(f"Error: {safe_text(str(e))}", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    except OSError as e:
        _exit_for_import_oserror(e, args.output)

    if args.output:
        entries_word = "scenario" if args.format == "scenario" else "URL file"
        print(f"Wrote {entries_word} to {args.output}")
    else:
        print(content, end="")


def main() -> None:
    """CLI entry point for pywrkr."""
    _existing_handlers = list(logging.getLogger().handlers)
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s [%(name)s] %(message)s",
    )
    # Only the handler basicConfig just created; a host's own handlers are left alone.
    # Covers third-party child loggers created after the logger-level filters
    # were installed (see reporting._install_otel_log_redaction).
    from pywrkr.reporting import _install_handler_redaction

    _install_handler_redaction(
        [h for h in logging.getLogger().handlers if h not in _existing_handlers]
    )
    # Intercept subcommands before the main parser (which has a positional
    # `url` argument that would swallow the subcommand name).
    if len(sys.argv) > 1 and sys.argv[1] == "har-import":
        parser = _build_har_import_parser()
        args = parser.parse_args(sys.argv[2:])
        _run_har_import(args)
        return

    if len(sys.argv) > 1 and sys.argv[1] == "compare":
        _run_compare(_build_compare_parser().parse_args(sys.argv[2:]))
        return

    if len(sys.argv) > 1 and sys.argv[1] == "openapi-import":
        _run_openapi_import(_build_openapi_import_parser().parse_args(sys.argv[2:]))
        return

    if len(sys.argv) > 1 and sys.argv[1] == "summary":
        _run_summary(_build_summary_parser().parse_args(sys.argv[2:]))
        return

    parser = _build_parser()
    args = parser.parse_args()
    config, args = _parse_and_validate_args(parser, args)
    apply_verbosity_logging(config.verbosity)
    _determine_and_run_mode(config, args)


if __name__ == "__main__":
    main()
