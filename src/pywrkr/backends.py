"""Pluggable HTTP client backends.

pywrkr was HTTP/1.1-only because aiohttp does not speak HTTP/2, yet most
production edges (CDNs, ALBs, nginx, Envoy) serve HTTP/2 to clients — and their
behaviour under load is qualitatively different, because h2 multiplexes streams
over one connection instead of holding a connection per in-flight request.

Two implementations sit behind one interface:

* :class:`AiohttpBackend` — the default. Same behaviour and dependency set as
  before, including the trace hooks that produce the DNS/TCP/TLS phase breakdown.
* :class:`HttpxBackend` — used for ``--http2``, from the optional
  ``pywrkr[http2]`` extra.

The split is two levels deep on purpose, mirroring what a load test needs: a
:class:`Backend` per run owning the shared connection pool, and a
:class:`BackendSession` per virtual user owning that user's cookies. An eventual
HTTP/3 backend slots in here without touching the worker loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import os
import ssl
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from io import BytesIO
from typing import TYPE_CHECKING, Iterable, Mapping
from urllib.parse import urlparse

import aiohttp
from aiohttp import connector as aiohttp_connector

from pywrkr.config import (
    DEFAULT_MAX_RESPONSE_BYTES,
    LATENCY_PHASES,
    LatencyBreakdown,
    WorkerStats,
    check_max_response_bytes,
)
from pywrkr.credential_names import is_credential_name
from pywrkr.netguard import DENY_PRIVATE_ENV, deny_private_targets, socket_factory_for_env
from pywrkr.redirects import (
    HTTPX_CHAIN,
    HTTPX_COOKIE,
    RedirectChain,
    aiohttp_redirect_middleware,
    guard_redirects,
    httpx_cookie_hook,
    httpx_redirect_hook,
)

if TYPE_CHECKING:
    from pywrkr.config import BenchmarkConfig, Scenario, SSLConfig

_logger = logging.getLogger(__name__)

#: Backend identifiers accepted internally.
BACKEND_AIOHTTP = "aiohttp"
BACKEND_HTTPX = "httpx"

#: Shown whenever --http2 is requested without the extra installed.
HTTP2_INSTALL_HINT = "pip install 'pywrkr[http2]'"

#: Normalised protocol labels.
HTTP_1_1 = "1.1"
HTTP_2 = "2"
HTTP_UNKNOWN = "unknown"

#: What the httpx backend can measure: it has no hooks for the connection
#: phases, so those are reported as unavailable rather than as zero.
HTTPX_PHASES = ("ttfb", "transfer", "total")


class BackendUnavailableError(RuntimeError):
    """Raised when a requested backend's dependencies are not installed."""


class ResponseTooLargeError(Exception):
    """A decoded HTTP response exceeded the configured byte limit."""


def _check_response_size(size: int, limit: int) -> None:
    if size > limit:
        raise ResponseTooLargeError(f"decoded response exceeds {limit} bytes")


class CABundleError(ValueError):
    """Raised when a ``--ca-bundle`` file is missing, unreadable or not a CA bundle.

    The message names the setting and the path, for example
    ``--ca-bundle /nope.pem: no such file``, so a caller can print it as is.
    """


class InsecureCredentialsError(ValueError):
    """Raised when credentials would be sent over TLS that is not verified (#491).

    The message names ``--ssl-verify``, ``PYWRKR_SSL_VERIFY=1``, ``--ca-bundle``
    and the lab opt-out, so a caller can print it as is.
    """


@dataclass(slots=True)
class BackendResponse:
    """One response, reduced to what the worker loop and stats actually use.

    Slotted because one of these is allocated per request on the hot path.
    """

    status: int
    body: bytes
    headers: Mapping[str, str]
    http_version: str


# ---------------------------------------------------------------------------
# Interface
# ---------------------------------------------------------------------------


class BackendSession(ABC):
    """One virtual user's client: its own cookies, a shared connection pool."""

    @abstractmethod
    async def __aenter__(self) -> "BackendSession":
        """Enter the session's context; usable as ``async with backend.create_session(...)``."""

    @abstractmethod
    async def __aexit__(self, *exc_info) -> None:
        """Exit the session's context; individual backends decide whether this closes anything."""

    @abstractmethod
    async def send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: "bytes | None",
        timeout_sec: float,
        trace_ctx: "dict | None" = None,
        read_body: bool = True,
    ) -> BackendResponse:
        """Send one request and return the response.

        *trace_ctx* being non-None means the caller wants a latency breakdown;
        a backend that cannot produce one ignores it.

        *read_body* False means the caller will not look at the body, so the
        backend may release the connection instead of reading it. The response's
        ``body`` is then empty, and the latency no longer covers receiving it --
        see :func:`pywrkr.workers.needs_body`. A backend that cannot skip the
        read ignores the hint and reads anyway; nothing downstream depends on
        the body being absent.
        """

    @abstractmethod
    def clear_cookies(self) -> None:
        """Drop every stored cookie (scenario ``session: fresh_per_iteration``)."""

    def raw_websocket_session(self) -> "aiohttp.ClientSession | None":
        """The client a scenario ``ws:`` step can open a socket on, or None.

        Reusing this virtual user's own session is what makes the socket
        inherit the cookies an earlier HTTP login step set -- the whole point
        of a mixed HTTP/WebSocket flow. A backend that cannot speak WebSocket
        returns None and the step reports that rather than failing obscurely.
        """
        return None


class Backend(ABC):
    """A run's transport: owns the shared pool, hands out per-user sessions."""

    name: str = BACKEND_AIOHTTP
    #: Phases this backend can actually measure.
    phases: tuple[str, ...] = LATENCY_PHASES
    #: Exception types the worker loop should treat as request failures.
    transport_errors: tuple[type[BaseException], ...] = ()

    @abstractmethod
    def create_session(self, stats: WorkerStats, isolate_cookies: bool = True) -> BackendSession:
        """Build a session for one virtual user."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release the shared pool."""

    def ws_ssl_context(self) -> "ssl.SSLContext | None":
        """The TLS context for scenario ``wss:`` steps, or None without WebSocket support."""
        return None

    @property
    def describe(self) -> str:
        """Human label for banners and reports."""
        return self.name


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def target_is_ip_literal(url: str) -> bool:
    """True when *url*'s host is a bare IP address rather than a name.

    Cookie jars refuse to store cookies for IP hosts, which silently breaks
    sessions against the loopback targets load tests point at.
    """
    import ipaddress

    host = urlparse(url).hostname
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def create_cookie_jar(config: "BenchmarkConfig", isolate_cookies: bool = True):
    """Build the aiohttp cookie jar for one virtual user's session.

    ``--no-session-cookies`` yields a ``DummyCookieJar``, which discards every
    ``Set-Cookie`` so requests carry only the static ``-C`` header — the
    behaviour to keep when benchmarking a cache or CDN layer.

    *isolate_cookies* is False for plain connection mode, which has no per-user
    identity to isolate and keeps the client library's own default jar. That jar
    refuses cookies from an IP address, so an IP target gets one that takes them.
    """
    if not config.session_cookies:
        return aiohttp.DummyCookieJar()
    is_ip = target_is_ip_literal(config.url)
    if not isolate_cookies and not is_ip:
        return None
    return aiohttp.CookieJar(unsafe=is_ip)


