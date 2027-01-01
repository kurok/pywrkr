"""Data structures and scenario loading for pywrkr."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import difflib
import json
import logging
import math
import os
import random
import re
import signal
import sys
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, ClassVar, NamedTuple, Self
from urllib.parse import unquote_plus, urlparse, urlsplit

from pywrkr.assertions import parse_step_assertions, warn_without_time_unit
from pywrkr.input_files import read_input_text
from pywrkr.templating import (
    EXTRACT_SOURCES,
    ON_EXTRACT_FAILURE_CHOICES,
    ON_TEMPLATE_ERROR_CHOICES,
    Extractor,
    compile_extractor,
    is_valid_var_name,
)
from pywrkr.terminal import safe_text

if TYPE_CHECKING:
    from pywrkr.assertions import StepAssertions
    from pywrkr.compare import FailOn
    from pywrkr.feeders import Feeder
    from pywrkr.traffic_profiles import TrafficProfile

logger = logging.getLogger(__name__)


HTTP_SCHEMES = ("http", "https")
#: URL schemes that select WebSocket mode.
WS_SCHEMES = ("ws", "wss")


# A run of these is one word in camelCase or snake/kebab case, the way people
# write it; random base64 rarely is.
_WORD_SHAPE_RE = re.compile(r"[A-Z]?[a-z]+(?:[_-]?[A-Z]?[a-z]+)*|[A-Z]+(?:[_-]?[A-Z]+)*")
_QUERY_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.\[\]-]*")
_QUERY_ALNUM_RUN_RE = re.compile(r"[A-Za-z0-9]+")
_QUERY_ALNUM_WORD_RE = re.compile(r"(?:%s)[0-9]{0,3}" % _WORD_SHAPE_RE.pattern)
_QUERY_NAME_MAX_LEN = 32
_QUERY_MAX_PARTS = 16
_REDACTED = "<redacted>"


def _query_name_is_safe(name: str) -> bool:
    """Whether a query parameter name looks like an identifier, not a secret."""
    if len(name) > _QUERY_NAME_MAX_LEN or not _QUERY_NAME_RE.fullmatch(name):
        return False
    return all(_QUERY_ALNUM_WORD_RE.fullmatch(run) for run in _QUERY_ALNUM_RUN_RE.findall(name))


def _redact_query(query: str) -> str:
    """Redact a query string, keeping the names of parameters that look like identifiers.

    Values are never shown. A name is shown only when, after URL-decoding, it is
    short, identifier-shaped and made of word-like runs; anything else (a token
    used as a name, control characters, ``%``-junk) and bare parts without ``=``
    show as ``<redacted>``. At most 16 parts are kept; the rest collapse to one
    ``&<redacted>``.

    Args:
        query: The raw query string, without the leading ``?``.

    Returns:
        For example ``ms=<redacted>&plain=<redacted>``.
    """
    parts = [part for part in query.split("&") if part]
    shown = []
    for part in parts[:_QUERY_MAX_PARTS]:
        name, sep, _ = part.partition("=")
        decoded = unquote_plus(name)
        if not sep:
            shown.append(_REDACTED)
        elif _query_name_is_safe(decoded):
            shown.append(f"{decoded}={_REDACTED}")
        else:
            shown.append(f"{_REDACTED}={_REDACTED}")
    if len(parts) > _QUERY_MAX_PARTS:
        shown.append(_REDACTED)
    return "&".join(shown)


_SINGLE_SLASH_SCHEME = re.compile(r"[^/@]*:/")


def _strip_fallback_userinfo(head: str) -> str:
    """Drop ``user:pass@`` from *head*, a URL without a parsed scheme and host.

    The authority is located explicitly: after ``://``, after a leading ``//``,
    or after the ``scheme:/`` of a single-slash typo; failing those the text up
    to the first ``/`` is taken as one. Only an ``@`` inside the authority
    counts, so ``/users/@me/x`` and ``${base}/x@y`` come back unchanged.
    """
    # Userinfo ahead of the first "/" always goes, as before the scheme/host
    # hunt below: "u:pw@h/a/https://o" and "junk u:pw@h ... ://x" both end up
    # without "u:pw@".
    slash = head.find("/")
    cut = len(head) if slash == -1 else slash
    head = head[:cut].rpartition("@")[2] + head[cut:]
    marker = head.find("://")
    if marker != -1 and head.find("/", 0, marker) != -1:
        marker = -1  # a "://" inside the path is not the authority's
    if marker != -1:
        start = marker + 3
    elif head.startswith("//"):
        start = 0
    else:
        typo = _SINGLE_SLASH_SCHEME.match(head)
        if typo is None:
            start = -1
        else:
            start = typo.end()
    if start == -1:
        start = 0
    else:
        # "http:///host" and "//host": the run of slashes belongs to the prefix.
        while start < len(head) and head[start] == "/":
            start += 1
    end = head.find("/", start)
    if end == -1:
        end = len(head)
    authority = head[start:end]
    return head[:start] + authority.rpartition("@")[2] + head[end:]


def loggable_url(url: str, *, keep_query_names: bool = False) -> str:
    """A URL fit for a log line or report: no userinfo, and the query redacted.

    A target URL can carry a token in its query string, its path parameters
    or its fragment (or ``user:pass@`` in its authority), and logs -- CI logs
    especially -- are kept and shared.

    Args:
        url: The URL to log.
        keep_query_names: Keep the names of identifier-like query parameters
            and redact only their values (``?ms=<redacted>``). When False the
            whole query is ``?<redacted>``; use that for free text.

    Returns:
        ``scheme://host[:port]/path``, with ``;<redacted>``, ``?...<redacted>``
        or ``#<redacted>`` marking what was removed. A string that does not
        parse as a URL comes back as ``<unparseable url>``.
    """
    try:
        parsed = urlsplit(url)
        host = parsed.netloc.rpartition("@")[2]
        if parsed.scheme and parsed.netloc:
            shown = f"{parsed.scheme}://{host}{_strip_path_params(parsed.path)}"
        else:
            # No authority to anchor on: drop anything up to an "@" too.
            head = url.split("#", 1)[0].split("?", 1)[0]
            shown = _strip_path_params(_strip_fallback_userinfo(head))
    except ValueError:
        return "<unparseable url>"
    query = ""
    if parsed.query:
        redacted = _redact_query(parsed.query) if keep_query_names else ""
        query = "?" + (redacted or _REDACTED)
    return shown + query + ("#<redacted>" if parsed.fragment else "")


def default_step_name(method: str, path: str, index: int | None = None) -> str:
    """The name an unnamed scenario step gets, with the path redacted.

    One definition for the scenario loader (which passes the 1-based *index*),
    the runtime fallback and the ``step:`` threshold check, so they agree.
    """
    name = f"{method} {loggable_url(str(path), keep_query_names=True)}"
    return name if index is None else f"Step {index}: {name}"


def _strip_path_params(path: str) -> str:
    """Replace each path segment's ``;params`` with ``;<redacted>``, keeping later segments."""
    segments = []
    for segment in path.split("/"):
        name, sep, _ = segment.partition(";")
        segments.append(name + (";<redacted>" if sep else ""))
    return "/".join(segments)


def check_url_scheme(url: object, context: str = "", extra_schemes: tuple[str, ...] = ()) -> None:
    """Refuse a target URL whose scheme pywrkr does not drive.

    Shared by the CLI, which turns the error into a usage error, and a
    distributed worker, which refuses a config from its master with it (#304).

    Args:
        url: The target URL. Anything that is not a string is refused.
        context: Woven into the message to say which input was rejected.
        extra_schemes: Schemes allowed on top of http and https (ws, wss).

    Raises:
        ValueError: The scheme is not http, https or one of *extra_schemes*.
    """
    allowed = HTTP_SCHEMES + extra_schemes
    if not isinstance(url, str) or urlparse(url).scheme not in allowed:
        names = [f"{s}://" for s in allowed]
        wanted = f"{', '.join(names[:-1])} or {names[-1]}"
        shown = loggable_url(url) if isinstance(url, str) else url
        raise ValueError(f"Invalid URL scheme{context}: {shown}. Use {wanted}")


def encode_url_chars(text: str) -> str:
    """Percent-encode whitespace and control characters in *text*, and only those.

    Existing ``%xx`` escapes and every other character are kept, so the result
    passes :func:`check_url_chars`.
    """
    return "".join(f"%{ord(c):02X}" if ord(c) <= 0x20 or ord(c) == 0x7F else c for c in text)


def check_basic_auth(value: object) -> None:
    """Refuse a ``--basic-auth`` value that is not ``user:pass``.

    RFC 7617 splits the credentials on the first colon, so ``user:``, ``:pass``,
    ``:`` and ``user:pa:ss`` are all valid. The value is never echoed: it holds
    a password.

    Raises:
        ValueError: *value* is not a string, has no ``:``, holds CR, LF or NUL, or
            cannot be encoded.
    """
    if not isinstance(value, str) or ":" not in value:
        raise ValueError("--basic-auth (-A) expects user:pass (no ':' found)")
    if any(c in value for c in "\r\n\0"):
        raise ValueError("--basic-auth (-A) may not contain CR, LF or NUL")
    try:
        value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        # Without the original error, which holds the value.
        raise ValueError("--basic-auth (-A) has a character that cannot be sent") from None


def check_max_response_bytes(value: object, name: str = "max_response_bytes") -> None:
    """Require a finite byte budget even when a config did not come from the CLI."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def check_verbosity(value: object) -> None:
    """Refuse a verbosity level outside 0-4 (a bool or a non-int is refused too).

    Raises:
        ValueError: *value* is not an int from 0 to 4.
    """
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 4:
        raise ValueError(f"--verbosity (-v) must be between 0 and 4, got {value!r}")


#: What HTTP calls a token: the syntax for methods, header names and cookie names.
_HTTP_TOKEN_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_COOKIE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def check_method(method: object, where: str) -> None:
    """Raise ValueError unless *method* can be sent as an HTTP method."""
    if not isinstance(method, str) or not _HTTP_TOKEN_RE.fullmatch(method):
        raise ValueError(f"{where} must be one word such as GET, got {method!r}")


def check_header(name: str, value: str, where: str) -> None:
    """Refuse a header that would make every request fail.

    Raises:
        ValueError: The name is not an HTTP token, or the value holds CR, LF or
            NUL. The message quotes neither, because they may carry a token.
    """
    if any(c in name or c in value for c in "\r\n\0"):
        raise ValueError(f"{where}: names and values may not contain CR, LF or NUL")
    if not _HTTP_TOKEN_RE.fullmatch(name):
        raise ValueError(
            f"{where}: a header name must be ASCII letters, digits or any of "
            "!#$%&'*+-.^_`|~, without spaces"
        )


def check_cookie(value: object, where: str) -> None:
    """Check one cookie string, which may contain several semicolon-separated pairs.

    Errors describe the source and the rule without quoting any cookie data.
    """
    if not isinstance(value, str):
        raise ValueError(f"{where}: cookie entries must be strings")
    if _COOKIE_CONTROL_RE.search(value):
        raise ValueError(f"{where}: a cookie contains control characters such as CR, LF or NUL")
    for index, pair in enumerate(value.split(";")):
        if index:
            pair = pair.lstrip(" ")
        name, separator, _ = pair.partition("=")
        if not separator:
            raise ValueError(f"{where}: each cookie pair must be in name=value format")
        if not _HTTP_TOKEN_RE.fullmatch(name):
            raise ValueError(f"{where}: a cookie name must be a non-empty HTTP token")


def check_url_chars(url: object, context: str = "") -> None:
    """Refuse a URL that holds whitespace or a control character.

    A space is percent-encoded by the HTTP client, but a tab or newline is
    dropped silently, so the request goes to a different URL than the one typed.
    The message gives the position only, never the URL, because a URL can hold
    credentials. Anything that is not a string is left to the scheme check.

    Raises:
        ValueError: *url* has a character with a code of 0x20 or less, or 0x7f.
    """
    if not isinstance(url, str):
        return
    for position, char in enumerate(url):
        if ord(char) <= 0x20 or ord(char) == 0x7F:
            raise ValueError(
                f"URL{context} contains whitespace or a control character at position "
                f"{position}; percent-encode it (a space is %20)"
            )


def validate_target_url(url: object, *, allow_ws: bool = False, context: str = "") -> None:
    """Refuse a target URL that pywrkr cannot send a request to.

    One definition for the CLI, the library API and a distributed worker, so
    they accept and reject the same URLs (#391). The checks run in this order:
    a string that is not blank, no whitespace or control characters, an
    http(s) scheme (ws(s) too with *allow_ws*), a host, and a port from 1 to
    65535. A message never quotes the authority, because it can hold
    credentials.

    Args:
        url: The target URL.
        allow_ws: Accept ws and wss as well as http and https.
        context: Woven into the message to say which input was rejected.

    Raises:
        ValueError: *url* is not a usable target URL.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"Missing target URL{context}")
    check_url_chars(url, context)
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        raise ValueError(f"URL{context} is not valid: malformed host") from None
    check_url_scheme(url, context, WS_SCHEMES if allow_ws else ())
    if not host:
        raise ValueError(f"URL has no host{context}: {loggable_url(url)}")
    try:
        port = parts.port
    except ValueError:
        port = 0
    if port == 0 or (port is not None and not 0 < port <= 65535):
        raise ValueError(f"URL{context} has an invalid port: port must be 1-65535")


