"""An httpcore connection pool that opens another HTTP/2 connection when one is full.

httpcore (1.0.9) calls an HTTP/2 connection available however many streams run on
it, and lets the surplus requests wait inside it. A run with ``-c`` above the
stream limit of a connection then never reaches ``-c``, and the wait is reported as
the target's latency (#964). This pool counts the requests on each connection.

Imported only with ``--http2``, because httpcore comes with that extra.
"""

import asyncio
from functools import partial
from typing import Any

import httpcore
from h2.settings import SettingCodes

#: The most streams httpcore runs on one connection, whatever the server allows.
#: Assumed for a connection until the server's SETTINGS frame has arrived.
_LOCAL_STREAM_LIMIT = 100

#: Failures that end the whole connection, not only the request that met them.
_CONNECTION_ERRORS = (
    httpcore.NetworkError,
    httpcore.TimeoutException,
    httpcore.RemoteProtocolError,
)


class _StreamSlots:
    """Takes the place of httpcore's semaphore once the server's limit is known.

    A lower limit applies at once. httpcore takes the lost slots back one by one
    while it holds the lock that every response needs, and lets waiting requests
    start in between, above the new limit.
    """

    def __init__(self, limit: int, used: int) -> None:
        self._limit = limit
        self._used = used
        self._waiting: "list[asyncio.Future[None]]" = []

    async def acquire(self) -> None:
        while self._used >= self._limit:
            waiter = asyncio.get_running_loop().create_future()
            self._waiting.append(waiter)
            try:
                await waiter
            finally:
                if waiter in self._waiting:
                    self._waiting.remove(waiter)
        self._used += 1

    async def release(self) -> None:
        self._used -= 1
        self._wake()

    def set_limit(self, limit: int) -> None:
        lowered, self._limit = limit < self._limit, limit
        self._wake(httpcore.ConnectionNotAvailable if lowered else None)

    def _wake(self, error: "type[Exception] | None" = None) -> None:
        # Each one looks again, or goes back to the pool for another connection.
        waiting, self._waiting = self._waiting, []
        for waiter in waiting:
            if waiter.done():
                continue
            if error is None:
                waiter.set_result(None)
            else:
                waiter.set_exception(error())


class _SharedReads:
    """Takes the place of the lock that httpcore holds while it reads from a connection.

    httpcore gives the lock to the waiting requests in turn. One whose answer is not
    there yet then waits for the network with the lock, and the requests behind it
    cannot take the answers that have already arrived. Here one request reads, and
    after each read every request that has something to do goes on at once.
    """

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self._receive = connection._receive_events
        self._reading = False
        # In order of arrival. The stream is None for one that waits to send its body.
        self._waiting: "dict[asyncio.Future[None], int | None]" = {}

    async def receive_events(self, request: Any, stream_id: "int | None" = None) -> None:
        """Read once, or wait until another request has read. httpcore calls this in a loop."""
        if not self._reading:
            await self._receive(request, stream_id)  # enters this object as its lock
            return
        turn = asyncio.get_running_loop().create_future()
        self._waiting[turn] = stream_id
        try:
            await turn
        except asyncio.CancelledError:
            if turn.done() and not turn.cancelled() and not self._reading:
                self._wake_others()  # it may have been the one to read next
            raise
        finally:
            self._waiting.pop(turn, None)

    async def __aenter__(self) -> None:
        self._reading = True

    async def __aexit__(self, *exc_info: Any) -> None:
        self._reading = False
        self._wake_others(everyone=exc_info[0] is not None)

    def _wake_others(self, everyone: bool = False) -> None:
        """Wake the requests that can go on, and one more to read next."""
        everyone = everyone or self._connection._connection_terminated is not None
        reader_found = False
        for turn, stream_id in list(self._waiting.items()):
            ready = everyone or stream_id is None or self._connection._events.get(stream_id)
            if not ready:
                if reader_found:
                    continue
                reader_found = True
            del self._waiting[turn]
            if not turn.done():
                turn.set_result(None)
            elif not ready:
                reader_found = False  # cancelled, so it will not read


def _share_reads(connection: Any) -> None:
    connection._read_lock = reads = _SharedReads(connection)
    connection._receive_events = reads.receive_events