def build_ssl_context(config: "BenchmarkConfig") -> "ssl.SSLContext | None":
    """Create an SSL context, or None for a run that stays on plain HTTP.

    A followed redirect can lead from ``http`` to ``https``.
    """
    if urlparse(config.url).scheme != "https" and not config.follow_redirects:
        return None
    return ssl_context_from(config.ssl_config)


def _load_ca_bundle(ctx: "ssl.SSLContext", path: str, source: str) -> None:
    """Check *path* and load it into *ctx*, or raise :class:`CABundleError`."""

    def fail(reason: str) -> "CABundleError":
        return CABundleError(f"{source} {path}: {reason}")

    if not os.path.exists(path):
        raise fail("no such file")
    if os.path.isdir(path):
        raise fail("is a directory, not a CA bundle file")
    if not os.path.isfile(path):
        raise fail("not a regular file")
    try:
        ctx.load_verify_locations(path)
    except PermissionError:
        raise fail("permission denied") from None
    except ssl.SSLError as exc:
        detail = str(exc).split(" (_ssl")[0]
        raise fail(f"not a valid CA bundle ({detail})") from None
    except OSError as exc:
        raise fail(exc.strerror or str(exc)) from None


def validate_ca_bundle(path: str, source: str = "--ca-bundle") -> None:
    """Check that *path* exists, is a readable file and loads as a CA bundle.

    Args:
        path: The bundle file.
        source: What named it, for the message (``--ca-bundle``, ``PYWRKR_CA_BUNDLE``).

    Raises:
        CABundleError: The bundle cannot be used. Its text is
            ``"<source> <path>: <reason>"``.
    """
    _load_ca_bundle(ssl.create_default_context(), path, source)


def run_uses_tls(urls: Iterable[str], scenario: "Scenario | None" = None) -> bool:
    """True when a target, or a scenario step with a literal URL, is https or wss.

    A templated scheme (``${d.url}``) is not seen: it is only known when the
    step runs. Nor is a string that does not parse as a URL: an HTTP step path
    such as ``//[x/y`` is only appended to the base URL, so it is valid.
    """

    def is_tls(url: object) -> bool:
        if not isinstance(url, str):
            return False
        try:
            return urlparse(url).scheme.lower() in ("https", "wss")
        except ValueError:
            return False

    candidates: list[object] = list(urls)
    if scenario is not None:
        for step in scenario.steps:
            candidates += (step.ws, step.path)
    return any(is_tls(u) for u in candidates)


def credentials_in_use(config: "BenchmarkConfig", targets: Iterable[str]) -> bool:
    """True when the run sends a credential: Basic auth, cookies, a credential
    header (on the config or on a scenario step) or userinfo in a target or
    scenario WebSocket URL."""
    if config.basic_auth or config.cookies:
        return True
    names = list(config.headers or {})
    if config.scenario is not None:
        for step in config.scenario.steps:
            names += list(step.headers or {})
    if any(is_credential_name(name) for name in names):
        return True
    candidates = list(targets)
    if config.scenario is not None:
        candidates.extend(step.ws for step in config.scenario.steps if step.ws)
    for target in candidates:
        try:
            parsed = urlparse(target)
            if parsed.username or parsed.password:
                return True
        except ValueError:
            continue
    return False


def check_credentials_over_tls(config: "BenchmarkConfig", targets: Iterable[str]) -> None:
    """Refuse a run that would send credentials over unverified TLS (#491).

    Verification stays off by default, so a run against a self-signed target
    still works; but once a credential is in use it must be verified, or the
    caller must opt out (``--allow-insecure-credentials``,
    ``PYWRKR_ALLOW_INSECURE_CREDENTIALS=1`` or
    ``SSLConfig(allow_insecure_credentials=True)``).

    A step ``path`` or ``ws`` that starts with ``${`` is only known when it
    runs, so with credentials in use it counts as possibly TLS.

    Raises:
        InsecureCredentialsError: Credentials are in use, the run uses TLS,
            verification is off and the opt-out is not set.
    """
    ssl_config = config.ssl_config
    if ssl_config.verify or ssl_config.allow_insecure_credentials:
        return
    targets = list(targets)
    if not credentials_in_use(config, targets):
        return
    scenario = config.scenario
    templated = scenario is not None and any(
        isinstance(v, str) and v.startswith("${")
        for step in scenario.steps
        for v in (step.ws, step.path)
    )
    if not (run_uses_tls(targets, scenario) or templated):
        return
    raise InsecureCredentialsError(
        "refusing to send credentials (basic auth, cookies, credential headers or "
        "URL userinfo) over TLS without certificate verification: anyone on the "
        "network path could read them. Use --ssl-verify (or PYWRKR_SSL_VERIFY=1), "
        "optionally with --ca-bundle FILE for a private CA. For a lab target you "
        "trust, opt out with --allow-insecure-credentials "
        "(or PYWRKR_ALLOW_INSECURE_CREDENTIALS=1)."
    )


def check_ca_bundle(
    ssl_config: "SSLConfig",
    urls: Iterable[str],
    scenario: "Scenario | None" = None,
    source: str = "ca_bundle",
    *,
    follow_redirects: bool = False,
) -> bool:
    """Validate the bundle if this run would open it.

    The bundle is opened only when verification is on and either a target or
    scenario step is https or wss, or the run follows redirects, which can lead
    there. Otherwise the setting is ignored. A templated scheme (``${d.url}``)
    is not seen, so such a step is checked only when it runs.

    Returns:
        True if the bundle was checked.

    Raises:
        CABundleError: The bundle cannot be used.
    """
    if not (ssl_config.verify and ssl_config.ca_bundle):
        return False
    if not (follow_redirects or run_uses_tls(urls, scenario)):
        return False
    validate_ca_bundle(ssl_config.ca_bundle, source)
    return True