def is_same_origin_path(path: str) -> bool:
    """True if *path* cannot change the authority of ``scheme://netloc`` it follows.

    Text after a leading ``/``, ``?`` or ``#`` stays in the path, query or
    fragment; anything else (``@host``, ``.host``, ``:port``, more port digits)
    would extend or replace the host.
    """
    return path == "" or path[0] in "/?#"


def check_think_time(value: object, where: str) -> None:
    """Refuse a ``think_time`` that is not a finite number >= 0; None means not set.

    Raises:
        ValueError: *value* is a string, a bool, negative, infinite, NaN or
            any other type.
    """
    if value is None:
        return
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 <= value <= sys.float_info.max
    ):
        raise ValueError(
            f"{where} 'think_time' must be a number or null, finite and >= 0, got {value!r}"
        )


def check_step_name(name: object, where: str) -> None:
    """Raise ValueError unless *name* is a string or None (the default name)."""
    if name is not None and not isinstance(name, str):
        kind = type(name).__name__
        hint = "" if isinstance(name, (dict, list)) else f"; write {str(name)!r} in quotes"
        raise ValueError(f"{where} 'name' must be a string, got {kind}{hint}")


def check_step_body(body: object, where: str) -> None:
    """Raise ValueError unless a structured step *body* can be sent as JSON.

    YAML has values that JSON lacks. An unquoted ``2026-12-22`` is a date, and an
    alias can make a list contain itself. Such a body would only fail when a
    worker encodes it, in the middle of the run.
    """

    def check(value: object, at: str, parents: frozenset[int]) -> None:
        if value is None or isinstance(value, (str, int, float)):
            return
        if not isinstance(value, (dict, list, tuple)):
            hint = f"; write {str(value)!r} in quotes" if isinstance(value, datetime.date) else ""
            raise ValueError(f"{where} {at} must be a JSON value, got {type(value).__name__}{hint}")
        if id(value) in parents:
            raise ValueError(f"{where} {at} contains itself")
        parents |= {id(value)}
        if not isinstance(value, dict):
            for i, item in enumerate(value):
                check(item, f"{at}[{i}]", parents)
            return
        for key, item in value.items():
            if key is not None and not isinstance(key, (str, int, float)):
                hint = f"; write {str(key)!r} in quotes" if isinstance(key, datetime.date) else ""
                raise ValueError(
                    f"{where} {at} has a key that is not a string but a {type(key).__name__}{hint}"
                )
            check(item, f"{at}[{key!r}]", parents)

    if isinstance(body, (dict, list, tuple)):
        try:
            check(body, "'body'", frozenset())
        except RecursionError:
            raise ValueError(f"{where} 'body' is nested too deeply") from None


def check_scenario_steps(config: BenchmarkConfig, context: str = "") -> None:
    """Apply :func:`check_scenario` to the scenario of *config*, if it has one.

    For a distributed worker (a config from its master) and the library API.
    """
    if config.scenario is not None:
        check_scenario(config.scenario, context)


def check_scenario(
    scenario: Scenario, context: str = "", *, strict_datasets: "bool | None" = None
) -> None:
    """Refuse an empty scenario or steps that pywrkr cannot use.

    The one set of rules for a finished scenario: :func:`load_scenario` applies it
    to a file, and :func:`check_scenario_steps` to a config. Steps count from 1,
    as in the report. A path that starts with ``${`` is only known once rendered and is
    skipped for the host rule, and one that holds ``${`` skips the character
    check. *strict_datasets* is described at :func:`validate_scenario_templates`.

    Raises:
        ValueError: The scenario is empty, a step path is not a string, a
            ``ws`` step names a different path, a path has a bad scheme or a
            whitespace or control character, or a literal HTTP step path does
            not start with ``/``, ``?`` or ``#`` (it would change the target
            host). Also: a ``think_time``, ``hold`` or ``max_latency`` that is
            not a finite number >= 0, a name that is not a string, a body that
            JSON cannot hold, a method or header that HTTP cannot send,
            assertions on a ``ws`` step, ``send``,
            ``expect_message_contains`` or ``hold`` on an HTTP step, or a
            placeholder that can never be filled (see
            :func:`validate_scenario_templates`).
    """
    if not scenario.steps:
        raise ValueError(f"Scenario{context} must contain at least one step")
    check_think_time(scenario.think_time, f"Scenario{context}")
    for i, step in enumerate(scenario.steps, 1):
        if not isinstance(step.path, str):
            raise ValueError(f"Scenario step {i} path{context} is not a string")
        check_think_time(step.think_time, f"Scenario step {i}{context}")
        check_step_name(step.name, f"Scenario step {i}{context}")
        check_step_body(step.body, f"Scenario step {i}{context}")
        if step.ws is None:
            for key in ("send", "expect_message_contains", "hold"):
                # A null, or a hold of 0, asks for nothing.
                if getattr(step, key) not in (None, 0):
                    raise ValueError(
                        f"Scenario step {i}{context} sets '{key}', which works only on a "
                        "'ws' step; this step has no 'ws'"
                    )
        # A scenario file cannot hold these; a step built in Python can.
        for key, value in (("hold", step.hold), ("max_latency", step.assertions.max_latency)):
            if value is not None and not 0 <= value <= sys.float_info.max:
                raise ValueError(
                    f"Scenario step {i}{context} '{key}' must be finite and >= 0, got {value!r}"
                )
        if step.ws is not None:
            if step.assertions.any:
                raise ValueError(
                    f"Scenario step {i}{context} has assertions, which are not evaluated "
                    "on a 'ws' step; use 'expect_message_contains'"
                )
            if step.ws != step.path:
                raise ValueError(f"Scenario step {i}{context} sets 'ws' and a different 'path'")
            # ws_connect also takes http(s), and so does this check.
            where = f" in scenario step {i}{context}"
            if "${" not in step.path:
                validate_target_url(step.path, allow_ws=True, context=where)
            elif not step.path.startswith("${"):
                check_url_scheme(step.path, where, WS_SCHEMES)
        else:
            check_method(step.method, f"Scenario step {i}{context} 'method'")
            if "${" not in step.path:
                check_url_chars(step.path, f" in scenario step {i} path{context}")
            # A path that starts with ${ is only known once rendered; the rest
            # begins with a literal that fixes whether it can stay on the host.
            if not step.path.startswith("${") and not is_same_origin_path(step.path):
                raise ValueError(f"Scenario step {i} path{context} must start with '/', '?' or '#'")
    validate_scenario_templates(scenario, strict_datasets=strict_datasets)


# ---------------------------------------------------------------------------
# Default constants
# ---------------------------------------------------------------------------
DEFAULT_CONNECTIONS = 10
DEFAULT_DURATION = 10.0
DEFAULT_THREADS = 4
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DEFAULT_THINK_TIME_JITTER = 0.5
DEFAULT_MASTER_PORT = 9220

# ---------------------------------------------------------------------------
# Reservoir sampling defaults – controls memory bounds for collected data
# ---------------------------------------------------------------------------
# Maximum number of latency/breakdown samples kept in memory per WorkerStats.
# Reservoir sampling preserves statistical accuracy for percentile estimation
# while bounding memory usage.  100k entries ≈ 800 KB for floats.
DEFAULT_RESERVOIR_SIZE = 100_000
# Samples each connection or user keeps per scenario step, and the least a step
# keeps in a merged result: the smallest number that still resolves p99.99.
STEP_RESERVOIR_SIZE = 10_000
# Step samples in a merged result, shared by its steps (see step_sample_capacity).
STEP_SAMPLE_BUDGET = 80_000
# Entries in a merged rps_timeline (see bound_timeline).
MAX_TIMELINE_ENTRIES = 100_000

# -- WebSocket defaults ------------------------------------------------------
#: Seconds between sends on one socket. One per second is a realistic
#: client heartbeat and keeps a 500-socket run from saturating a laptop.
DEFAULT_WS_MESSAGE_INTERVAL = 1.0
#: Seconds to wait for the peer's close frame before dropping the transport.
DEFAULT_WS_CLOSE_TIMEOUT = 5.0
#: Frame size ceiling. aiohttp's own default; stated here so it is tunable.
DEFAULT_WS_MAX_MESSAGE_SIZE = 4 * 1024 * 1024
#: Pause before reopening a socket under --ws-reconnect. Without it a target
#: that refuses the upgrade turns the run into a reconnect spin loop.
DEFAULT_WS_RECONNECT_DELAY = 1.0

# Maximum number of unique error type keys tracked per WorkerStats.
# Once the cap is reached, new error strings are folded into a catch-all key.
DEFAULT_MAX_ERROR_TYPES = 1_000
DEFAULT_AUTOFIND_MAX_ERROR_RATE = 1.0
DEFAULT_AUTOFIND_MAX_P95 = 5.0
DEFAULT_AUTOFIND_STEP_DURATION = 30.0
DEFAULT_AUTOFIND_START_USERS = 10
DEFAULT_AUTOFIND_MAX_USERS = 10000
DEFAULT_AUTOFIND_STEP_MULTIPLIER = 2.0

#: Accepted values for the scenario-level ``session`` option. ``persistent``
#: carries a VU's cookies across iterations; ``fresh_per_iteration`` empties the
#: jar at the top of each iteration so every pass looks like a new visitor.
SESSION_CHOICES = ("persistent", "fresh_per_iteration")


