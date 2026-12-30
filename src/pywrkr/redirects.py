"""Keep the run's custom headers on the origin they were meant for (#536).

With ``--follow-redirects`` the client library follows the chain, and the target
chooses where it leads. Both libraries repeat custom headers to a new host:
aiohttp drops only ``Authorization``, ``Cookie`` and ``Proxy-Authorization``,
httpx only ``Authorization`` and ``Cookie``. The hooks here run before every hop
and, once a hop leaves the scheme, host or port of the first request, remove the
caller's headers for the rest of the chain. Cookies are left to aiohttp; for httpx,
:func:`httpx_cookie_hook` does what aiohttp does.

Each redirect that leaves the origin this way is counted in
``WorkerStats.redirect_headers_withheld``, so the report can say so.

Both libraries prepare each redirected request. For HTTPX the backend sends it
explicitly so it can bound the response body at every hop.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterable, Mapping, MutableMapping
from contextvars import ContextVar
from typing import TYPE_CHECKING

import aiohttp
from aiohttp.client_reqrep import ClientRequest
from aiohttp.http import SERVER_SOFTWARE

if TYPE_CHECKING:
    from pywrkr.config import WorkerStats

# Never removed: Cookie (the library decides), and what frames the request and
# the WebSocket handshake. Content-Type describes a body that 307/308 sends again.
_KEPT = frozenset(
    {
        "cookie",
        "content-type",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "sec-websocket-key",
        "sec-websocket-version",
    }
)

# Restored when a custom value for one of these is removed: the values aiohttp
# itself sends, which depend on the codecs installed.
_AIOHTTP_DEFAULTS = {
    **{name.lower(): value for name, value in ClientRequest.DEFAULT_HEADERS.items()},
    "user-agent": SERVER_SOFTWARE,
}

#: Key of the chain in an httpx request's extensions, which redirects carry over.
HTTPX_CHAIN = "pywrkr_redirect_chain"

#: Key of the caller's own ``Cookie`` header there.
HTTPX_COOKIE = "pywrkr_cookie"


class RedirectChain:
    """One request and the redirects it leads to."""

    __slots__ = ("_names", "_stats", "_origin", "_left", "_authorization")

    def __init__(self, names: Iterable[str], stats: "WorkerStats | None" = None) -> None:
        self._names = tuple(names)
        self._stats = stats
        self._origin: "tuple | None" = None
        self._left = False
        self._authorization: "str | None" = None

    @property
    def left_origin(self) -> bool:
        """True once a redirect has left the origin of the first request."""
        return self._left

    def apply(
        self,
        origin: tuple,
        headers: MutableMapping[str, str],
        defaults: Mapping[str, str],
        host: "str | None" = None,
    ) -> None:
        """Edit the *headers* of the hop about to be sent to *origin*.

        *host* is the Host header of this hop, for a library that would keep a
        custom one; None leaves Host alone.
        """
        if self._origin is None:  # the first request: the caller's own target
            self._origin = origin
            if any(name.lower() == "authorization" for name in self._names):
                self._authorization = headers.get("Authorization")
            return
        # Once left, stays off: the other host picks the URL it sends us back to.
        if not self._left:
            if origin == self._origin:
                # aiohttp takes ws:// and http:// for two origins, and drops
                # this when a ws:// request is redirected to its own http:// URL.
                if self._authorization is not None:
                    headers.setdefault("Authorization", self._authorization)
                return
            self._left = True
            # Judged by what the caller sent, not by what is still in *headers*:
            # the library has already dropped Authorization and Cookie itself.
            withheld = any(
                name.lower() == "cookie" or name.lower() not in _KEPT for name in self._names
            )
            if withheld and self._stats is not None:
                self._stats.redirect_headers_withheld += 1
        for name in self._names:
            lowered = name.lower()
            if lowered in _KEPT or name not in headers:
                continue
            if lowered == "host":
                if host is not None:
                    headers[name] = host
                continue
            del headers[name]
            default = defaults.get(lowered)
            if default is not None:
                headers[name] = default


# ws_connect() takes no per-request middleware, so aiohttp's chain travels in a
# context variable instead.
_chain: "ContextVar[RedirectChain | None]" = ContextVar("pywrkr_redirect_chain", default=None)


@contextlib.asynccontextmanager
async def guard_redirects(
    header_names: Iterable[str], stats: "WorkerStats | None" = None
) -> AsyncIterator[None]:
    """Mark *header_names* as custom for the aiohttp request made inside."""
    token = _chain.set(RedirectChain(header_names, stats))
    try:
        yield
    finally:
        _chain.reset(token)


async def aiohttp_redirect_middleware(
    request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
) -> aiohttp.ClientResponse:
    """aiohttp client middleware; it runs once for every hop."""
    chain = _chain.get()
    if chain is not None:
        url = request.url
        scheme = {"ws": "http", "wss": "https"}.get(url.scheme, url.scheme)
        chain.apply(
            (scheme, url.raw_host, url.port),
            request.headers,
            _AIOHTTP_DEFAULTS,
            url.host_port_subcomponent,
        )
    return await handler(request)


def httpx_redirect_hook(defaults: Mapping[str, str]):
    """An httpx ``request`` event hook; *defaults* are the client's own headers."""

    async def hook(request) -> None:
        chain = request.extensions.get(HTTPX_CHAIN)
        if chain is not None:
            url = request.url
            # httpx has already set Host for the new origin.
            chain.apply((url.scheme, url.raw_host, url.port), request.headers, defaults)

    return hook


async def httpx_cookie_hook(request) -> None:
    """An httpx ``request`` event hook that sends the caller's cookies next to the jar's.

    httpx leaves its cookie store out of a request that has a ``Cookie`` header,
    and drops that header at a redirect (#666). So the header travels in the
    extensions, and *request* holds only the cookies of the store. As on aiohttp,
    the store wins for a name in both, and a redirect to another origin gets only
    the store's cookies. Must run after :func:`httpx_redirect_hook`.
    """
    own = request.extensions.get(HTTPX_COOKIE)
    chain = request.extensions.get(HTTPX_CHAIN)
    if own is None or (chain is not None and chain.left_origin):
        return
    stored = request.headers.get("Cookie")
    if stored:
        names = {_cookie_name(pair) for pair in stored.split(";")}
        kept = [pair.strip() for pair in own.split(";") if _cookie_name(pair) not in names]
        own = "; ".join([*filter(None, kept), stored])
    request.headers["Cookie"] = own


def _cookie_name(pair: str) -> str:
    return pair.partition("=")[0].strip()