def ssl_context_from(ssl_config: "SSLConfig") -> "ssl.SSLContext":
    """Build a context from --ssl-verify / --ca-bundle, with no scheme opinion.

    Split out from :func:`build_ssl_context` so ``wss://`` and ``--http2`` get
    byte-identical TLS behaviour to ``https://`` rather than a second
    implementation that drifts from it.
    """
    ssl_ctx = ssl.create_default_context()
    if not ssl_config.verify:
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
    elif ssl_config.ca_bundle:
        _load_ca_bundle(ssl_ctx, ssl_config.ca_bundle, "ca_bundle")
    return ssl_ctx


def normalize_http_version(raw: object) -> str:
    """Map a backend's protocol marker onto ``1.1`` / ``2`` / ``unknown``.

    Accepts the spellings the ecosystem actually uses: ``HTTP/2`` from httpx,
    a bare ``2`` from an ASGI scope, and the ``h2`` ALPN token.
    """
    text = str(raw or "").upper().replace("HTTP/", "").strip()
    if text.startswith("H") and text[1:2].isdigit():
        text = text[1:]  # ALPN tokens: h2, h3
    if text.startswith("2"):
        return HTTP_2
    if text.startswith("1"):
        return HTTP_1_1
    if text.startswith("3"):
        return "3"
    return HTTP_UNKNOWN


# ---------------------------------------------------------------------------
# aiohttp backend (default)
# ---------------------------------------------------------------------------


def create_redirect_refusal_trace() -> aiohttp.TraceConfig:
    """Make a session refuse redirects, for ``ws_connect()``, which has no switch for it.

    aiohttp calls the hook only when it is about to follow a redirect, so an
    ordinary request made with ``allow_redirects=False`` is not affected. The
    error is the one a refused upgrade raises, so the 3xx is recorded as a
    handshake failure with its status.
    """

    async def refuse(
        session: aiohttp.ClientSession,
        trace_config_ctx: object,
        params: aiohttp.TraceRequestRedirectParams,
    ) -> None:
        resp = params.response
        resp.release()
        raise aiohttp.WSServerHandshakeError(
            resp.request_info,
            resp.history,
            message="redirect refused (use --follow-redirects)",
            status=resp.status,
            headers=resp.headers,
        )

    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(refuse)
    return trace


def create_trace_config(stats: WorkerStats) -> aiohttp.TraceConfig:
    """Create an aiohttp TraceConfig that captures per-request latency breakdown.

    The trace context (a dict) stores timing data per request. When the request
    ends, a LatencyBreakdown is computed and appended to stats.breakdowns.
    """
    trace_config = aiohttp.TraceConfig()

    async def on_request_start(session, trace_ctx, params):
        ctx = trace_ctx.trace_request_ctx
        if ctx is None:  # a request that asked for no breakdown, such as ws_connect()
            return
        ctx["request_start"] = time.monotonic()
        ctx["dns_start"] = None
        ctx["dns_end"] = None
        ctx["conn_start"] = None
        ctx["conn_end"] = None
        ctx["headers_sent"] = None
        ctx["headers_end"] = None
        ctx["is_reused"] = True  # assume reused; set to False if we see connection creation

    async def on_dns_resolvehost_start(session, trace_ctx, params):
        ctx = trace_ctx.trace_request_ctx
        if ctx is None:  # a request that asked for no breakdown, such as ws_connect()
            return
        ctx["dns_start"] = time.monotonic()
        ctx["is_reused"] = False

    async def on_dns_resolvehost_end(session, trace_ctx, params):
        ctx = trace_ctx.trace_request_ctx
        if ctx is None:  # a request that asked for no breakdown, such as ws_connect()
            return
        ctx["dns_end"] = time.monotonic()

    async def on_connection_create_start(session, trace_ctx, params):
        ctx = trace_ctx.trace_request_ctx
        if ctx is None:  # a request that asked for no breakdown, such as ws_connect()
            return
        ctx["conn_start"] = time.monotonic()
        ctx["is_reused"] = False

    async def on_connection_create_end(session, trace_ctx, params):
        ctx = trace_ctx.trace_request_ctx
        if ctx is None:  # a request that asked for no breakdown, such as ws_connect()
            return
        ctx["conn_end"] = time.monotonic()

    async def on_request_headers_sent(session, trace_ctx, params):
        ctx = trace_ctx.trace_request_ctx
        if ctx is None:  # a request that asked for no breakdown, such as ws_connect()
            return
        ctx["headers_sent"] = time.monotonic()

    async def on_request_end(session, trace_ctx, params):
        # aiohttp fires this inside ClientSession._request, immediately after
        # the response headers are parsed and long before the body is read, so
        # it marks the end of TTFB -- not the end of the request. The breakdown
        # is finalized in AiohttpSession.send once the body has actually been
        # read; see finalize_breakdown.
        ctx = trace_ctx.trace_request_ctx
        if ctx is not None:
            ctx["headers_end"] = time.monotonic()

    trace_config.on_request_start.append(on_request_start)
    trace_config.on_dns_resolvehost_start.append(on_dns_resolvehost_start)
    trace_config.on_dns_resolvehost_end.append(on_dns_resolvehost_end)
    trace_config.on_connection_create_start.append(on_connection_create_start)
    trace_config.on_connection_create_end.append(on_connection_create_end)
    trace_config.on_request_headers_sent.append(on_request_headers_sent)
    trace_config.on_request_end.append(on_request_end)

    return trace_config