@dataclass
class SSLConfig:
    """SSL/TLS configuration for HTTP connections."""

    verify: bool = False  # Whether to verify SSL certificates
    ca_bundle: str | None = None  # Path to CA bundle file (implies verify)
    #: Lab opt-out (#491): send credentials over TLS that is not verified.
    allow_insecure_credentials: bool = False

    # Only BenchmarkConfig's default factory sets this marker. Keep it out of
    # the dataclass fields so equality and serialization use just the settings.
    _implicit = False

    @classmethod
    def _benchmark_default(cls) -> Self:
        config = cls()
        config._implicit = True
        return config

    def __setattr__(self, name: str, value: Any) -> None:
        # An in-place edit counts even when it sets verify to its default False.
        if self._implicit and name in self.__dataclass_fields__:
            self._implicit = False
        super().__setattr__(name, value)

    def __post_init__(self) -> None:
        # A bundle only means something when certificates are checked, so naming
        # one turns verification on instead of being silently ignored (#491).
        if self.ca_bundle:
            self.verify = True

    @classmethod
    def from_env(cls, warn_missing_bundle: bool = True) -> "SSLConfig":
        """Create SSLConfig from environment variables.

        Environment variables:
            PYWRKR_SSL_VERIFY: Set to '1', 'true', or 'yes' to enable SSL
                verification.  Any other non-empty value triggers a warning.
            PYWRKR_CA_BUNDLE: Path to a custom CA bundle file. Implies
                verification; combined with an explicit PYWRKR_SSL_VERIFY=0 it
                is a contradiction and raises ``ValueError``.
            PYWRKR_ALLOW_INSECURE_CREDENTIALS: Same truthy values; allows
                credentials over TLS that is not verified.

        Raises:
            ValueError: PYWRKR_CA_BUNDLE is set while PYWRKR_SSL_VERIFY
                explicitly turns verification off.
        """
        _TRUTHY = {"1", "true", "yes"}
        _FALSY = {"0", "false", "no", ""}

        verify_env = os.environ.get("PYWRKR_SSL_VERIFY", "").lower()
        verify = verify_env in _TRUTHY
        if verify_env and verify_env not in _TRUTHY and verify_env not in _FALSY:
            logger.warning(
                "Unrecognised PYWRKR_SSL_VERIFY value %r — treating as disabled. "
                "Use one of: 1, true, yes, 0, false, no.",
                verify_env,
            )

        ca_bundle = os.environ.get("PYWRKR_CA_BUNDLE") or None
        if ca_bundle and verify_env in {"0", "false", "no"}:
            raise ValueError(
                "PYWRKR_CA_BUNDLE is set but PYWRKR_SSL_VERIFY turns verification off; "
                "a CA bundle only applies when certificates are verified. "
                "Unset one of them."
            )
        if warn_missing_bundle and ca_bundle and not os.path.isfile(ca_bundle):
            logger.warning("PYWRKR_CA_BUNDLE path does not exist: %s", ca_bundle)

        allow = os.environ.get("PYWRKR_ALLOW_INSECURE_CREDENTIALS", "").lower() in _TRUTHY

        config = cls(verify=verify, ca_bundle=ca_bundle, allow_insecure_credentials=allow)
        logger.debug(
            "SSL config from environment: verify=%s, ca_bundle=%s, allow_insecure_credentials=%s",
            config.verify,
            ca_bundle,
            allow,
        )
        return config


@dataclass
class RequestResult:
    """Result of a single HTTP request."""

    status: int
    latency: float  # seconds
    bytes_read: int
    error: str | None = None


#: Every phase a backend may report; the aiohttp trace hooks measure all of them.
#: Kept here rather than in backends.py so config has no import dependency on it.
LATENCY_PHASES = ("dns", "connect", "tls", "ttfb", "transfer", "total")


@dataclass
class LatencyBreakdown:
    """Per-request latency breakdown into phases."""

    dns: float = 0.0  # DNS lookup time (seconds)
    connect: float = 0.0  # TCP connect time (seconds)
    tls: float = 0.0  # TLS handshake time (seconds)
    ttfb: float = 0.0  # Time to first byte (seconds)
    transfer: float = 0.0  # Response body transfer time (seconds)
    is_reused: bool = False  # True if the connection was reused (DNS/connect/TLS will be 0)
    # Which phases this sample actually measured. A backend without connection
    # hooks (httpx) reports a shorter list, so the aggregator can omit those
    # phases instead of averaging in zeros that never happened.
    available: tuple[str, ...] = LATENCY_PHASES


class ReservoirSampler(list):
    """Fixed-capacity list that uses reservoir sampling to maintain a
    statistically representative sample.

    Behaves like a regular ``list`` (supports iteration, indexing, ``len``,
    ``sorted()``, etc.) so existing code that reads ``stats.latencies`` or
    ``stats.breakdowns`` works unchanged.

    When the number of items added exceeds *capacity*, new items randomly
    replace existing ones with decreasing probability, preserving a uniform
    sample of all items seen so far (Algorithm R – Vitter 1985).

    Attributes:
        capacity: Maximum number of items retained.
        total_seen: Total number of items offered via ``append``.
    """

    __slots__ = ("capacity", "total_seen")

    def __init__(self, capacity: int = DEFAULT_RESERVOIR_SIZE, iterable=()):
        super().__init__()
        self.capacity = capacity
        self.total_seen = 0
        for item in iterable:
            self.append(item)

    # -- core mutation via append (the hot path) ----------------------------

    def append(self, item):
        self.total_seen += 1
        if len(self) < self.capacity:
            super().append(item)
        else:
            j = int(random.random() * self.total_seen)
            if j < self.capacity:
                self[j], item = item, self[j]
            self._drop(item)

    def extend(self, iterable):
        for item in iterable:
            self.append(item)

    # -- helpers for merge / serialization ----------------------------------

    @classmethod
    def from_list(
        cls, items: list, capacity: int = DEFAULT_RESERVOIR_SIZE, total_seen: int | None = None
    ) -> Self:
        """Reconstruct a sampler from an already-sampled list.

        Used during deserialization and merge operations.  If *total_seen*
        is ``None`` it defaults to ``len(items)`` (i.e. no sampling occurred).
        """
        sampler = cls(capacity)
        list.extend(sampler, items[:capacity])
        sampler.total_seen = total_seen if total_seen is not None else len(items)
        return sampler

    # -- what a sample cannot give: see LatencySampler ------------------------

    def _drop(self, item) -> None:
        """Count an *item* that the sample does not hold, or no longer."""

    def totals(self):
        """The values that cover every item offered (none here)."""

    def set_totals(self, parts: list) -> None:
        """Take over the :meth:`totals` of the samplers that this one was made from."""

    def __eq__(self, other):
        if isinstance(other, ReservoirSampler):
            return (
                list.__eq__(self, other)
                and self.capacity == other.capacity
                and self.total_seen == other.total_seen
            )
        return list.__eq__(self, other)

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self):
        return (
            f"ReservoirSampler(capacity={self.capacity}, "
            f"total_seen={self.total_seen}, len={len(self)})"
        )


class LatencyTotals(NamedTuple):
    """What a :class:`LatencySampler` knows about every latency offered to it."""

    low: float  # smallest finite value, inf if there is none
    high: float  # largest finite value, -inf if there is none
    total: float
    squares: float  # sum of the squares


class LatencySampler(ReservoirSampler):
    """A reservoir of latencies that also knows what a sample cannot give.

    The slowest request of a long run is in the sample only by chance (#697), so
    the extremes and the sums behind the mean and the standard deviation must
    cover every value. The sampler counts the values that it drops, and
    :meth:`totals` adds those that it holds. A request therefore costs nothing
    extra until the reservoir is full.
    """

    __slots__ = ("_low", "_high", "_total", "_squares")

    def __init__(self, capacity: int = DEFAULT_RESERVOIR_SIZE, iterable=()):
        self._low = math.inf
        self._high = -math.inf
        self._total = 0.0
        self._squares = 0.0
        super().__init__(capacity, iterable)

    def _drop(self, item) -> None:
        if item < self._low and item > -math.inf:
            self._low = item
        if item > self._high and item < math.inf:
            self._high = item
        self._total += item
        self._squares += item * item

    def totals(self) -> LatencyTotals:
        """The values that cover every latency offered. Takes time in proportion to the sample."""
        finite = [x for x in self if math.isfinite(x)]
        return LatencyTotals(
            min(self._low, min(finite, default=math.inf)),
            max(self._high, max(finite, default=-math.inf)),
            self._total + sum(self),
            self._squares + sum(x * x for x in self),
        )

    def set_totals(self, parts: list[LatencyTotals]) -> None:
        self._low = min(p.low for p in parts)
        self._high = max(p.high for p in parts)
        self._total = sum(p.total for p in parts) - sum(self)
        self._squares = sum(p.squares for p in parts) - sum(x * x for x in self)

    def __eq__(self, other):
        # Not the sums: rounding can make them differ for the same latencies.
        if isinstance(other, LatencySampler) and self.totals()[:2] != other.totals()[:2]:
            return False
        return super().__eq__(other)

    __hash__ = None  # type: ignore[assignment]

    @classmethod
    def from_list(
        cls, items: list, capacity: int = DEFAULT_RESERVOIR_SIZE, total_seen: int | None = None
    ) -> Self:
        """As the base class. The totals are those of *items*.

        With a larger *total_seen* the extremes are only those of the sample and
        the sums are scaled up to *total_seen*, so they merge at the right weight.
        """
        sampler = super().from_list(items, capacity, total_seen)
        if sampler.total_seen > len(sampler) and items:
            known = super().from_list(items, len(items)).totals()
            scale = sampler.total_seen / len(items)
            sampler.set_totals(
                [known._replace(total=known.total * scale, squares=known.squares * scale)]
            )
        return sampler


def breakdown_phase_values(b: LatencyBreakdown) -> tuple[float, ...]:
    """The times of *b* in the order of ``LATENCY_PHASES``, NaN for one not measured."""
    values = (
        b.dns,
        b.connect,
        b.tls,
        b.ttfb,
        b.transfer,
        b.dns + b.connect + b.tls + b.ttfb + b.transfer,
    )
    if b.available == LATENCY_PHASES:
        return values
    return tuple(v if p in b.available else math.nan for p, v in zip(LATENCY_PHASES, values))


class BreakdownTotals(NamedTuple):
    """What a :class:`BreakdownSampler` knows about every breakdown offered to it."""

    new_connections: int  # breakdowns whose request opened a connection
    # Smallest and largest time of each phase, in the order of LATENCY_PHASES;
    # inf and -inf for a phase that was never measured.
    lows: list[float]
    highs: list[float]


class BreakdownSampler(ReservoirSampler):
    """A reservoir of :class:`LatencyBreakdown` that knows every connection.

    It works as :class:`LatencySampler` does.
    """

    __slots__ = ("_new", "_lows", "_highs")

    def __init__(self, capacity: int = DEFAULT_RESERVOIR_SIZE, iterable=()):
        self._new = 0
        self._lows = [math.inf] * len(LATENCY_PHASES)
        self._highs = [-math.inf] * len(LATENCY_PHASES)
        super().__init__(capacity, iterable)

    def _drop(self, item: LatencyBreakdown) -> None:
        if not item.is_reused:
            self._new += 1
        lows, highs = self._lows, self._highs
        # NaN compares false, so a phase that was not measured changes nothing.
        for i, value in enumerate(breakdown_phase_values(item)):
            if value < lows[i]:
                lows[i] = value
            if value > highs[i]:
                highs[i] = value

    def totals(self) -> BreakdownTotals:
        """The values that cover every breakdown offered. Takes time as the sample is long."""
        every = BreakdownSampler(0)
        every._new, every._lows, every._highs = self._new, self._lows[:], self._highs[:]
        for item in self:
            every._drop(item)
        return BreakdownTotals(every._new, every._lows, every._highs)

    def set_totals(self, parts: list[BreakdownTotals]) -> None:
        self._new = sum(p.new_connections for p in parts) - sum(not b.is_reused for b in self)
        self._lows = [min(phase) for phase in zip(*(p.lows for p in parts))]
        self._highs = [max(phase) for phase in zip(*(p.highs for p in parts))]

    def __eq__(self, other):
        if isinstance(other, BreakdownSampler) and self.totals() != other.totals():
            return False
        return super().__eq__(other)

    __hash__ = None  # type: ignore[assignment]

    @classmethod
    def from_list(
        cls, items: list, capacity: int = DEFAULT_RESERVOIR_SIZE, total_seen: int | None = None
    ) -> Self:
        """As the base class. With a larger *total_seen* the count is scaled up to it."""
        sampler = super().from_list(items, capacity, total_seen)
        if sampler.total_seen > len(sampler) and items:
            known = super().from_list(items, len(items)).totals()
            new = round(known.new_connections * sampler.total_seen / len(items))
            sampler.set_totals([known._replace(new_connections=new)])
        return sampler