class StreamAwareConnection(httpcore.AsyncHTTPConnection):
    """A connection that is available only while it has a free stream."""

    def __init__(self, origin_limits: "dict[tuple, int]", **options: Any) -> None:
        #: Requests the pool has given to this connection. Kept by the pool.
        self.assigned = 0
        # Stream limits seen in this run, shared by the connections of the pool.
        self._origin_limits = origin_limits
        origin = options["origin"]
        self._key = (origin.scheme, origin.host, origin.port)
        self._limit: "int | None" = None  # None until the connection is set up
        self._first_request: "asyncio.Event | None" = None
        self._setup_error: "Exception | None" = None
        self._inner: Any = None
        super().__init__(**options)

    @property
    def stream_limit(self) -> int:
        if self._limit is not None:
            return self._limit
        return self._origin_limits.get(self._key, _LOCAL_STREAM_LIMIT)

    # httpcore sets _connection when the socket is open and the protocol is known.
    @property
    def _connection(self) -> Any:
        return self._inner

    @_connection.setter
    def _connection(self, inner: Any) -> None:
        self._inner = inner
        if isinstance(inner, httpcore.AsyncHTTP2Connection):
            self._watch_settings(inner)
            _share_reads(inner)
        elif inner is not None:
            self._set_limit(1)  # HTTP/1.1

    def _watch_settings(self, inner: Any) -> None:
        slots: "_StreamSlots | None" = None

        async def settings_changed(event: Any) -> None:
            nonlocal slots
            change = event.changed_settings.get(SettingCodes.MAX_CONCURRENT_STREAMS)
            if change is not None:
                # Like httpcore, do not stop at a limit of 0.
                limit = max(1, min(change.new_value, _LOCAL_STREAM_LIMIT))
            elif slots is None:
                # No limit in the first frame means no limit, as Node.js does it.
                # httpcore would stay at the one stream that it starts with.
                limit = _LOCAL_STREAM_LIMIT
            else:
                return
            if slots is None:
                slots = inner._max_streams_semaphore = _StreamSlots(limit, len(inner._events))
            else:
                slots.set_limit(limit)
            inner._max_streams = limit
            self._set_limit(limit)

        inner._receive_remote_settings_change = settings_changed

    def _set_limit(self, limit: int) -> None:
        self._limit = self._origin_limits[self._key] = limit
        if self._first_request is not None:
            self._first_request.set()

    def is_available(self) -> bool:
        return self.assigned < self.stream_limit and super().is_available()

    def is_idle(self) -> bool:
        # A new HTTP/2 connection calls itself idle until its first request starts.
        # With keepalive off the pool would close it under that request.
        return self.assigned == 0 and super().is_idle()

    async def handle_async_request(self, request: httpcore.Request) -> httpcore.Response:
        # One request sets the connection up and reads the server's limit. The
        # others wait for that, because httpcore does not let go of a request
        # that waits for a stream.
        while self._limit is None:
            if self._first_request is None:
                self._first_request = done = asyncio.Event()
                try:
                    return await super().handle_async_request(request)
                except _CONNECTION_ERRORS as exc:
                    if self._limit is None and self._inner is not None:
                        self._setup_error = exc
                    raise
                finally:
                    # If it could not connect or was cancelled, another one takes over.
                    self._first_request = None
                    done.set()
            await self._first_request.wait()
            if self._setup_error is not None:
                raise type(self._setup_error)(*self._setup_error.args)
        if self.assigned > self._limit:
            # Given to this connection before its limit was known. The pool counts
            # again at once, so only the surplus moves to another connection.
            raise httpcore.ConnectionNotAvailable()
        return await super().handle_async_request(request)


class StreamAwarePool(httpcore.AsyncConnectionPool):
    """A pool of :class:`StreamAwareConnection`. It has no proxy support."""

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self._origin_limits: "dict[tuple, int]" = {}

    def create_connection(self, origin: httpcore.Origin) -> httpcore.AsyncConnectionInterface:
        return StreamAwareConnection(
            self._origin_limits,
            origin=origin,
            ssl_context=self._ssl_context,
            keepalive_expiry=self._keepalive_expiry,
            http1=self._http1,
            http2=self._http2,
            network_backend=self._network_backend,
        )

    def _assign_requests_to_connections(self) -> Any:
        """Count the requests of each connection, then let httpcore assign the queued ones.

        httpcore calls this whenever a request comes, ends or loses its connection.
        """
        taken = []
        connections: Any = self._connections  # typed as httpcore's interface
        requests: Any = self._requests
        for connection in connections:
            connection.assigned = 0
        for pool_request in requests:
            if pool_request.connection is None:
                # A plain attribute: the count has to follow within the same call.
                pool_request.assign_to_connection = partial(_assign, pool_request)
            else:
                # Also a connection that has left the pool with requests on it.
                pool_request.connection.assigned = 0
                taken.append(pool_request.connection)
        for connection in taken:
            connection.assigned += 1
        return super()._assign_requests_to_connections()


def _assign(pool_request: Any, connection: Any) -> None:
    del pool_request.assign_to_connection  # it refers to the request itself
    connection.assigned += 1
    pool_request.assign_to_connection(connection)