def finalize_breakdown(stats: WorkerStats, ctx: dict, read_body: bool) -> None:
    """Append the completed LatencyBreakdown for one request.

    Called after the response body has been read (or deliberately skipped),
    which is the only moment at which ``transfer`` is knowable. aiohttp has no
    trace hook there: ``on_request_end`` fires when the headers arrive, and
    ``on_response_chunk_received`` fires from inside ``ClientResponse.read()``
    -- after ``on_request_end`` has already run.
    """
    end = time.monotonic()

    # Defensive: if on_request_start never fired, skip breakdown
    if ctx.get("request_start") is None:
        _logger.debug("Trace context missing 'request_start'; skipping breakdown")
        return

    # DNS time
    dns = 0.0
    if ctx.get("dns_start") is not None and ctx.get("dns_end") is not None:
        dns = ctx["dns_end"] - ctx["dns_start"]

    # TCP connect time (includes TLS if HTTPS)
    connect_total = 0.0
    if ctx.get("conn_start") is not None and ctx.get("conn_end") is not None:
        connect_total = ctx["conn_end"] - ctx["conn_start"]
        # aiohttp resolves the host inside connection creation. Only remove
        # the intersection, since the trace may span more than one hop.
        if dns > 0:
            overlap_start = max(ctx["conn_start"], ctx["dns_start"])
            overlap_end = min(ctx["conn_end"], ctx["dns_end"])
            connect_total -= max(overlap_end - overlap_start, 0.0)

    # NOTE: TLS time is an *estimate*.  aiohttp's connection_create
    # callback spans TCP+TLS combined and does not provide a separate
    # TLS-only signal.  The value reported here (currently 0.0) is a
    # best-effort approximation; treat the ``tls`` field in
    # LatencyBreakdown as ``tls_estimated`` in any analysis or reports.
    tls = 0.0
    tcp_connect = connect_total  # default: entire connect time is TCP

    # TTFB: request headers sent -> response headers received.
    headers_sent = ctx.get("headers_sent")
    headers_end = ctx.get("headers_end")
    if headers_end is None:
        # The response never started; nothing to report a breakdown about.
        _logger.debug("Trace context missing 'headers_end'; skipping breakdown")
        return
    ttfb = headers_end - headers_sent if headers_sent is not None else 0.0

    # Transfer: response headers received -> body fully read. With read_body
    # False the body is released rather than read, so there is no transfer
    # phase to report -- saying 0.0 would drag the fleet average down with a
    # measurement that never happened.
    transfer = end - headers_end if read_body else 0.0
    available = LATENCY_PHASES if read_body else tuple(p for p in LATENCY_PHASES if p != "transfer")

    stats.breakdowns.append(
        LatencyBreakdown(
            dns=max(dns, 0.0),
            connect=max(tcp_connect, 0.0),
            tls=max(tls, 0.0),
            ttfb=max(ttfb, 0.0),
            transfer=max(transfer, 0.0),
            is_reused=ctx.get("is_reused", True),
            available=available,
        )
    )


class AiohttpSession(BackendSession):
    """aiohttp ClientSession wrapper."""

    __slots__ = (
        "_session",
        "_ssl",
        "_jar",
        "_timeout_sec",
        "_timeout",
        "_stats",
        "_follow_redirects",
        "_redirect_stats",
        "_max_response_bytes",
    )

    def __init__(
        self,
        session: aiohttp.ClientSession,
        ssl_verify: bool,
        jar,
        stats: "WorkerStats | None" = None,
        follow_redirects: bool = False,
        redirect_stats: "WorkerStats | None" = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        self._session = session
        self._ssl = ssl_verify
        self._jar = jar
        self._follow_redirects = follow_redirects
        self._redirect_stats = redirect_stats
        self._max_response_bytes = max_response_bytes
        # Only set when the run asked for a latency breakdown: finalizing one
        # needs the body-read to be over, which is here rather than in a trace
        # hook.
        self._stats = stats
        # ClientTimeout is immutable and rebuilt on every request otherwise; the
        # value only changes as a duration run winds down, so cache it.
        self._timeout_sec: float = -1.0
        self._timeout: "aiohttp.ClientTimeout | None" = None

    def _client_timeout(self, timeout_sec: float) -> aiohttp.ClientTimeout:
        if timeout_sec != self._timeout_sec or self._timeout is None:
            self._timeout_sec = timeout_sec
            self._timeout = aiohttp.ClientTimeout(total=timeout_sec)
        return self._timeout

    def raw_websocket_session(self) -> "aiohttp.ClientSession | None":
        return self._session

    async def __aenter__(self) -> "AiohttpSession":
        await self._session.__aenter__()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self._session.__aexit__(*exc_info)

    async def send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: "bytes | None",
        timeout_sec: float,
        trace_ctx: "dict | None" = None,
        read_body: bool = True,
    ) -> BackendResponse:
        # A followed redirect may leave the origin these headers are meant for.
        guard = (
            guard_redirects(headers, self._redirect_stats)
            if self._follow_redirects
            else contextlib.nullcontext()
        )
        async with (
            guard,
            self._session.request(
                method,
                url,
                headers=headers,
                data=body,
                ssl=self._ssl,
                timeout=self._client_timeout(timeout_sec),
                trace_request_ctx=trace_ctx,
                # aiohttp's default is to follow up to 10 hops silently: the 3xx
                # never lands in status_codes, the latency covers the whole chain,
                # and the target chooses which host the benchmark actually hits.
                allow_redirects=self._follow_redirects,
            ) as resp,
        ):
            if read_body:
                # Content-Length can be absent or describe compressed bytes.
                buffer = BytesIO()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    _check_response_size(buffer.tell() + len(chunk), self._max_response_bytes)
                    buffer.write(chunk)
                data = buffer.getvalue()
            else:
                # Releases the connection back to the pool, draining whatever is
                # outstanding in the background. Keep-alive is preserved -- an
                # HTTP/1.1 connection has to be drained before it can carry the
                # next response either way, so the bytes still cross the wire.
                resp.release()
                data = b""
            if trace_ctx is not None and self._stats is not None:
                finalize_breakdown(self._stats, trace_ctx, read_body)
            version = resp.version
            return BackendResponse(
                status=resp.status,
                body=data,
                # Handed over as-is: it is already a case-insensitive mapping,
                # and copying it into a dict on every request is pure overhead
                # for the callers that only ever read one header.
                headers=resp.headers,
                http_version=(
                    HTTP_1_1
                    if version is not None and version.major == 1 and version.minor == 1
                    else normalize_http_version(
                        f"{version.major}.{version.minor}" if version else None
                    )
                ),
            )

    def clear_cookies(self) -> None:
        if self._jar is not None:
            self._jar.clear()