def normalize_timeline(timeline: list) -> list:
    """Rebase a worker's rps_timeline onto a common ``[0, duration)`` axis.

    Workers record timeline entries as ``(time.monotonic(), count)``. The
    monotonic clock has a per-process, host-relative origin, so timestamps from
    different workers are not directly comparable; bucketing them against another
    clock collapses or scatters the merged timeline. Subtracting each worker's
    own earliest timestamp turns its entries into seconds since that worker's
    benchmark start, so all workers can be bucketed on a shared axis.
    """
    if not timeline:
        return []
    origin = min(ts for ts, _ in timeline)
    return [(ts - origin, count) for ts, count in timeline]


def bound_timeline(timeline: list, limit: int = MAX_TIMELINE_ENTRIES) -> list:
    """*timeline* (from 0 on) with at most *limit* entries.

    It gets one entry per connection per second, so a long run of many
    connections would outgrow a distributed result (#696). Above *limit* the
    entries are summed per second, and then per 2, 4, ... seconds until they fit.
    """
    width = 1
    while len(timeline) > limit:
        counts: dict[int, int] = defaultdict(int)
        for ts, count in timeline:
            counts[int(ts // width)] += count
        timeline = [(float(slot * width), count) for slot, count in sorted(counts.items())]
        width *= 2
    return timeline


def _count_second(counts: list[int], now: float, run_start: float) -> None:
    """Count one completed request in its whole second since *run_start*.

    *counts* grows as needed, so idle seconds in the middle are real zeros.
    """
    idx = int(now - run_start)
    if idx < 0:
        idx = 0
    if idx >= len(counts):
        counts.extend([0] * (idx + 1 - len(counts)))
    counts[idx] += 1


def merge_rps_per_second(series: "list[list[int]]") -> list[int]:
    """Sum per-worker ``rps_per_second`` lists element-wise.

    Every worker counts from the same run start, so index *i* is the same wall
    second in all of them and no per-worker rebasing is needed. Lists of
    different lengths are padded with zeros.
    """
    merged: list[int] = []
    for counts in series:
        if len(counts) > len(merged):
            merged.extend([0] * (len(counts) - len(merged)))
        for i, c in enumerate(counts):
            merged[i] += c
    return merged


def rps_slot_duration(configured: "float | None", actual: float) -> float:
    """The duration that sets the length of ``rps_per_second``.

    With ``-d`` it is the configured duration, so requests that finish in the
    drain or grace period after the deadline fold into the last slot instead of
    opening a partial one. A run that stopped early (or ``-n``, with no
    configured duration) uses the actual duration.
    """
    if configured is not None and configured > 0:
        return min(configured, actual) if actual > 0 else configured
    return actual


def fit_rps_per_second(counts: "list[int]", duration: float) -> list[int]:
    """Pad or trim *counts* to ``ceil(duration)`` slots (at least 1).

    Zeros fill idle seconds at the end. A request that completed after the last
    whole second (an in-flight request at the deadline, or clock skew between
    nodes) is folded into the last slot so the total still equals the request
    count. Use :func:`rps_slot_duration` to pick *duration*.
    """
    if not math.isfinite(duration):
        raise ValueError("duration must be finite")
    slots = max(1, math.ceil(duration)) if duration > 0 else 1
    fitted = list(counts[:slots])
    if len(fitted) < slots:
        fitted.extend([0] * (slots - len(fitted)))
    fitted[-1] += sum(counts[slots:])
    return fitted


def merge_reservoirs(
    samplers: list, capacity: int, kind: "type[ReservoirSampler]" = ReservoirSampler
) -> "ReservoirSampler":
    """Merge already-sampled reservoirs proportionally to each source's volume.

    Naively concatenating per-worker samples (the old ``extend`` approach)
    discards ``total_seen`` and over-represents workers whose reservoir filled
    up: each retained item from a full reservoir stands in for many original
    observations, so a low-volume worker's samples drown out a high-volume
    worker's once both are at capacity. This combines the per-source samples
    with each source weighted by its true ``total_seen`` and sets the merged
    ``total_seen`` to the sum of inputs, so merged percentiles reflect the true
    combined distribution and downstream throughput math stays correct.

    The sources need not have the merged *capacity*: the source that kept the
    smallest share of its items sets the share taken from all of them. *kind* is
    the class of the result, which takes over the totals of its sources.
    """
    sources = [
        s
        if isinstance(s, kind)
        else kind.from_list(list(s), max(len(s), 1), getattr(s, "total_seen", None))
        for s in samplers
        if s
    ]
    merged = kind(capacity)
    if not sources:
        return merged
    seen = [max(s.total_seen, len(s)) for s in sources]
    merged.total_seen = sum(seen)
    rate = min(capacity / merged.total_seen, *(len(s) / n for s, n in zip(sources, seen)))
    shares = [min(rate * n, len(s)) for s, n in zip(sources, seen)]
    # Whole samples, the largest remainders first: rounding each share on its own
    # left the merged reservoir a few samples short of full, and a distributed
    # master refused such a result.
    takes = [int(share) for share in shares]
    short = min(round(rate * merged.total_seen), capacity) - sum(takes)
    for i in sorted(range(len(sources)), key=lambda i: takes[i] - shares[i]):
        if short <= 0:
            break
        if takes[i] < len(sources[i]):
            takes[i] += 1
            short -= 1
    for source, take in zip(sources, takes):
        list.extend(merged, source if take == len(source) else random.sample(source, take))
    if len(merged) < merged.total_seen:
        merged.set_totals([s.totals() for s in sources])
    return merged


def step_sample_capacity(steps: int) -> int:
    """Samples per step in a merged result of *steps* steps.

    The steps share ``STEP_SAMPLE_BUDGET``, and each keeps ``STEP_RESERVOIR_SIZE``
    at least. With the cap on step names this bounds the result a distributed
    worker sends, whatever the length of the run (#696).
    """
    return max(STEP_RESERVOIR_SIZE, STEP_SAMPLE_BUDGET // max(steps, 1))


_MAX_STEP_NAMES = 500
#: The step that holds the attempts of every name after those.
_OTHER_STEPS = "[other steps]"

# A coding is a token; one header may list a few. Anything else is the
# target's text, not ours to print, so it is counted as "other" (#501).
_CODING_RE = re.compile(r"[!#$%&'*+.^_`|~0-9a-z-]{1,32}")
_MAX_CODINGS = 4
_MAX_CONTENT_ENCODINGS = 32
_OTHER_ENCODING = "other"


def normalize_content_encoding(raw: str) -> str | None:
    """The coding to count for a ``Content-Encoding`` value, or None for none.

    Empty and ``identity`` mean no encoding. One to four comma-separated
    tokens are kept, lower-cased and joined with ``", "``; any other value is
    reported as ``"other"`` so a server cannot put its own text in the report.
    """
    value = raw.strip().lower()
    if not value or value == "identity":
        return None
    parts = [part.strip() for part in value.split(",")]
    if len(parts) <= _MAX_CODINGS and all(_CODING_RE.fullmatch(part) for part in parts):
        return ", ".join(parts)
    return _OTHER_ENCODING


def count_content_encoding(counts: "dict[str, int]", encoding: str, n: int = 1) -> None:
    """Add *n* to *encoding*, counting under "other" once there are 32 keys."""
    if encoding not in counts and len(counts) >= _MAX_CONTENT_ENCODINGS:
        encoding = _OTHER_ENCODING
    counts[encoding] = counts.get(encoding, 0) + n


class DeclaredLengths:
    """The ``Content-Length`` values that one target declared in one process.

    ``counts`` maps each value to its number of responses, in the order of the
    first response, so its first key is the reference. A master needs the counts
    to compare the responses of its nodes with one reference (#661). It holds at
    most ``MAX_VALUES`` values: a later one still differs from the reference, but
    is not counted on its own.
    """

    __slots__ = ("counts",)

    MAX_VALUES = 1000

    def __init__(self, counts: "dict[int, int] | None" = None):
        self.counts: dict[int, int] = {} if counts is None else counts

    def matches(self, length: int) -> bool:
        """Count one response; return whether it has the length of the first one."""
        counts = self.counts
        if length in counts or len(counts) < self.MAX_VALUES:
            counts[length] = counts.get(length, 0) + 1
        return length == next(iter(counts))


def _length_errors_between_nodes(all_stats: "list[WorkerStats]") -> int:
    """What to add to the nodes' own mismatches to count them against one reference.

    Every node compared its responses with its own first one. The reference of a
    target in the cluster is that of the first node with a response from it. On
    another node, the responses equal to that node's own reference become
    mismatches, and those equal to the cluster's reference stop being any.
    """
    references: dict[tuple[str, str], int] = {}
    extra = 0
    for stats in all_stats:
        for target, lengths in (stats.declared_lengths or {}).items():
            if not lengths.counts:
                continue
            own = next(iter(lengths.counts))
            reference = references.setdefault(target, own)
            extra += lengths.counts[own] - lengths.counts.get(reference, 0)
    return extra


def merge_stats(all_stats: "list[WorkerStats]") -> "WorkerStats":
    """Merge a list of WorkerStats into one aggregated WorkerStats.

    Steps are capped by :meth:`WorkerStats.step_key`, and their samples at
    :func:`step_sample_capacity` per step.
    """
    merged = WorkerStats()
    lat_capacity = merged.latencies.capacity
    bd_capacity = merged.breakdowns.capacity
    step_samplers: dict[str, list] = {}
    for ws in all_stats:
        merged.total_requests += ws.total_requests
        merged.total_bytes += ws.total_bytes
        merged.errors += ws.errors
        merged.content_length_errors += ws.content_length_errors
        merged.redirect_headers_withheld += ws.redirect_headers_withheld
        merged.extract_failures += ws.extract_failures
        merged.template_errors += ws.template_errors
        merged.crashed_workers += ws.crashed_workers
        merged.rps_timeline.extend(normalize_timeline(ws.rps_timeline))
        for k, v in ws.error_types.items():
            merged.error_types[k] += v
        for k, v in ws.status_codes.items():
            merged.status_codes[k] += v
        for k, v in ws.http_versions.items():
            merged.http_versions[k] += v
        for k, v in ws.content_encodings.items():
            count_content_encoding(merged.content_encodings, k, v)
        merged.encoding_unknown_responses += ws.encoding_unknown_responses
        merged.total_wire_bytes += ws.total_wire_bytes
        merged.wire_bytes_responses += ws.wire_bytes_responses
        for k, count in ws.step_requests.items():
            merged.step_requests[merged.step_key(k)] += count
        for k, v in ws.step_latencies.items():
            step_samplers.setdefault(merged.step_key(k), []).append(v)
        for k, count in ws.step_errors.items():
            merged.step_errors[merged.step_key(k)] += count
    merged.content_length_errors += _length_errors_between_nodes(all_stats)
    merged.rps_timeline = bound_timeline(merged.rps_timeline)
    merged.rps_per_second = merge_rps_per_second([ws.rps_per_second for ws in all_stats])
    # Nodes send in parallel, so the cluster's send span is the longest of them.
    # A node that sent requests but reports no span leaves the cluster's unknown,
    # never understated. A node without a request has nothing to report.
    spans = [ws.rate_span for ws in all_stats if ws.total_requests]
    if spans and all(sp is not None for sp in spans):
        merged.rate_span = max(sp for sp in spans if sp is not None)
    merged.latencies = merge_reservoirs(
        [ws.latencies for ws in all_stats], lat_capacity, LatencySampler
    )
    merged.breakdowns = merge_reservoirs(
        [ws.breakdowns for ws in all_stats], bd_capacity, BreakdownSampler
    )
    step_capacity = step_sample_capacity(len(step_samplers))
    for k, samplers in step_samplers.items():
        merged.step_latencies[k] = merge_reservoirs(samplers, step_capacity, LatencySampler)
    ws_parts = [s.ws for s in all_stats if s.ws is not None]
    if ws_parts:
        merged.ws = merge_ws_stats(ws_parts)
    return merged


class CappedErrorDict(defaultdict):
    """A ``defaultdict(int)`` that stops accepting new keys after a limit.

    Once *max_keys* distinct keys exist, any new key is silently redirected
    to a catch-all ``"[other errors]"`` bucket so memory stays bounded.

    Usage::

        d = CappedErrorDict(max_keys=1000)
        d[some_error_string] += 1   # works normally until limit hit
    """

    _OVERFLOW_KEY = "[other errors]"

    def __init__(self, max_keys: int = DEFAULT_MAX_ERROR_TYPES):
        super().__init__(int)
        self.max_keys = max_keys

    def __getitem__(self, key):
        # If the key already exists, return it directly (fast path).
        if key in self:
            return super().__getitem__(key)
        # Key is new — check capacity.
        if len(self) >= self.max_keys and key != self._OVERFLOW_KEY:
            # Redirect reads of unknown keys to the overflow bucket.
            return super().__getitem__(self._OVERFLOW_KEY) if self._OVERFLOW_KEY in self else 0
        # Under capacity — create a new entry via defaultdict machinery.
        return super().__getitem__(key)

    def __setitem__(self, key, value):
        # If the key already exists, update it.
        if key in self:
            super().__setitem__(key, value)
            return
        # Key is new — check capacity.
        if len(self) >= self.max_keys and key != self._OVERFLOW_KEY:
            # Redirect writes to the overflow bucket.
            super().__setitem__(self._OVERFLOW_KEY, value)
        else:
            super().__setitem__(key, value)


class ActiveUsers:
    """Thread-safe (single-threaded asyncio) counter for active virtual users."""

    __slots__ = ("count",)

    def __init__(self) -> None:
        self.count: int = 0


class RequestCounter:
    """Shared mutable counter for request-count mode."""

    __slots__ = ("remaining",)

    def __init__(self, total: int) -> None:
        self.remaining: int = total


@dataclass
class WsStats:
    """WebSocket-specific counters, carried alongside :class:`WorkerStats`.

    Handshake and round-trip latencies are kept apart even though one of them
    also lands in ``WorkerStats.latencies``: a run that connects quickly and
    replies slowly, and one that does the reverse, must not look the same.
    """

    connections_opened: int = 0
    connections_failed: int = 0
    connections_dropped: int = 0
    #: Handshakes still without an answer when the run ended. Neither opened nor failed.
    connections_unfinished: int = 0
    reconnects: int = 0
    peak_concurrent: int = 0
    messages_sent: int = 0
    messages_received: int = 0
    bytes_sent: int = 0
    bytes_received: int = 0
    reply_timeouts: int = 0
    unexpected_replies: int = 0
    close_frames_sent: int = 0
    #: Close frames the peer never answered. A server that does not read its
    #: sockets shows up here rather than as a silent zero.
    close_unacked: int = 0
    close_codes: dict[str, int] = field(default_factory=dict)
    handshake_latencies: ReservoirSampler = field(
        default_factory=lambda: LatencySampler(DEFAULT_RESERVOIR_SIZE)
    )
    rtt_latencies: ReservoirSampler = field(
        default_factory=lambda: LatencySampler(DEFAULT_RESERVOIR_SIZE)
    )
    #: "rtt" or "handshake" -- which of the two ``WorkerStats.latencies`` holds.
    latency_metric: str = "handshake"
    #: "messages" or "connections" -- what ``total_requests`` counts.
    primary_metric: str = "connections"

    def record_close(self, code: "int | None") -> None:
        """Record one close code, ignoring a socket that reported none.

        Exactly one of the two coroutines that can see a peer's CLOSE frame
        records it -- whichever reads it first -- so a code of None means the
        other one already did, not that the close was anonymous. Sockets whose
        close went unanswered are counted by ``close_unacked`` instead.
        """
        if code is None:
            return
        key = str(code)
        self.close_codes[key] = self.close_codes.get(key, 0) + 1


def merge_ws_stats(all_stats: "list[WsStats]") -> "WsStats":
    """Merge per-socket WebSocket counters into one."""
    merged = WsStats()
    if not all_stats:
        return merged
    for s in all_stats:
        merged.connections_opened += s.connections_opened
        merged.connections_failed += s.connections_failed
        merged.connections_dropped += s.connections_dropped
        merged.connections_unfinished += s.connections_unfinished
        merged.reconnects += s.reconnects
        merged.messages_sent += s.messages_sent
        merged.messages_received += s.messages_received
        merged.bytes_sent += s.bytes_sent
        merged.bytes_received += s.bytes_received
        merged.reply_timeouts += s.reply_timeouts
        merged.unexpected_replies += s.unexpected_replies
        merged.close_frames_sent += s.close_frames_sent
        merged.close_unacked += s.close_unacked
        for code, count in s.close_codes.items():
            merged.close_codes[code] = merged.close_codes.get(code, 0) + count
    # Peak concurrency is a maximum, not a sum: every socket sees the same
    # shared counter, so adding them would multiply the peak by the fleet size.
    merged.peak_concurrent = max(s.peak_concurrent for s in all_stats)
    merged.handshake_latencies = _merge_ws_reservoir([s.handshake_latencies for s in all_stats])
    merged.rtt_latencies = _merge_ws_reservoir([s.rtt_latencies for s in all_stats])
    merged.latency_metric = all_stats[0].latency_metric
    merged.primary_metric = all_stats[0].primary_metric
    return merged


def _merge_ws_reservoir(samplers: list) -> "ReservoirSampler":
    return merge_reservoirs(samplers, DEFAULT_RESERVOIR_SIZE, LatencySampler)


@dataclass
class WorkerStats:
    """Aggregated statistics collected by a single worker."""

    total_requests: int = 0
    total_bytes: int = 0
    errors: int = 0
    error_types: CappedErrorDict = field(
        default_factory=lambda: CappedErrorDict(DEFAULT_MAX_ERROR_TYPES)
    )
    status_codes: dict[int, int] = field(default_factory=lambda: defaultdict(int))
    # Negotiated protocol per response ("1.1", "2", ...). With --http2 against a
    # server that only offers h1, this is what makes the fallback visible rather
    # than silently counted as HTTP/2.
    http_versions: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    # Response Content-Encoding per response ("gzip", "br", ...). The HTTP client
    # decodes the body before it is counted, so ``total_bytes`` is the decoded
    # size; this is what lets the report say so instead of presenting a
    # compression ratio as network throughput (#450).
    content_encodings: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    # Compressed body bytes (headers excluded), summed from each response's
    # Content-Length. The client decodes before ``total_bytes`` is counted, and
    # aiohttp exposes no raw length for a decoded body, so a chunked response has
    # no wire length at all: ``wire_bytes_responses`` says how many responses the
    # sum covers, and the report prints the coverage rather than implying it is
    # every request (#450).
    total_wire_bytes: int = 0
    wire_bytes_responses: int = 0
    # Responses from a distributed worker that predates these fields: its
    # encoding is unknown, which is not the same as "uncompressed", so the
    # report says so instead of showing an empty ``content_encodings``.
    encoding_unknown_responses: int = 0
    latencies: ReservoirSampler = field(
        default_factory=lambda: LatencySampler(DEFAULT_RESERVOIR_SIZE)
    )
    # One entry per worker interval, stamped at the interval's start. An interval
    # closes at the first completion >= 1s after it opened, so it can span many
    # seconds. Kept for compatibility; see rps_per_second. Summed per second once
    # a merged run has more than MAX_TIMELINE_ENTRIES.
    rps_timeline: list[tuple[float, int]] = field(default_factory=list)
    # Completed requests per whole second since the run start (index = second).
    # Counted at completion time, so idle seconds are real zeros. Merged by
    # element-wise sum and fitted to ceil(duration) when the run is finalised.
    rps_per_second: list[int] = field(default_factory=list)
    content_length_errors: int = 0
    # With --verify-length, the lengths each (method, URL or step path) declared.
    # Set on the result of a whole process, for a master; None when not recorded.
    declared_lengths: "dict[tuple[str, str], DeclaredLengths] | None" = None
    # Redirects that left the origin of the request, so the caller's headers,
    # cookie or credential were not sent there (#536).
    redirect_headers_withheld: int = 0
    # Scenario correlation counters: extraction rules that produced no value,
    # and ${var} placeholders that referenced an unbound variable.
    extract_failures: int = 0
    template_errors: int = 0
    # Connections or virtual users that died of an unexpected exception. Set by the
    # runner when it reaps its workers, summed over nodes by a distributed master.
    crashed_workers: int = 0
    #: Seconds the rate limiter spent releasing this node's requests (first slot
    #: to the last slot plus one interval); None when not measured, as on a
    #: node too old to report it. ``-n`` rate runs are judged over it.
    rate_span: "float | None" = None
    # How often the limiter of this process made a request wait. None without a
    # limiter, and in the merged stats of a distributed run.
    rate_limit_waits: "int | None" = None
    # A LatencySampler per step, so that neither a long run nor its distributed
    # result grows with the number of steps (#696).
    step_latencies: dict[str, list[float]] = field(
        default_factory=lambda: defaultdict(lambda: LatencySampler(STEP_RESERVOIR_SIZE))
    )
    # Errors attributed to a named scenario step, so the per-step table can show
    # which step is failing rather than only which is slow.
    step_errors: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    # Attempts per step, whether or not they produced a latency sample. A step
    # that fails before a response (WebSocket handshake, header injection,
    # template error) has errors but no sample, so neither samples nor errors
    # can stand in for the attempt count that rates are taken over.
    step_requests: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    # The names that have a row of their own; see step_key.
    _step_names: set[str] = field(default_factory=set, repr=False, compare=False)
    breakdowns: ReservoirSampler = field(
        default_factory=lambda: BreakdownSampler(DEFAULT_RESERVOIR_SIZE)
    )
    # Latencies since the last streaming-export tick. None (the default) means
    # nobody is streaming, and the hot path skips the append entirely.
    window_latencies: "list[float] | None" = None
    # WebSocket counters, present only on a ws:// run. Kept as a sidecar rather
    # than folded into the fields above so the HTTP hot path pays nothing and
    # every downstream consumer (JSON, HTML, compare, exporters) reaches WS
    # metrics through the same WorkerStats it already handles.
    ws: "WsStats | None" = None

    def step_key(self, name: str) -> str:
        """The key of step *name* in every ``step_*`` map.

        The first ``_MAX_STEP_NAMES`` names keep their own, and all later ones
        share ``[other steps]``, so dynamic names cannot grow the maps without
        bound. One decision for all maps: a map of its own size each would file
        the request and the error of one attempt under two names (#674).
        """
        if name not in self._step_names and name != _OTHER_STEPS:
            if len(self._step_names) >= _MAX_STEP_NAMES:
                return _OTHER_STEPS
            self._step_names.add(name)
        return name

    def record_latency(self, latency: float) -> None:
        """Add one latency to the run and, when a streaming export runs, to its interval."""
        self.latencies.append(latency)
        if self.window_latencies is not None:
            self.window_latencies.append(latency)


@dataclass
class BenchmarkConfig:
    """Full configuration for a benchmark run."""

    url: str
    connections: int = DEFAULT_CONNECTIONS
    duration: float | None = DEFAULT_DURATION
    num_requests: int | None = None  # ab-style -n mode
    threads: int = DEFAULT_THREADS  # no effect; kept for wrk-style command lines
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None
    timeout_sec: float = DEFAULT_TIMEOUT
    keepalive: bool = True
    basic_auth: str | None = None  # "user:pass"
    cookies: list[str] = field(default_factory=list)  # ["name=value", ...]
    # Honor Set-Cookie per virtual user (jar per VU). False installs a
    # DummyCookieJar so only the static `cookies` header is ever sent.
    session_cookies: bool = True
    # Use the HTTP/2-capable backend (optional `pywrkr[http2]` extra).
    http2: bool = False
    # Follow 3xx responses instead of measuring them. Off by default, as in
    # wrk and ab: a redirect chain measured as one request hides both the hop
    # count and where the bytes actually came from.
    follow_redirects: bool = False
    # Master-side gate: report a run in which some workers never returned
    # results as a success. Off by default -- a 4-node run where 3 nodes failed
    # is a quarter of the intended load, not a pass.
    allow_partial: bool = False
    verify_content_length: bool = False
    verbosity: int = 0
    csv_output: str | None = None  # file path for CSV percentile output
    html_output: bool = False
    json_output: str | None = None  # file path for JSON output
    # User simulation mode
    users: int | None = None  # number of virtual users
    ramp_up: float = 0.0  # seconds to ramp up all users
    think_time: float = 0.0  # mean think time between requests per user (seconds)
    # jitter factor (0-1): actual = think * uniform(1-jitter, 1+jitter)
    think_time_jitter: float = DEFAULT_THINK_TIME_JITTER
    random_param: bool = False  # append random _cb=<uuid> query param per request (cache-buster)
    live_dashboard: bool = False  # show live TUI dashboard (requires rich)
    # Rate limiting mode
    rate: float | None = None  # target requests per second (None = unlimited)
    #: Percentage of ``rate`` the run must achieve, or it fails (exit 1). None
    #: reports a shortfall without failing; the console warning is unconditional.
    fail_on_rate: float | None = None
    rate_ramp: float | None = (
        None  # ramp rate target: linearly increase from rate to rate_ramp over duration
    )
    # Traffic profile (advanced traffic shaping)
    traffic_profile: TrafficProfile | None = None
    #: Nodes whose absolute traffic-profile levels add up to the cluster rate;
    #: set by a distributed master on its report config, 1 for a single run.
    rate_nodes: int = 1
    #: Index and count of the nodes that share the rate schedule; set by a
    #: distributed master on each node's config, (0, 1) for a single run.
    rate_shard: tuple[int, int] = (0, 1)
    # Scenario mode
    scenario: "Scenario | None" = None
    # Latency breakdown mode
    latency_breakdown: bool = False
    # Gatling-style HTML report
    html_report: str | None = None  # file path for interactive HTML report
    # Autofind mode: suppress output when used as a sub-step
    _quiet: bool = False
    ssl_config: SSLConfig = field(default_factory=SSLConfig._benchmark_default)
    # Observability export
    tags: dict[str, str] = field(default_factory=dict)
    otel_endpoint: str | None = None
    prom_remote_write: str | None = None
    # Seconds between streaming metric exports; None exports only at the end.
    export_interval: float | None = None
    # SLO thresholds
    thresholds: "list[Threshold]" = field(default_factory=list)
    # Baseline regression gate: compare this run against previous results and
    # fail on the given deltas.
    baseline: str | None = None  # path or glob to baseline --json file(s)
    save_baseline: str | None = None  # write this run's results here
    fail_on: "list[FailOn]" = field(default_factory=list)
    strict_config: bool = False  # treat a config mismatch as an error, not a warning
    compare_format: str = "table"
    # WebSocket mode settings; None for an ordinary HTTP run.
    websocket: "WebSocketConfig | None" = None
    # Read the response body. False releases the connection instead, which is
    # opt-in because it changes what is measured -- see needs_body() and the
    # docs/load-modes.md. A step that inspects the body reads it regardless.
    read_body: bool = True
    #: Maximum decoded bytes per HTTP response body read.
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES


@dataclass
class WebSocketConfig:
    """Everything that only applies to a ``ws://``/``wss://`` run."""

    #: Payloads to send, cycled in order. Empty means "connect and listen",
    #: which is the shape of a fan-out or connection-capacity test.
    messages: list[str] = field(default_factory=list)
    #: Seconds between sends on one socket. 0 sends as fast as the socket takes.
    message_interval: float = DEFAULT_WS_MESSAGE_INTERVAL
    #: Wait for a reply to each message and measure the round trip. Without
    #: this the latency metric is the handshake, not the message.
    expect_reply: bool = False
    reply_timeout: float = DEFAULT_TIMEOUT
    subprotocols: list[str] = field(default_factory=list)
    #: aiohttp heartbeat: seconds between client pings. None disables them.
    ping_interval: float | None = None
    max_message_size: int = DEFAULT_WS_MAX_MESSAGE_SIZE
    close_timeout: float = DEFAULT_WS_CLOSE_TIMEOUT
    #: Reopen a socket the server closed, instead of leaving the slot empty.
    reconnect: bool = False
    reconnect_delay: float = DEFAULT_WS_RECONNECT_DELAY


@dataclass
class Threshold:
    """An SLO threshold expression (e.g. 'p95 < 300ms')."""

    metric: str  # e.g. "p95"
    operator: str  # e.g. "<"
    value: float  # in seconds for latency, percent for error_rate, raw for rps
    raw_expr: str  # original string for display
    #: Scenario step this applies to, from ``step:<name> <metric> ...``. None is
    #: the aggregate across every request, which for a scenario is a blend of
    #: all its steps.
    step: "str | None" = None


@dataclass
class AutofindConfig:
    """Configuration for auto-ramping / step load mode."""

    url: str
    max_error_rate: float = DEFAULT_AUTOFIND_MAX_ERROR_RATE  # percent
    max_p95: float = DEFAULT_AUTOFIND_MAX_P95  # seconds
    step_duration: float = DEFAULT_AUTOFIND_STEP_DURATION
    start_users: int = DEFAULT_AUTOFIND_START_USERS
    max_users: int = DEFAULT_AUTOFIND_MAX_USERS
    step_multiplier: float = DEFAULT_AUTOFIND_STEP_MULTIPLIER
    think_time: float = 1.0
    think_time_jitter: float = DEFAULT_THINK_TIME_JITTER
    random_param: bool = False
    timeout_sec: float = DEFAULT_TIMEOUT
    keepalive: bool = True
    ssl_config: SSLConfig = field(default_factory=SSLConfig)
    json_output: str | None = None
    #: Connection-pool size offered to each step. The pool a step actually gets
    #: is ``max(step_users, connections)``: a pool smaller than the offered load
    #: makes virtual users queue on the client, and that wait lands in the
    #: recorded latency, so the p95 that ends the ramp describes the load
    #: generator rather than the server autofind is supposed to be sizing.
    connections: int = DEFAULT_CONNECTIONS
    # Observability settings, carried through to each step's benchmark config.
    # Without these an autofind session exported nothing at all, which is the
    # run you most want to watch live.
    tags: dict[str, str] = field(default_factory=dict)
    otel_endpoint: str | None = None
    prom_remote_write: str | None = None
    export_interval: float | None = None
    #: 0 to 4, for the requests of every step. See ``BenchmarkConfig.verbosity``.
    verbosity: int = 0
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES


def error_percentage(errors: int, total: int) -> float:
    """*errors* of *total* in percent, 0.0 for no requests.

    Multiplied first: ``7 / 25 * 100`` is 28.000000000000004, which is above a
    limit of 28.
    """
    return errors * 100 / total if total else 0.0


@dataclass
class StepResult:
    """Result of a single autofind step."""

    users: int
    rps: float
    p50: float
    p95: float
    p99: float
    error_rate: float
    total_requests: int
    total_errors: int
    passed: bool
    #: Whether this step produced any latency samples. False means its p50/p95/
    #: p99 are placeholders, not measurements, so the step cannot be judged
    #: sustainable however small those numbers look.
    measured: bool = True
    latency_samples: int = 0
    #: Failed metrics exports of this step's sub-run (``{"exporter", "endpoint",
    #: "error"}``, endpoint redacted). Last field so positional construction of
    #: ``StepResult`` keeps working.
    export_errors: list[dict[str, str]] = field(default_factory=list)
    #: A signal cut this step short. Its numbers are partial, so it is kept in the
    #: table but never counts towards the verdict. Last field for the same reason.
    interrupted: bool = False
    #: Requests without an answer when the step ended, although they had more than
    #: ``max_p95`` seconds for it. Not in ``total_requests`` or ``total_errors``;
    #: the time they waited is in the percentiles.
    cut_off: int = 0
    #: The target seems to have stopped answering during the step, wholly or in
    #: part, so the step fails even if its other numbers are within the limits.
    stalled: bool = False


@dataclass
class ScenarioStep:
    """A single step in a scripted scenario."""

    path: str
    method: str = "GET"
    body: str | dict | list | None = None
    headers: dict[str, str] = field(default_factory=dict)
    assert_status: int | None = None
    assert_body_contains: str | None = None
    think_time: float | None = None  # per-step override
    name: str | None = None
    # Correlation: variable name -> compiled extraction rule, applied to this
    # step's response so later steps can reference it as ${name}.
    extract: dict[str, Extractor] = field(default_factory=dict)
    # Every assertion on this step, compiled. Built from the two legacy fields
    # above when not supplied, so a hand-constructed
    # ``ScenarioStep(path=..., assert_status=200)`` still asserts.
    assertions: "StepAssertions" = None  # type: ignore[assignment]
    # -- WebSocket step (``ws:`` in the scenario file) --------------------
    # A ws:// or wss:// URL turns this into a WebSocket step: open a socket,
    # optionally send `send`, optionally wait for a message matching
    # `expect_message_contains`, and hold it open for `hold` seconds. `path`
    # carries the same value so every existing consumer (naming, per-step
    # stats, template validation) keeps working unchanged.
    ws: str | None = None
    send: str | None = None
    expect_message_contains: str | None = None
    hold: float = 0.0

    @property
    def is_websocket(self) -> bool:
        return self.ws is not None

    def __post_init__(self) -> None:
        if self.assertions is None:
            from pywrkr.assertions import StepAssertions

            self.assertions = StepAssertions(
                status=self.assert_status, body_contains=self.assert_body_contains
            )


@dataclass
class Scenario:
    """A scripted multi-step scenario."""

    name: str = "Unnamed Scenario"
    base_url: str | None = None  # optional base URL for scenario steps
    think_time: float | None = None  # None: use --think-time
    steps: list[ScenarioStep] = field(default_factory=list)
    # What to do when an extract rule yields nothing: "abort_iteration" (default)
    # or "continue".
    on_extract_failure: str = ON_EXTRACT_FAILURE_CHOICES[0]
    # What to do when a ${var} references an unbound variable:
    # "abort_iteration" (default) or "keep_literal".
    on_template_error: str = ON_TEMPLATE_ERROR_CHOICES[0]
    # Cookie lifetime within a VU: "persistent" (default) keeps the jar across
    # iterations, "fresh_per_iteration" empties it so each iteration looks like a
    # brand-new visitor.
    session: str = SESSION_CHOICES[0]
    # Named data sets feeding ${name.field}; each user draws one row per set per
    # iteration.
    data: "dict[str, Feeder]" = field(default_factory=dict)


def parse_extract_spec(raw: object, where: str) -> dict[str, Extractor]:
    """Validate and compile a raw ``extract`` mapping from a scenario file.

    Compiling here means a bad regex or an unsupported JSONPath is reported as
    a scenario-file error before the benchmark starts, instead of failing once
    per request mid-run.

    Args:
        raw: The value of the step's ``extract`` key (``None`` if absent).
        where: Human-readable location prefix for error messages, e.g. ``"Step 3"``.

    Raises:
        ValueError: The mapping, a variable name, or an expression is invalid.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where} 'extract' must be an object, got {type(raw).__name__}")

    extractors: dict[str, Extractor] = {}
    for var_name, spec in raw.items():
        if not is_valid_var_name(var_name):
            raise ValueError(
                f"{where} 'extract' variable name {var_name!r} is not a valid ${{name}} "
                f"identifier (letters, digits and underscore; must not start with a digit)"
            )
        if not isinstance(spec, dict):
            raise ValueError(
                f"{where} extract {var_name!r} must be an object like "
                f'{{"json": "$.token"}}, got {type(spec).__name__}'
            )
        unknown = [k for k in spec if k not in EXTRACT_SOURCES]
        if unknown:
            raise ValueError(
                f"{where} extract {var_name!r} has unknown key(s) {', '.join(map(repr, unknown))}; "
                f"expected one of {', '.join(EXTRACT_SOURCES)}"
            )
        sources = [k for k in EXTRACT_SOURCES if k in spec]
        if len(sources) != 1:
            raise ValueError(
                f"{where} extract {var_name!r} must specify exactly one of "
                f"{', '.join(EXTRACT_SOURCES)}, got {len(sources)}"
            )
        try:
            extractors[var_name] = compile_extractor(var_name, sources[0], spec[sources[0]])
        except ValueError as exc:
            raise ValueError(f"{where} extract {var_name!r}: {exc}") from None
    return extractors


def _parse_choice(data: dict, key: str, choices: tuple[str, ...]) -> str:
    """Read an enum-like scenario option, defaulting to ``choices[0]``."""
    value = data.get(key, choices[0])
    if value not in choices:
        raise ValueError(f"Scenario {key!r} must be one of {', '.join(choices)}, got {value!r}")
    return value


def parse_data_spec(
    raw: object, base_dir: str, *, skip_data: frozenset[str] = frozenset()
) -> "dict[str, Feeder]":
    """Load the scenario's ``data`` block into feeders.

    Each entry names a data set and gives its ``file`` plus an optional
    ``strategy``. Relative paths resolve against the scenario file's own
    directory, so a scenario and its CSV can be moved together.

    Raises:
        ValueError: The block, an entry, or a data file is malformed. Files are
            read here so a missing or broken one is a startup error.
    """
    from pywrkr.feeders import FEEDER_STRATEGIES, load_feeder

    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Scenario 'data' must be an object, got {type(raw).__name__}")

    feeders: dict[str, Feeder] = {}
    for name, spec in raw.items():
        if name in skip_data:
            continue
        if not isinstance(spec, dict):
            raise ValueError(
                f"Scenario data {name!r} must be an object like "
                f'{{"file": "users.csv", "strategy": "unique"}}, got {type(spec).__name__}'
            )
        unknown = [k for k in spec if k not in ("file", "strategy")]
        if unknown:
            raise ValueError(
                f"Scenario data {name!r} has unknown key(s) {', '.join(map(repr, unknown))}; "
                f"expected 'file' and optional 'strategy'"
            )
        file_path = spec.get("file")
        if not isinstance(file_path, str) or not file_path.strip():
            raise ValueError(f"Scenario data {name!r} needs a 'file' path")
        strategy = spec.get("strategy", FEEDER_STRATEGIES[0])
        if not isinstance(strategy, str):
            raise ValueError(
                f"Scenario data {name!r} 'strategy' must be a string, got {type(strategy).__name__}"
            )
        if not os.path.isabs(file_path):
            file_path = os.path.join(base_dir, file_path)
        feeders[name] = load_feeder(name, file_path, strategy)
    return feeders


def _validate_step_templates(
    steps: "list[ScenarioStep]",
    feeders: "dict[str, Feeder]",
    strict_datasets: bool = True,
) -> None:
    """Check every placeholder in the scenario before the run starts.

    Function calls and ``${dataset.field}`` references can be verified without
    sending a request, so a typo becomes a startup error naming the step instead
    of a template failure repeated once per iteration. Plain ``${var}``
    references are left alone — those are bound by ``extract`` at runtime.

    *strict_datasets* is False while the scenario file is loading, because
    ``--data`` may still supply a set the file does not declare; the full check
    runs again from :func:`validate_scenario_templates` once the CLI has merged.

    Raises:
        ValueError: A placeholder names an unknown function, a field the data
            file does not have, or (when *strict_datasets*) an undeclared data
            set.
    """
    from pywrkr.templating import iter_placeholders, validate_function_call

    def check(text: str, where: str) -> None:
        for match in iter_placeholders(text):
            func = match.group("func")
            if func is not None:
                try:
                    validate_function_call(func, match.group("args"))
                except ValueError as exc:
                    raise ValueError(f"{where}: {exc}") from None
                continue
            dataset = match.group("dataset")
            if dataset is None:
                continue
            field_name = match.group("field")
            feeder = feeders.get(dataset)
            if feeder is None:
                if not strict_datasets:
                    continue
                declared = ", ".join(sorted(feeders)) or "none"
                raise ValueError(
                    f"{where}: ${{{dataset}.{field_name}}} references data set {dataset!r}, "
                    f"which is not declared by the scenario's 'data' block or --data "
                    f"(declared: {declared})"
                )
            # A worker's slice of a small consuming set can be empty: no columns to check.
            if feeder.rows and field_name not in feeder.fields:
                raise ValueError(
                    f"{where}: data set {dataset!r} has no field {field_name!r} "
                    f"(available: {', '.join(feeder.fields)})"
                )

    def walk(value: object, where: str) -> None:
        if isinstance(value, str):
            check(value, where)
        elif isinstance(value, dict):
            for key, item in value.items():
                if isinstance(key, str):
                    check(key, where)
                walk(item, where)
        elif isinstance(value, list):
            for item in value:
                walk(item, where)

    for i, step in enumerate(steps, 1):
        where = step.name or default_step_name(step.method, step.path, i)
        if not where.startswith(f"Step {i}: "):  # the default name has the number
            where = f"Step {i} ({where})"
        check(step.path, where)
        for header_name, header_value in step.headers.items():
            if not isinstance(header_name, str) or not isinstance(header_value, str):
                raise ValueError(f"{where}: 'headers' names and values must be strings")
            # Text with a placeholder is only known once rendered.
            check_header(
                "x" if "${" in header_name else header_name,
                "" if "${" in header_value else header_value,
                f"{where}: 'headers'",
            )
            check(header_name, where)
            check(header_value, where)
        walk(step.body, where)
        walk(step.send, where)


def validate_scenario_templates(
    scenario: "Scenario", *, strict_datasets: "bool | None" = None
) -> None:
    """Re-check a scenario's placeholders once its data sets are final.

    Call after merging ``--data`` into a loaded scenario: only then is it known
    whether a ``${dataset.field}`` reference is genuinely undeclared. With
    ``on_template_error: keep_literal`` an undeclared set is allowed, because
    the text is then sent as written. *strict_datasets* overrides that choice:
    a file that is being loaded passes False, because ``--data`` may still supply
    a set that it does not declare.

    Raises:
        ValueError: A placeholder names an unknown function, an undeclared data
            set, or a field its data file does not have.
    """
    strict = strict_datasets
    if strict is None:
        strict = scenario.on_template_error != "keep_literal"
    _validate_step_templates(scenario.steps, scenario.data, strict_datasets=strict)


_SCENARIO_KEYS = (
    *("name", "description", "base_url", "think_time", "steps", "data"),
    *("on_extract_failure", "on_template_error", "session"),
)
_STEP_KEYS = (
    *("name", "description", "path", "method", "headers", "body", "think_time", "extract"),
    *("assert_status", "assert_body_contains", "assert_body_regex", "assert_json"),
    *("assert_header", "assert_max_latency", "ws", "send", "expect_message_contains", "hold"),
)
#: A key that starts like this is a note or a YAML anchor, and never a setting.
_NOTE_PREFIXES = ("_", "$", "#", "//", "x-")


def _check_known_keys(data: dict, known: tuple[str, ...], where: str) -> None:
    """Refuse a key that nothing reads: a misspelled assertion would never be checked.

    Raises:
        ValueError: *data* has a key that is not in *known* and is not a note.
    """
    for key in data:
        if key in known or (isinstance(key, str) and key.startswith(_NOTE_PREFIXES)):
            continue
        message = f"{where} has unknown key {key!r}"
        if key in _STEP_KEYS:
            raise ValueError(f"{message}; it belongs in a step")
        if key in _SCENARIO_KEYS:
            raise ValueError(f"{message}; it belongs at the top level of the scenario")
        close = difflib.get_close_matches(str(key).lower(), known, n=1, cutoff=0.7)
        if close:
            raise ValueError(f"{message}, did you mean {close[0]!r}?")
        raise ValueError(
            f"{message}; expected one of {', '.join(known)}. Start the key of a note with '_'"
        )


def _normalize_ws_step(step_data: dict, index: int) -> dict:
    """Validate a ``ws:`` step and give it a ``path`` so the rest of the
    pipeline (naming, per-step stats, ``${var}`` validation) is unchanged.

    HTTP-only keys are rejected rather than ignored: a ``method: POST`` on a
    WebSocket step that quietly did nothing would be worse than an error.
    """
    ws_url = step_data["ws"]
    if not isinstance(ws_url, str):
        raise ValueError(
            f"Scenario step {index} 'ws' must be a string, got {type(ws_url).__name__}"
        )
    if "path" in step_data and step_data["path"] != ws_url:
        raise ValueError(f"Scenario step {index} cannot set both 'ws' and a different 'path'")

    for key in ("method", "body", "assert_status", "assert_body_contains"):
        if key in step_data:
            raise ValueError(
                f"Scenario step {index} sets '{key}', which describes an HTTP request and "
                "does not apply to a 'ws' step"
            )
    # A null value asserts nothing on any step, so only a real rule is refused.
    for key in ("assert_body_regex", "assert_json", "assert_header", "assert_max_latency"):
        if step_data.get(key) is not None:
            raise ValueError(
                f"Scenario step {index} sets '{key}', which is not evaluated on a 'ws' step; "
                "use 'expect_message_contains' to check the reply"
            )

    send = step_data.get("send")
    if send is not None and not isinstance(send, str):
        raise ValueError(
            f"Scenario step {index} 'send' must be a string, got {type(send).__name__}"
        )

    expect = step_data.get("expect_message_contains")
    if expect is not None and not isinstance(expect, str):
        raise ValueError(
            f"Scenario step {index} 'expect_message_contains' must be a string, "
            f"got {type(expect).__name__}"
        )
    if expect is not None and send is None:
        raise ValueError(
            f"Scenario step {index} sets 'expect_message_contains' without 'send'; there "
            "is nothing to expect a reply to. Use 'hold' to listen to server-pushed messages "
            "instead"
        )

    hold = step_data.get("hold")
    # Numeric zero disables the hold. All other durations use the same
    # finite, positive bounds as assert_max_latency.
    if hold is not None and (isinstance(hold, bool) or hold != 0):
        from pywrkr.assertions import parse_duration

        hold = parse_duration(hold, f"Scenario step {index} 'hold'")

    normalized = dict(step_data)
    normalized["path"] = ws_url
    normalized["hold"] = hold
    return normalized


class ScenarioParseError(ValueError):
    """The file could not be decoded as a scenario object."""


def _safe_yaml(yaml: Any, content: str) -> object:
    """``yaml.safe_load``, but a value that does not fit its tag is a YAMLError with a position.

    PyYAML leaves some of them to the lookup that fails: ``!!bool abc`` is a
    KeyError, ``!!int ""`` an IndexError, ``!!timestamp abc`` an AttributeError.
    """

    class _Loader(yaml.SafeLoader):
        def construct_object(self, node: Any, deep: bool = False) -> Any:
            try:
                return super().construct_object(node, deep)
            except (KeyError, IndexError, AttributeError):
                kind = node.tag.removeprefix("tag:yaml.org,2002:")
                raise yaml.constructor.ConstructorError(
                    None, None, f"the value is not a valid {kind}", node.start_mark
                ) from None

    loader = _Loader(content)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _parse_scenario_content(content: str, ext: str) -> object:
    """Respect explicit formats and try JSON before YAML for other extensions."""
    json_failure = ""
    if ext not in (".yaml", ".yml"):
        try:
            return json.loads(content)
        except json.JSONDecodeError as exc:
            if ext == ".json":
                raise
            json_failure = f"JSON: {exc}. "

    try:
        import yaml
    except ImportError:
        hint = (
            "pyyaml is required for YAML scenario files. Install with: pip install 'pywrkr[yaml]'"
        )
        if json_failure:
            raise ScenarioParseError(json_failure + hint) from None
        raise ImportError(hint) from None

    try:
        return _safe_yaml(yaml, content)
    except yaml.YAMLError as exc:
        # PyYAML's full message can include several lines of scenario contents.
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        problem = getattr(exc, "problem", None) or getattr(exc, "reason", "invalid input")
        raise ScenarioParseError(f"{json_failure}YAML{location}: {problem}") from None
    except ValueError as exc:
        # An implicit type that does not convert, such as the date 2024-13-45.
        raise ScenarioParseError(f"{json_failure}YAML: {exc}") from None


def load_scenario(path: str, *, skip_data: frozenset[str] = frozenset()) -> Scenario:
    """Load a scenario from a JSON or YAML file.

    The ``data`` entries named in *skip_data* are ignored and their files are not
    opened: the caller supplies those data sets itself.
    """
    logger.debug("Loading scenario from %s", path)
    try:
        content = read_input_text(path, "Scenario file")
    except ValueError as exc:
        raise ScenarioParseError(str(exc)) from None

    data = _parse_scenario_content(content, os.path.splitext(path)[1].lower())
    base_dir = os.path.dirname(os.path.abspath(path))
    scenario = parse_scenario(data, base_dir, skip_data=skip_data)
    logger.info(
        "Loaded scenario %r with %d steps from %s",
        scenario.name,
        len(scenario.steps),
        path,
    )
    return scenario


def parse_scenario(
    data: object,
    base_dir: str = ".",
    *,
    skip_data: frozenset[str] = frozenset(),
    strict_datasets: "bool | None" = False,
) -> Scenario:
    """Build a scenario from the content of a scenario file, with every check of the loader.

    The importers use it to check what they are about to write.

    Args:
        data: The decoded JSON or YAML document.
        base_dir: The directory that the paths of data files are relative to.
        skip_data: As for :func:`load_scenario`.
        strict_datasets: As for :func:`validate_scenario_templates`. The default is
            not strict, because ``--data`` may still supply a data set.

    Raises:
        ValueError: The document is not a scenario that pywrkr can run.
    """
    if not isinstance(data, dict):
        raise ScenarioParseError(
            f"Scenario file must contain a JSON/YAML object, got {type(data).__name__}"
        )

    if "steps" not in data or not isinstance(data["steps"], list):
        raise ValueError("Scenario file must contain a 'steps' list")

    if len(data["steps"]) == 0:
        raise ValueError("Scenario file must contain at least one step")
    _check_known_keys(data, _SCENARIO_KEYS, "Scenario file")

    steps = []
    for i, step_data in enumerate(data["steps"], 1):
        if not isinstance(step_data, dict):
            raise ValueError(f"Scenario step {i} must be a dict, got {type(step_data).__name__}")
        if "path" not in step_data and "ws" not in step_data:
            raise ValueError(f"Scenario step {i} must have a 'path' or 'ws' field")
        _check_known_keys(step_data, _STEP_KEYS, f"Scenario step {i}")
        if "ws" in step_data:
            step_data = _normalize_ws_step(step_data, i)

        # Validate value types before constructing the step so configuration
        # errors are reported clearly at load time instead of crashing deep in
        # aiohttp at request time.
        step_path = step_data["path"]
        if not isinstance(step_path, str):
            raise ValueError(
                f"Scenario step {i} 'path' must be a string, got {type(step_path).__name__}"
            )

        if "method" in step_data and not isinstance(step_data["method"], str):
            raise ValueError(
                f"Scenario step {i} 'method' must be a string, "
                f"got {type(step_data['method']).__name__}"
            )

        if "headers" in step_data and not isinstance(step_data["headers"], dict):
            raise ValueError(
                f"Scenario step {i} 'headers' must be an object, "
                f"got {type(step_data['headers']).__name__}"
            )

        body = step_data.get("body")
        # bool is a subclass of int; reject it explicitly along with int/float.
        if body is not None and not isinstance(body, (str, dict, list)):
            raise ValueError(
                f"Scenario step {i} 'body' must be a string, object, array, or null, "
                f"got {type(body).__name__}"
            )
        name = step_data.get("name")
        if name is None or name == "":
            name = default_step_name(step_data.get("method", "GET"), step_path, i)

        extract = parse_extract_spec(step_data.get("extract"), f"Scenario step {i}")
        assertions = parse_step_assertions(step_data, f"Scenario step {i}")
        # Not in parse_step_assertions: a worker gets the seconds without a unit.
        warn_without_time_unit(
            step_data.get("assert_max_latency"),
            f"Scenario step {i} ({safe_text(name)}) 'assert_max_latency'",
        )

        steps.append(
            ScenarioStep(
                path=step_data["path"],
                method=step_data.get("method", "GET"),
                body=step_data.get("body"),
                headers=step_data.get("headers", {}),
                assert_status=step_data.get("assert_status"),
                assert_body_contains=step_data.get("assert_body_contains"),
                think_time=step_data.get("think_time"),
                name=name,
                extract=extract,
                assertions=assertions,
                ws=step_data.get("ws"),
                send=step_data.get("send"),
                expect_message_contains=step_data.get("expect_message_contains"),
                hold=step_data.get("hold", 0.0) or 0.0,
            )
        )

    feeders = parse_data_spec(data.get("data"), base_dir, skip_data=skip_data)

    scenario = Scenario(
        name=data.get("name", "Unnamed Scenario"),
        base_url=data.get("base_url"),
        think_time=data.get("think_time"),
        steps=steps,
        on_extract_failure=_parse_choice(data, "on_extract_failure", ON_EXTRACT_FAILURE_CHOICES),
        on_template_error=_parse_choice(data, "on_template_error", ON_TEMPLATE_ERROR_CHOICES),
        session=_parse_choice(data, "session", SESSION_CHOICES),
        data=feeders,
    )
    check_scenario(scenario, strict_datasets=strict_datasets)
    return scenario


# ---------------------------------------------------------------------------
# Shared runner helpers
# ---------------------------------------------------------------------------


class Interrupt:
    """What a SIGINT/SIGTERM asked of the process, shared by every run in it.

    ``interrupted`` is set by the first signal: the run stops gracefully and
    reports what it measured. ``force`` is set by the next one and drops the grace
    period. A run stopped by its own ``-d`` deadline never touches either event,
    so a signal that arrives after the deadline (during the grace period or while
    the report is built) is still a *first* interrupt, not a force.

    One object serves a whole process: ``--url-file`` and ``--autofind`` run many
    sub-runs, and a handler per sub-run used to end only the current one.
    """

    #: Whether a signal has interrupted any run of this process. The command line
    #: asks this when its runs are over; see ``run_lifecycle.run_then_exit``.
    seen: ClassVar[bool] = False

    def __init__(self) -> None:
        self.interrupted = asyncio.Event()
        self.force = asyncio.Event()

    def handle_signal(self) -> None:
        """The signal handler: the first signal interrupts, a later one forces."""
        Interrupt.seen = True
        if self.interrupted.is_set():
            self.force.set()
        else:
            self.interrupted.set()

    def install(self) -> "Callable[[], None]":
        """Register the handler for SIGINT and SIGTERM; return a function that undoes it.

        Needs a running loop in the main thread. The caller owns the handlers, so
        a library caller (which passes no ``Interrupt``) keeps its own.
        """
        loop = asyncio.get_running_loop()
        signums = (signal.SIGINT, signal.SIGTERM)
        # remove_signal_handler resets SIGINT to default_int_handler and SIGTERM
        # to SIG_DFL, which would drop a caller's own handler (or asyncio.Runner's
        # Ctrl-C handler), so what was there is put back afterwards.
        previous: dict[int, object] = {}
        for sig in signums:
            with contextlib.suppress(Exception):
                previous[sig] = signal.getsignal(sig)
            # NotImplementedError: no signal support on this loop (Windows).
            # RuntimeError: not the main thread (a library run in a worker
            # thread); signals cannot be handled there, so none are installed.
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, self.handle_signal)

        def _uninstall() -> None:
            if threading.current_thread() is not threading.main_thread():
                return
            for sig in signums:
                with contextlib.suppress(Exception):
                    loop.remove_signal_handler(sig)
                prev = previous.get(sig)
                if prev is not None and threading.current_thread() is threading.main_thread():
                    with contextlib.suppress(Exception):
                        signal.signal(sig, prev)  # type: ignore[arg-type]

        return _uninstall


async def _relay_interrupt(
    interrupt: Interrupt,
    stop_event: asyncio.Event,
    force_event: "asyncio.Event | None" = None,
) -> None:
    """Copy *interrupt* onto one run's own events.

    ``stop_event`` stays per run because the run's deadline sets it too, and that
    must not read as an interrupt. Runs until cancelled.
    """
    await interrupt.interrupted.wait()
    stop_event.set()
    if force_event is not None:
        await interrupt.force.wait()
        force_event.set()