class AiohttpBackend(Backend):
    """The default backend: HTTP/1.1 with full phase-level tracing."""

    name = BACKEND_AIOHTTP
    phases = LATENCY_PHASES
    # ValueError is aiohttp's answer to an unsendable request -- a control
    # character in a header, most often. It belongs here so one bad request is
    # one counted error rather than a dead virtual user.
    transport_errors = (
        aiohttp.ClientError,
        asyncio.TimeoutError,
        OSError,
        ValueError,
        ResponseTooLargeError,
    )

    def __init__(self, config: "BenchmarkConfig", pool_limit: int) -> None:
        check_max_response_bytes(config.max_response_bytes)
        self._config = config
        self._ssl_verify = config.ssl_config.verify
        self._ws_ssl_context: "ssl.SSLContext | None" = None
        ssl_ctx = build_ssl_context(config)
        self._connector = aiohttp.TCPConnector(
            limit=pool_limit,
            # True is aiohttp's own default ("verify normally"); it is only ever
            # reached for a run that opens no TLS connection.
            ssl=ssl_ctx if ssl_ctx is not None else True,
            force_close=not config.keepalive,
            # Older interpreters need aiohttp to abort lingering SSL transports.
            enable_cleanup_closed=aiohttp_connector.NEEDS_CLEANUP_CLOSED,
            # None unless PYWRKR_DENY_PRIVATE_TARGETS is set (#485).
            socket_factory=socket_factory_for_env(),
        )

    @property
    def connector(self) -> aiohttp.TCPConnector:
        """The shared pool, exposed for tests and for legacy call sites."""
        return self._connector

    def create_session(self, stats: WorkerStats, isolate_cookies: bool = True) -> BackendSession:
        jar = create_cookie_jar(self._config, isolate_cookies)
        kwargs: dict = {"connector": self._connector, "connector_owner": False}
        traces: list[aiohttp.TraceConfig] = []
        if self._config.latency_breakdown:
            traces.append(create_trace_config(stats))
        scenario = self._config.scenario
        if (
            not self._config.follow_redirects
            and scenario is not None
            and any(step.is_websocket for step in scenario.steps)
        ):
            # ws_connect() follows redirects whatever allow_redirects says.
            traces.append(create_redirect_refusal_trace())
        if traces:
            kwargs["trace_configs"] = traces
        if self._config.follow_redirects:
            kwargs["middlewares"] = (aiohttp_redirect_middleware,)
        if jar is not None:
            kwargs["cookie_jar"] = jar
        return AiohttpSession(
            aiohttp.ClientSession(**kwargs),
            self._ssl_verify,
            jar,
            stats if self._config.latency_breakdown else None,
            self._config.follow_redirects,
            stats,
            self._config.max_response_bytes,
        )

    def ws_ssl_context(self) -> "ssl.SSLContext | None":
        # Built once per run, on first use: it loads the system CA store, which
        # takes milliseconds on the event loop. Not the connector's context: that
        # one follows the base URL, and an http:// base has none.
        if self._ws_ssl_context is None:
            self._ws_ssl_context = ssl_context_from(self._config.ssl_config)
        return self._ws_ssl_context

    async def aclose(self) -> None:
        await self._connector.close()

    @property
    def describe(self) -> str:
        return "aiohttp (HTTP/1.1)"


# ---------------------------------------------------------------------------
# httpx backend (--http2)
# ---------------------------------------------------------------------------


def _import_httpx():
    """Import httpx with h2 support, or explain how to get it."""
    try:
        import httpx
    except ImportError:
        raise BackendUnavailableError(
            f"--http2 requires the httpx backend, which is not installed. "
            f"Install it with: {HTTP2_INSTALL_HINT}"
        ) from None
    try:
        import h2  # noqa: F401
    except ImportError:
        raise BackendUnavailableError(
            f"--http2 requires HTTP/2 support in httpx (the 'h2' package), which is "
            f"not installed. Install it with: {HTTP2_INSTALL_HINT}"
        ) from None
    return httpx


# Cancelling a request is the last resort for a total timeout; see HttpxSession.send.
_TOTAL_TIMEOUT_MARGIN = 0.5
_MIN_READ_TIMEOUT = 0.001


_OVER_RELEASE_MESSAGE = "semaphore released too many times"


class H2StreamSlotError(Exception):
    """httpcore's h2 stream semaphore was released more often than it was taken.

    The name is what appears in ``error_types``. httpcore raises a bare
    ``ValueError``, which the workers do not treat as a transport error.
    """


class UnsendableRequestError(Exception):
    """httpx refused to build a request from a URL or header it was given.

    A path or header filled from a response can hold a control character, be
    too long, or not encode. The text names only the exception type, never the
    value, so the error key stays constant and nothing the server chose is
    echoed.
    """


class H2ConnectionError(Exception):
    """A raw h2 or anyio error escaped httpcore on an HTTP/2 connection.

    httpcore's connection set-up re-raises h2's own ``ProtocolError`` (for
    example ``SEND_SETTINGS in state CLOSED`` after eviction closed the
    connection) instead of wrapping it in an ``httpx.HTTPError``, so no worker
    would count it and the worker would crash. The name is what appears in
    ``error_types``.
    """


def _raw_h2_errors() -> "tuple[type[BaseException], ...]":
    """Exception types from h2/anyio internals that httpx does not wrap."""
    types: "list[type[BaseException]]" = []
    try:
        import h2.exceptions

        types.append(h2.exceptions.H2Error)
    except ImportError:  # pragma: no cover - h2 is required for the backend
        pass
    try:
        import anyio

        types.extend((anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.EndOfStream))
    except (ImportError, AttributeError):  # pragma: no cover
        pass
    return tuple(types)


def _is_semaphore_over_release(exc: BaseException) -> bool:
    """True for httpcore's h2 stream semaphore being released more often than acquired."""
    return isinstance(exc, ValueError) and _OVER_RELEASE_MESSAGE in str(exc)


class HttpxSession(BackendSession):
    """httpx AsyncClient wrapper.

    Both paths stream responses to enforce the deadline and decoded byte limit.
    Only the latency-breakdown path records timing samples.
    """

    __slots__ = (
        "_client",
        "_httpx",
        "_stats",
        "_collect_phases",
        "_backend",
        "_max_response_bytes",
    )

    def __init__(
        self,
        client,
        httpx_mod,
        stats: WorkerStats,
        collect_phases: bool,
        backend: "HttpxBackend | None" = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        self._max_response_bytes = max_response_bytes
        self._backend = backend
        self._client = client
        self._httpx = httpx_mod
        self._stats = stats
        self._collect_phases = collect_phases

    async def __aenter__(self) -> "HttpxSession":
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc_info) -> None:
        # Deliberately not AsyncClient.__aexit__: that closes the transport,
        # and the transport is shared by every virtual user in the run. One
        # user finishing would drop the pool's idle connections out from under
        # the others. The backend owns the transport and closes it in aclose().
        return None

    async def send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: "bytes | None",
        timeout_sec: float,
        trace_ctx: "dict | None" = None,
        read_body: bool = True,
    ) -> BackendResponse:
        # As documented, --no-read-body has no effect on this backend.
        # Closing an unread h2 response can leak a stream in httpcore.
        deadline = time.monotonic() + timeout_sec
        collect = self._collect_phases and trace_ctx is not None
        if self._backend is None:
            return await self._send_request(method, url, headers, body, deadline, collect)

        # Waiting for a stream uses the same budget as sending the request.
        # A queue timeout has no connection to evict.
        async with asyncio.timeout(timeout_sec):
            await self._backend.request_slots.acquire()
        try:
            return await self._send_request(method, url, headers, body, deadline, collect)
        finally:
            self._backend.request_slots.release()

    async def _send_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        deadline: float,
        collect: bool,
    ) -> BackendResponse:
        # httpx.Timeout caps each phase (connect, write, read, pool) separately,
        # so a body that trickles in with small gaps never trips it. The total
        # deadline is enforced by _send_with_deadline, by shrinking the read
        # timeout to the time left, so that httpx itself raises: httpcore then
        # marks the h2 connection errored and the stream is torn down.
        #
        # Cancelling the request (asyncio.timeout) is only the last resort,
        # with a margin so the normal paths win the race. httpcore treats a
        # cancellation as a BaseException that frees its stream slot but never
        # resets the h2 stream, so every cancelled request leaks one of the
        # connection's 100 streams (#377 review). Whenever the request ends
        # that way, the pool's connections are evicted, so leaked streams
        # cannot add up to the h2 limit of 100 and fail every later request.
        for attempt in itertools.count():
            # Read on every attempt: another request may have evicted since.
            generation = self._backend.generation if self._backend is not None else 0
            try:
                # Redirected requests carry the extensions, and so the chain, over.
                extensions: dict = (
                    {HTTPX_CHAIN: RedirectChain(headers, self._stats)}
                    if self._client.follow_redirects
                    else {}
                )
                cookies = [v for name, v in headers.items() if name.lower() == "cookie"]
                if cookies:
                    # Added by httpx_cookie_hook. httpx takes only ASCII headers.
                    extensions[HTTPX_COOKIE] = "; ".join(cookies)
                    extensions[HTTPX_COOKIE].encode("ascii")
                request = self._client.build_request(
                    method,
                    url,
                    headers={n: v for n, v in headers.items() if n.lower() != "cookie"}
                    if cookies
                    else headers,
                    content=body,
                    extensions=extensions,
                    timeout=self._httpx.Timeout(
                        max(deadline - time.monotonic(), _MIN_READ_TIMEOUT)
                    ),
                )
            except (self._httpx.InvalidURL, ValueError) as exc:
                raise UnsendableRequestError(
                    f"request cannot be sent: {type(exc).__name__}"
                ) from None
            try:
                async with asyncio.timeout(
                    max(deadline - time.monotonic(), 0) + _TOTAL_TIMEOUT_MARGIN
                ):
                    response = await self._send_with_deadline(request, deadline, collect)
            except ResponseTooLargeError:
                # Like cancellation, closing early can leave a live h2 stream
                # in httpcore. Retire the generation and never replay the request.
                if self._backend is not None:
                    await asyncio.shield(self._backend.evict_connections(generation))
                raise
            except self._httpx.TimeoutException as exc:
                # Name every timeout TimeoutError, as on aiohttp.
                raise TimeoutError(f"{type(exc).__name__}: {exc}") from exc
            except ValueError as exc:
                # httpcore's h2 stream semaphore was over-released: the
                # connection's accounting is broken. Count it as a transport
                # error and retire the pool without closing, so streams still
                # running finish. Not retried: a request that failed this way
                # may already have been sent.
                if not _is_semaphore_over_release(exc):
                    raise
                if self._backend is not None:
                    await asyncio.shield(self._backend.evict_connections(generation, close=False))
                raise H2StreamSlotError(str(exc)) from exc
            except _raw_h2_errors() as exc:
                # An h2/anyio error that httpcore did not wrap. Eviction can
                # close a connection before its set-up ran, and that set-up then
                # fails with "SEND_SETTINGS in state CLOSED": nothing was sent,
                # so one more try on a fresh connection is safe. Anything else
                # may have been sent. Either way it is counted, not crashed on.
                message = str(exc)
                if attempt == 0 and "SEND_SETTINGS in state" in message and "CLOSED" in message:
                    continue
                if self._backend is not None:
                    await asyncio.shield(self._backend.evict_connections(generation, close=False))
                raise H2ConnectionError(f"{type(exc).__name__}: {exc}") from exc
            except self._httpx.LocalProtocolError as exc:
                # Evicting a connection can close it under a request that was
                # just handed to it, before any byte was sent. That is the one
                # case worth another try on a fresh connection; SEND_DATA may
                # follow headers that were already sent. When many requests time
                # out together, the next connection can be closed as well, so
                # only the deadline ends this.
                message = str(exc)
                if "SEND_HEADERS in state" not in message or "CLOSED" not in message:
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("no open connection before the deadline") from exc
                # Lets the evictions finish, and is no busy loop if they do not.
                await asyncio.sleep(min(attempt, 10) * 0.001)
            except (TimeoutError, asyncio.CancelledError) as exc:
                # Only the last-resort timeout closes idle pooled connections.
                # An external cancellation may be stopping just one worker.
                if self._backend is not None:
                    close = isinstance(exc, TimeoutError)
                    # Capture detached connections before yielding to their owners.
                    await self._backend.reap_detached_connections()
                    await asyncio.shield(self._backend.retire_cut_off_setups(close=close))
                    await asyncio.shield(self._backend.evict_connections(generation, close=close))
                raise
            else:
                return response
        raise AssertionError("unreachable: the loop only ends by a return or an error")

    async def _send_with_deadline(
        self, request, deadline: float, collect_phases: bool
    ) -> BackendResponse:
        """Send with the body streamed, enforcing *deadline* on the whole request.

        Streaming is used on both paths: it is what lets the read timeout follow
        the deadline between chunks. TTFB is only recorded when asked for.
        """
        start = time.monotonic()
        if self._client.follow_redirects:
            # Even with stream=True, automatic redirects call aread() and
            # retain each body in history. Use HTTPX's prepared next request
            # (method, cookies and redirect hooks intact), draining each hop
            # under the same deadline without retaining its body.
            for hop in range(self._client.max_redirects + 1):
                # Only the original URL should start an auth flow. A redirect
                # request already has the headers HTTPX selected for that hop.
                resp = await self._client.send(
                    request,
                    stream=True,
                    follow_redirects=False,
                    auth=self._httpx.USE_CLIENT_DEFAULT if hop == 0 else self._httpx.Auth(),
                )
                if resp.next_request is None:
                    break
                await self._read_body(resp, request, deadline, discard=True)
                request = resp.next_request
            else:
                raise self._httpx.TooManyRedirects(
                    "Exceeded maximum allowed redirects.", request=request
                )
        else:
            resp = await self._client.send(request, stream=True)
        data, first_byte = await self._read_body(resp, request, deadline)
        end = time.monotonic()
        if collect_phases:
            if first_byte is None:  # empty body: first byte is the end of the response
                first_byte = end
            self._stats.breakdowns.append(
                LatencyBreakdown(
                    ttfb=max(first_byte - start, 0.0),
                    transfer=max(end - first_byte, 0.0),
                    # DNS/TCP/TLS are not observable here; say so rather than
                    # recording zeros that would drag the phase averages down.
                    available=HTTPX_PHASES,
                )
            )
        return BackendResponse(
            status=resp.status_code,
            body=data,
            headers=dict(resp.headers),
            http_version=normalize_http_version(resp.http_version),
        )

    async def _read_body(
        self, resp, request, deadline: float, *, discard: bool = False
    ) -> tuple[bytes, float | None]:
        first_byte: "float | None" = None
        buffer = BytesIO()
        size = 0
        # httpcore reads this dict anew before every network read, so updating
        # it moves the timeout of the next read.
        read_timeouts = request.extensions.get("timeout")
        over_released = False
        try:
            self._limit_read(read_timeouts, deadline)
            async for chunk in resp.aiter_bytes():
                if first_byte is None:
                    first_byte = time.monotonic()
                size += len(chunk)
                _check_response_size(size, self._max_response_bytes)
                if not discard:
                    buffer.write(chunk)
                self._limit_read(read_timeouts, deadline)
        finally:
            try:
                await resp.aclose()
            except ValueError as exc:
                # Raised by the close itself, after the body was read: the
                # response is good and only the pool's slot count is wrong.
                # (If the body read failed, that error is already propagating.)
                if not _is_semaphore_over_release(exc):
                    raise
                over_released = True
        if over_released and self._backend is not None:
            await asyncio.shield(
                self._backend.evict_connections(self._backend.generation, close=False)
            )
        return buffer.getvalue(), first_byte

    @staticmethod
    def _limit_read(read_timeouts: "dict | None", deadline: float) -> None:
        """Cap the next read at the time left; a small floor lets httpx raise it."""
        if read_timeouts is not None:
            read_timeouts["read"] = max(deadline - time.monotonic(), _MIN_READ_TIMEOUT)

    def clear_cookies(self) -> None:
        self._client.cookies.clear()


class HttpxBackend(Backend):
    """HTTP/2-capable backend built on httpx.

    Over TLS, ALPN decides: a server that only offers HTTP/1.1 is used as such
    and reported, never silently counted as h2. Over cleartext there is nothing
    to negotiate, so h2 is attempted with prior knowledge (h2c) — which is the
    only way ``--http2`` can mean anything against an ``http://`` target.
    """

    name = BACKEND_HTTPX

    def __init__(self, config: "BenchmarkConfig", pool_limit: int) -> None:
        check_max_response_bytes(config.max_response_bytes)
        self._httpx = _import_httpx()
        self._config = config
        self.generation = 0
        self._detached: set = set()
        self._cleartext = urlparse(config.url).scheme != "https"
        self.phases = HTTPX_PHASES
        self.transport_errors = (
            self._httpx.HTTPError,
            asyncio.TimeoutError,
            OSError,
            H2StreamSlotError,
            H2ConnectionError,
            UnsendableRequestError,
            ResponseTooLargeError,
        )
        # httpx limits TCP connections, not concurrent HTTP/2 streams.
        self.request_slots = asyncio.Semaphore(max(1, pool_limit))
        self._limits = self._httpx.Limits(
            max_connections=max(1, pool_limit),
            max_keepalive_connections=0 if not config.keepalive else max(1, pool_limit),
        )
        # Share transports for the whole run, so every virtual user multiplexes
        # over the same h2 connections. Limits is a value object: an AsyncClient
        # built with limits= gets its *own* pool of that size, so a per-user
        # client meant -u 200 -c 10 opened up to 2000 connections and 200 TLS
        # handshakes -- the opposite of what h2 mode is for.
        verify = self._verify()
        self._transport = self._new_transport(
            # Cleartext h2 has no ALPN handshake, so HTTP/1.1 has to be off for
            # the client to use HTTP/2 prior knowledge. Over TLS both stay on so
            # ALPN can legitimately fall back to h1.
            http1=not self._cleartext,
            verify=verify,
        )
        # h2c prior knowledge forces h2 even if a TLS redirect negotiates
        # HTTP/1.1. Route HTTPS hops through a shared ALPN-capable pool.
        self._mounts = {}
        if self._cleartext and config.follow_redirects:
            self._mounts["https://"] = self._new_transport(http1=True, verify=verify)

    def _new_transport(self, http1: bool, verify: "ssl.SSLContext | bool"):
        """An HTTP/2 transport that opens a connection when the others have no free stream."""
        from pywrkr.h2_pool import StreamAwarePool

        transport = self._httpx.AsyncHTTPTransport(
            http2=True, http1=http1, limits=self._limits, verify=verify
        )
        # httpx has no option for the pool. The one it built has no connection yet.
        built = transport._pool
        transport._pool = StreamAwarePool(
            ssl_context=built._ssl_context,
            max_connections=built._max_connections,
            max_keepalive_connections=built._max_keepalive_connections,
            keepalive_expiry=built._keepalive_expiry,
            http1=built._http1,
            http2=built._http2,
        )
        return transport

    def _verify(self) -> "ssl.SSLContext | bool":
        """The same trust as the default backend. httpx alone reads only certifi's CAs."""
        context = build_ssl_context(self._config)
        return True if context is None else context  # True: no TLS in this run

    def create_session(self, stats: WorkerStats, isolate_cookies: bool = True) -> BackendSession:
        # Each client keeps its own Cookies, which is what isolates one virtual
        # user from another; only the transport (and so the pool) is shared.
        client = self._httpx.AsyncClient(
            transport=self._transport,
            mounts=self._mounts,
            follow_redirects=self._config.follow_redirects,
            timeout=self._httpx.Timeout(self._config.timeout_sec),
            # A jar that accepts no domain is httpx's DummyCookieJar: also a
            # redirect must not get a cookie that the hop before it set.
            cookies=None
            if self._config.session_cookies
            else CookieJar(DefaultCookiePolicy(allowed_domains=[])),
        )
        hooks = [httpx_redirect_hook(client.headers)] if self._config.follow_redirects else []
        client.event_hooks = {"request": [*hooks, httpx_cookie_hook]}
        return HttpxSession(
            client,
            self._httpx,
            stats,
            collect_phases=self._config.latency_breakdown,
            backend=self,
            max_response_bytes=self._config.max_response_bytes,
        )

    @property
    def _transports(self) -> tuple:
        return (self._transport, *self._mounts.values())

    def _pooled_connections(self) -> list:
        """Snapshot both schemes before any recovery step yields control."""
        return [
            conn
            for transport in self._transports
            for conn in getattr(getattr(transport, "_pool", None), "connections", ())
        ]

    async def reap_detached_connections(self) -> None:
        """Take ownership of connections dropped while another request connects.

        In httpcore 1.0.9 cancelling a waiter on the connect lock marks the
        connection failed. The pool removes it, but the lock holder can still
        open a socket. Keep it until no request is assigned to it, checking
        again on each cancellation so long runs don't accumulate sockets.
        """
        try:
            assigned = {
                req.connection
                for transport in self._transports
                for req in transport._pool._requests
            }
            detached = assigned.difference(self._pooled_connections())
        except (AttributeError, TypeError):  # httpcore internals changed
            return
        idle = self._detached - assigned
        self._detached = {conn for conn in detached if getattr(conn, "_connect_failed", False)}
        if idle:
            await asyncio.shield(self._close_detached(idle))

    @staticmethod
    async def _close_detached(connections: set) -> None:
        for conn in connections:
            with contextlib.suppress(Exception):
                await conn.aclose()

    async def retire_cut_off_setups(self, close: bool = True) -> None:
        """Retire h2 connections whose set-up was cut off by a cancellation.

        Upstream cause (httpcore 1.0.9, ``AsyncHTTP2Connection.handle_async_request``):
        the first request sets ``_sent_connection_init = True``, creates the
        stream semaphore with the local limit (100) and then takes 99 slots in
        ``for _ in range(...): await sem.acquire()``, unshielded. Cancelling it
        inside that loop leaves slots untaken, and when the server's SETTINGS
        raise the limit the semaphore is released past its bound ("semaphore
        released too many times", #377). The signs are the flag set,
        ``_max_streams`` still 1, the init lock free and a slot count above
        ``_max_streams`` minus the running streams. Such a connection is
        marked errored so the pool stops handing it out and is closed unless
        streams are running on it, as in ``evict_connections``. This does not
        use the generation counter: a connection opened after the last eviction
        must be retired too.
        """
        import httpcore

        for conn in self._pooled_connections():
            inner = getattr(conn, "_connection", None)
            if not isinstance(inner, httpcore.AsyncHTTP2Connection):
                continue
            try:
                lock = getattr(inner._init_lock, "_anyio_lock", None)
                sem = inner._max_streams_semaphore._anyio_semaphore
                cut_off = (
                    inner._sent_connection_init
                    and inner._max_streams == 1
                    and not (lock is not None and lock.locked())
                    # A healthy connection waiting for the server's SETTINGS
                    # looks the same until the slot count is checked: the
                    # semaphore must hold more than the streams left to run.
                    and sem.value + len(inner._events) > inner._max_streams
                )
            except (AttributeError, TypeError):  # httpcore internals changed
                continue
            if not cut_off:
                continue
            inner._connection_error = True
            events = getattr(inner, "_events", None)
            if not close or (isinstance(events, dict) and events):
                continue
            with contextlib.suppress(Exception):
                await conn.aclose()

    async def evict_connections(self, seen_generation: int, close: bool = True) -> None:
        """Retire every pooled connection, unless that already happened since *seen_generation*.

        Used after a request was cancelled mid-flight: httpcore frees its slot
        but never resets the h2 stream, and a connection that has leaked streams
        still looks healthy. Retiring marks the connection errored, which is
        what httpcore does itself on a network error: the pool stops handing it
        out and replaces it. A connection with streams still running is left to
        finish them; an idle one is closed, because an errored connection that
        stays in the pool holds its slot (and, with a small pool, blocks every
        later request). Connections that are not h2 are never touched. With
        ``close=False`` nothing is closed. The generation counter stops
        concurrent failures from retiring the pool repeatedly.
        """
        if seen_generation != self.generation:
            return
        self.generation += 1
        import httpcore

        for conn in self._pooled_connections():
            inner = getattr(conn, "_connection", None)
            # Only h2 connections multiplex streams that can leak. An HTTP/1.1
            # connection (an https server that did not negotiate h2) leaks
            # nothing on cancellation, so it is left alone, busy or not.
            if not isinstance(inner, httpcore.AsyncHTTP2Connection):
                continue
            inner._connection_error = True
            events = getattr(inner, "_events", None)
            if not close or (isinstance(events, dict) and events):
                continue  # streams still running on it finish on their own
            # Nothing in flight: close it so it frees its pool slot. Best
            # effort: the connection is being dropped anyway.
            with contextlib.suppress(Exception):
                await conn.aclose()

    async def aclose(self) -> None:
        async with contextlib.AsyncExitStack() as stack:
            stack.callback(self._detached.clear)
            stack.push_async_callback(self._close_detached, self._detached)
            for transport in reversed(self._transports):
                stack.push_async_callback(transport.aclose)

    @property
    def describe(self) -> str:
        mode = "h2c prior knowledge" if self._cleartext else "ALPN, h1 fallback"
        return f"httpx (HTTP/2, {mode})"


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def create_backend(config: "BenchmarkConfig", pool_limit: int) -> Backend:
    """Build the backend a config asks for.

    Raises:
        BackendUnavailableError: ``--http2`` was requested but httpx/h2 are not
            installed, or PYWRKR_DENY_PRIVATE_TARGETS is set (httpx cannot
            enforce it).
        ValueError: PYWRKR_DENY_PRIVATE_TARGETS has an unrecognised value.
    """
    if getattr(config, "http2", False):
        if deny_private_targets():
            # httpx has no public hook to check the address of a connection.
            raise BackendUnavailableError(f"{DENY_PRIVATE_ENV} does not support --http2")
        return HttpxBackend(config, pool_limit)
    return AiohttpBackend(config, pool_limit)


def http2_available() -> bool:
    """True when the optional HTTP/2 dependencies are importable."""
    try:
        _import_httpx()
    except BackendUnavailableError:
        return False
    return True
