"""WebSocket benchmarking: ``ws://`` and ``wss://`` targets.

A request/response benchmarker cannot see what matters about a WebSocket
service. The interesting load characteristics are a connection storm (a
thousand sockets opening at once), the number of sockets a server can hold
open, and how long a message takes to come back on a socket that is already
established — none of which is a request rate.

So the shape of the run is different: sockets are long-lived, opened once and
held for the duration, and the work happens *on* them. What is deliberately not
different is everything downstream. WebSocket runs produce an ordinary
:class:`~pywrkr.config.WorkerStats`, so percentiles, ``--threshold``, the exit
code contract, ``--json``, the HTML report, ``pywrkr compare`` and the
OTel/Prometheus exporters all work without knowing this module exists.

Two mappings make that work, and both are stated in the results file rather
than left for the reader to infer (see ``websocket.latency_metric`` and
``websocket.primary_metric``):

* **Latency** is the message round-trip time when ``--ws-expect-reply`` is set,
  and the handshake time otherwise. That is the number a ``p95 < 100ms``
  threshold is about in each case.
* **A "request"** is a message sent when there are messages to send, and a
  completed handshake otherwise — so ``requests_per_sec`` is message
  throughput for a messaging run and connection throughput for a
  connection-storm run.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import aiohttp

from pywrkr.backends import create_cookie_jar, create_redirect_refusal_trace
from pywrkr.config import (
    DEFAULT_WS_CLOSE_TIMEOUT,
    WS_SCHEMES,
    BenchmarkConfig,
    Interrupt,
    WorkerStats,
    WsStats,
    _count_second,
    _relay_interrupt,
    fit_rps_per_second,
    loggable_url,
    merge_stats,
    merge_ws_stats,
    rps_slot_duration,
)
from pywrkr.netguard import socket_factory_for_env
from pywrkr.redirects import aiohttp_redirect_middleware, guard_redirects
from pywrkr.reporting import (
    started_at_now,
    ws_results_section,  # noqa: F401 -- re-exported, see __all__
)
from pywrkr.request_headers import build_request_headers
from pywrkr.run_lifecycle import (
    finish_cleanup,
    finish_run,
    report_crashes,
    run_with_own_interrupt,
)
from pywrkr.status_keys import status_code_key, status_label

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Coroutine

    from pywrkr.config import WebSocketConfig

logger = logging.getLogger(__name__)

__all__ = [
    "WS_SCHEMES",
    "WsStats",
    "connection_start_times",
    "is_websocket_url",
    "merge_ws_stats",
    "WsStepOutcome",
    "execute_ws_step",
    "run_websocket_benchmark",
    "ws_results_section",
]

#: Handshake status recorded on a successful upgrade, so ``status_codes`` in the
#: results says something true rather than being empty.
_SWITCHING_PROTOCOLS = 101


def is_websocket_url(url: str) -> bool:
    """True when *url* should be benchmarked as a WebSocket."""
    return urlparse(url).scheme in WS_SCHEMES


def connection_start_times(count: int, ramp_up: float) -> list[float]:
    """Offsets, in seconds from start, at which each socket should connect.

    With ``--ramp-up`` this is what turns "open 500 sockets" into a connection
    storm of a stated shape rather than an instantaneous thundering herd. The
    last socket starts at exactly *ramp_up*, so the ramp takes the time asked
    for instead of finishing one slot early.
    """
    if count <= 0:
        return []
    if ramp_up <= 0 or count == 1:
        return [0.0] * count
    step = ramp_up / (count - 1)
    return [i * step for i in range(count)]


class _Fleet:
    """Shared state across the sockets of one run."""

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0

    def opened(self) -> None:
        self.active += 1
        self.peak = max(self.peak, self.active)

    def closed(self) -> None:
        self.active = max(self.active - 1, 0)


def _build_ssl_context(config: BenchmarkConfig) -> "ssl.SSLContext | None":
    """TLS settings for ``wss://``, honouring --ssl-verify and --ca-bundle.

    Shares :func:`pywrkr.backends.ssl_context_from` with the HTTPS path so a
    ``wss://`` run trusts and verifies exactly what an ``https://`` run does.
    """
    from pywrkr.backends import ssl_context_from

    return ssl_context_from(config.ssl_config)


#: How long a message in flight when the run stops may still wait for its reply.
#: An HTTP request gets the same second after the deadline (_calc_effective_timeout).
_STOP_REPLY_SECONDS = 1.0


#: Frames that aiohttp answers itself.
_CONTROL_FRAMES = (aiohttp.WSMsgType.PING, aiohttp.WSMsgType.PONG)


class _ReplyWaiter:
    """Bounded reads on one socket, cut short when the run stops.

    The read runs in the caller's task, because a task for each reply costs half
    the message rate of a fast server.
    """

    def __init__(self, ws: "aiohttp.ClientWebSocketResponse[Any]", stop: asyncio.Event) -> None:
        self._ws = ws
        self._stop = stop
        self._limit: "asyncio.Timeout | None" = None
        self._grace = 0.0

    async def receive(self, timeout: float, grace: float = 0.0) -> "aiohttp.WSMessage | None":
        """Read one frame, or return None after *timeout*.

        Once the run stops, the wait lasts at most *grace* seconds more.
        """
        self._grace = grace
        if self._stop.is_set():
            timeout = min(timeout, grace)
        try:
            async with asyncio.timeout(timeout) as self._limit:
                return await self._ws.receive()
        except asyncio.TimeoutError:
            return None
        finally:
            self._limit = None

    def has_buffered_frame(self) -> bool:
        """Whether a frame for the caller has already arrived.

        aiohttp has no public way to ask. A read that finds nothing is no
        substitute: it costs half the message rate of a fast server, and after
        it aiohttp no longer waits for the peer's close frame. So a buffered
        ping or pong, which ``receive`` does not return, does not count.
        """
        buffered = getattr(getattr(self._ws, "_reader", None), "_buffer", ())
        return any(entry[0].type not in _CONTROL_FRAMES for entry in buffered)

    async def watch_stop(self) -> None:
        """Shorten the read in progress when the run stops."""
        await self._stop.wait()
        limit = self._limit
        if limit is None or limit.expired():
            return
        end = asyncio.get_running_loop().time() + self._grace
        when = limit.when()
        if when is None or end < when:
            limit.reschedule(end)


async def _drain_reply(
    replies: _ReplyWaiter,
    stats: WorkerStats,
    ws_stats: WsStats,
    timeout: float,
) -> "float | None":
    """Wait for the reply to the message just sent.

    Returns the seconds it took, or None when there was none in time. The message
    is then counted as one error, and the late reply gets one more *timeout* to
    arrive, so that it is not taken for the reply to the next message. After that
    the reply is treated as lost.
    """
    started = time.monotonic()
    msg = await replies.receive(timeout, _STOP_REPLY_SECONDS)
    if msg is not None:
        elapsed = time.monotonic() - started
        return elapsed if _account_message(msg, stats, ws_stats) else None

    ws_stats.reply_timeouts += 1
    stats.errors += 1
    stats.error_types["ws_reply_timeout"] += 1
    late = await replies.receive(timeout)
    if late is not None and _account_message(late, stats, ws_stats, already_counted=True):
        ws_stats.unexpected_replies += 1
    return None


#: How long to look for an already-buffered close frame after a send failure.
_RESYNC_POLL_SECONDS = 0.01


async def _drain_buffered(
    ws: "aiohttp.ClientWebSocketResponse[Any]",
    stats: WorkerStats,
    ws_stats: WsStats,
) -> int:
    """Consume every frame already waiting, returning how many. -1 if the socket ended.

    A peer close can also cause a send failure. Check for its close frame
    so the same failure is not charged twice.
    """
    drained = 0
    while True:
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=_RESYNC_POLL_SECONDS)
        except asyncio.TimeoutError:
            return drained
        if not _account_message(msg, stats, ws_stats):
            return -1
        drained += 1


def _account_message(
    msg: aiohttp.WSMessage,
    stats: WorkerStats,
    ws_stats: WsStats,
    expected_close: bool = False,
    *,
    already_counted: bool = False,
) -> bool:
    """Count one received frame. Returns False when the socket has ended.

    *expected_close* is set once this side has decided to shut down. Without
    it the CLOSE frame that our own ``close()`` produces would be counted as a
    dropped connection and an error -- every clean run would end by reporting
    one failure per socket. When *already_counted* is set, the outstanding
    send has already failed with a timeout. Keep the close telemetry without
    charging that message a second error.
    """
    if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
        payload = msg.data
        size = len(payload.encode() if isinstance(payload, str) else payload)
        ws_stats.messages_received += 1
        ws_stats.bytes_received += size
        stats.total_bytes += size
        return True
    if msg.type is aiohttp.WSMsgType.ERROR:
        if not already_counted:
            stats.errors += 1
            stats.error_types["ws_transport_error"] += 1
        return False
    # CLOSE / CLOSED / CLOSING.
    if expected_close:
        # This side asked for the close. When a reader is running concurrently
        # with close(), whichever of the two reads the peer's CLOSE frame
        # first is the only one that sees its code -- so record it here rather
        # than lose it to the race.
        data = getattr(msg, "data", None)
        if isinstance(data, int) and not isinstance(data, bool):
            ws_stats.record_close(data)
        return False
    # The peer went away on its own, which is a dropped connection.
    ws_stats.connections_dropped += 1
    ws_stats.record_close(getattr(msg, "data", None))
    if not already_counted:
        stats.errors += 1
        stats.error_types["ws_closed_by_peer"] += 1
    return False


async def _count_send_failure(
    ws: "aiohttp.ClientWebSocketResponse[Any]",
    exc: Exception,
    reader: "asyncio.Task[bool] | None",
    stats: WorkerStats,
    ws_stats: WsStats,
    timeout: float,
) -> None:
    """Count a socket whose send failed, unless the read side already counts it.

    A peer that closes is seen by both sides. The read side is asked first,
    because only it gets the close code.
    """
    if reader is None:
        counted = await _drain_buffered(ws, stats, ws_stats) < 0
    else:
        done, _ = await asyncio.wait({reader}, timeout=timeout)
        counted = (
            bool(done) and not reader.cancelled() and reader.exception() is None and reader.result()
        )
    if not counted:
        ws_stats.connections_dropped += 1
        stats.errors += 1
        stats.error_types[f"ws_send_{type(exc).__name__}"] += 1


async def _close_socket(
    ws: "aiohttp.ClientWebSocketResponse[Any]", ws_stats: WsStats, timeout: float
) -> None:
    """Close with a close frame, not by dropping the transport.

    A benchmark that walks away from a thousand sockets leaves the server
    holding a thousand half-open connections, which poisons whatever is
    measured next against the same host.
    """
    if ws.closed:
        return
    # close() writes the frame before it waits for the answer, so the frame is
    # sent whether or not the peer ever acknowledges it. Counting it here and
    # the missing acknowledgement separately is the difference between "we
    # leaked sockets" and "that server never answers a close".
    ws_stats.close_frames_sent += 1
    try:
        await asyncio.wait_for(ws.close(), timeout=timeout)
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as exc:
        ws_stats.close_unacked += 1
        logger.debug("Close handshake did not complete: %s", exc)
        return
    # close() also returns normally when the transport fails while it waits
    # for the answer: aiohttp swallows the error and stamps ABNORMAL_CLOSURE.
    # 1006 is never sent on the wire (RFC 6455 7.4.1), so it always means no
    # close frame came back.
    if ws.close_code == aiohttp.WSCloseCode.ABNORMAL_CLOSURE:
        ws_stats.close_unacked += 1
        logger.debug("Close handshake did not complete: %s", ws.exception())
    else:
        ws_stats.record_close(ws.close_code)


def _record_handshake_failure(exc: BaseException, stats: WorkerStats, ws_stats: WsStats) -> None:
    ws_stats.connections_failed += 1
    stats.errors += 1
    if isinstance(exc, aiohttp.WSServerHandshakeError):
        # An auth failure or a wrong path shows up as the HTTP status the
        # server refused the upgrade with, which is what makes it diagnosable.
        stats.status_codes[status_code_key(exc.status)] += 1
        stats.error_types[f"ws_handshake_{status_label(exc.status)}"] += 1
    elif isinstance(exc, asyncio.TimeoutError):
        stats.error_types["ws_handshake_timeout"] += 1
    else:
        stats.error_types[f"ws_{type(exc).__name__}"] += 1


async def _connect_until_stopped(
    connect: "Coroutine[Any, Any, aiohttp.ClientWebSocketResponse[Any]]",
    timeout: float,
    stop: asyncio.Event,
    close_timeout: float = DEFAULT_WS_CLOSE_TIMEOUT,
) -> "aiohttp.ClientWebSocketResponse[Any] | None":
    """Open the socket, or return None if the run stops first.

    A socket that opens later is outside the measured time: it would count as a
    connection, and in the peak, of a run that was already over (#667).
    """
    # Keep the actual handshake task: cancelling a wait_for wrapper can lose
    # the socket if connect finishes while handling cancellation.
    task = asyncio.create_task(connect)
    handed_off = False
    try:
        async with asyncio.timeout(timeout):
            await _first_of(stop.wait(), task)
        if not task.done():
            return None
        # A completed rejection still counts even if stop fired in the same turn.
        ws = task.result()
        if stop.is_set():
            return None
        handed_off = True
        return ws
    finally:
        if not handed_off:
            await _discard_handshake(task, close_timeout)


async def _discard_handshake(
    task: "asyncio.Task[aiohttp.ClientWebSocketResponse[Any]]", close_timeout: float
) -> None:
    """Drain an abandoned handshake and close any socket it produced."""
    task.cancel()
    # A second signal can cancel the worker during this wait. Don't forward
    # it to the handshake and lose its result (#887).
    cancelled = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            cancelled = exc
    if not task.cancelled() and task.exception() is None:
        # On forced shutdown let aiohttp send the close frame, then interrupt
        # its wait for the peer's reply on the next event loop turn.
        worker = asyncio.current_task()
        forced = worker is not None and worker.cancelling()
        with contextlib.suppress(Exception):
            # aiohttp restarts its own timeout on each incoming data frame.
            async with asyncio.timeout(0 if forced else close_timeout):
                await task.result().close()
    if cancelled is not None:
        raise cancelled


async def _socket_worker(
    session: aiohttp.ClientSession,
    url: str,
    config: BenchmarkConfig,
    ws_config: "WebSocketConfig",
    stats: WorkerStats,
    ws_stats: WsStats,
    fleet: _Fleet,
    stop: asyncio.Event,
    start_delay: float,
    ssl_ctx: "ssl.SSLContext | bool | None",
    run_start: float | None = None,
) -> None:
    """Hold one socket open for the run, sending and counting messages.

    *run_start* is the shared run start for ``rps_per_second``.
    """
    if run_start is None:
        run_start = time.monotonic()
    ws_stats.latency_metric = "rtt" if ws_config.expect_reply else "handshake"
    ws_stats.primary_metric = "messages" if ws_config.messages else "connections"

    if start_delay > 0:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=start_delay)
        if stop.is_set():
            return

    attempts = 0
    while not stop.is_set():
        attempts += 1
        if attempts > 1:
            ws_stats.reconnects += 1
        await _run_one_connection(
            session, url, config, ws_config, stats, ws_stats, fleet, stop, ssl_ctx, run_start
        )
        if stop.is_set() or not ws_config.reconnect:
            return
        # Before every reconnect, not only after a refused upgrade: a server that
        # accepts and then closes would otherwise be flooded with handshakes.
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=ws_config.reconnect_delay)


async def _run_one_connection(
    session: aiohttp.ClientSession,
    url: str,
    config: BenchmarkConfig,
    ws_config: "WebSocketConfig",
    stats: WorkerStats,
    ws_stats: WsStats,
    fleet: _Fleet,
    stop: asyncio.Event,
    ssl_ctx: "ssl.SSLContext | bool | None",
    run_start: float | None = None,
) -> bool:
    """One connect/use/close cycle. Returns True if the handshake succeeded."""
    if run_start is None:
        run_start = time.monotonic()
    kwargs: dict[str, Any] = {
        # Basic auth and cookies included, as for an HTTP request.
        "headers": build_request_headers(config) or None,
        "timeout": aiohttp.ClientWSTimeout(ws_close=ws_config.close_timeout),
        "autoping": True,
        "max_msg_size": ws_config.max_message_size,
    }
    if ws_config.subprotocols:
        kwargs["protocols"] = tuple(ws_config.subprotocols)
    if ws_config.ping_interval:
        kwargs["heartbeat"] = ws_config.ping_interval
    if ssl_ctx is not None:
        kwargs["ssl"] = ssl_ctx

    started = time.monotonic()
    try:
        async with guard_redirects(kwargs["headers"] or (), stats):
            ws = await _connect_until_stopped(
                session.ws_connect(url, **kwargs), config.timeout_sec, stop, ws_config.close_timeout
            )
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
        _record_handshake_failure(exc, stats, ws_stats)
        return False
    except asyncio.CancelledError:
        # Two signals at once: the second one got here before the stop did.
        ws_stats.connections_unfinished += 1
        raise
    if ws is None:
        ws_stats.connections_unfinished += 1
        return False

    handshake = time.monotonic() - started
    ws_stats.connections_opened += 1
    ws_stats.handshake_latencies.append(handshake)
    stats.status_codes[_SWITCHING_PROTOCOLS] += 1
    fleet.opened()
    if ws_stats.primary_metric == "connections":
        stats.total_requests += 1
        _count_second(stats.rps_per_second, time.monotonic(), run_start)
    if ws_stats.latency_metric == "handshake":
        _record_latency(stats, handshake)

    # A socket that sends and waits for each reply reads inline; anything else
    # gets a dedicated reader so incoming frames are counted (and the socket
    # drained) even when nothing is being sent. See _receive_loop for why that
    # reader is never cancelled.
    reader: "asyncio.Task[bool] | None" = None
    shutdown = asyncio.Event()
    send_counted = asyncio.Event()
    propagate_reader_error = False
    send_error: "Exception | None" = None
    try:
        if ws_config.expect_reply:
            send_error = await _send_loop(ws, ws_config, stats, ws_stats, stop, run_start)
        else:
            reader = asyncio.create_task(_receive_loop(ws, stats, ws_stats, shutdown, send_counted))
            if ws_config.messages:
                send_error = await _send_loop(ws, ws_config, stats, ws_stats, stop, run_start)
            else:
                # Wait for the run to end *or* the socket to die. Waiting only
                # on the stop event would leave a slot parked and idle for the
                # rest of the run after the peer hung up, and --ws-reconnect
                # would never fire.
                await _first_of(stop.wait(), reader)
        # Before shutdown is set: the peer ended this socket, not this side.
        if send_error is not None:
            await _count_send_failure(
                ws, send_error, reader, stats, ws_stats, ws_config.close_timeout
            )
            send_counted.set()
        else:
            # Never replace a send failure or a cancellation with a reader error.
            propagate_reader_error = True
    finally:
        shutdown.set()
        close_finished = False
        try:
            await _close_socket(ws, ws_stats, ws_config.close_timeout)
            close_finished = True
            await _drain_reader(
                reader, ws_config.close_timeout, propagate_error=propagate_reader_error
            )
        except asyncio.CancelledError:
            # Cancellation during drain leaves the close result intact.
            if not close_finished:
                ws_stats.close_unacked += 1
            if reader is not None:
                reader.cancel()
                await asyncio.wait({reader})
                if not reader.cancelled():
                    reader.exception()
            raise
        finally:
            fleet.closed()
    return True


def _record_latency(stats: WorkerStats, value: float) -> None:
    stats.record_latency(value)


async def _first_of(waiter, task: "asyncio.Task") -> None:
    """Return when either the awaitable or the already-running task finishes."""
    pending_waiter = asyncio.ensure_future(waiter)
    try:
        await asyncio.wait({pending_waiter, task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if not pending_waiter.done():
            pending_waiter.cancel()
            # Only the waiter was cancelled here. Let caller cancellation propagate.
            await asyncio.wait({pending_waiter})


async def _drain_reader(
    reader: "asyncio.Task | None", timeout: float, *, propagate_error: bool = True
) -> None:
    """Join the reader after close, keeping caller and reader cancellation distinct."""
    if reader is None:
        return
    done, _ = await asyncio.wait({reader}, timeout=timeout)
    if not done:
        reader.cancel()
        await asyncio.wait({reader})
    if not reader.cancelled():
        if propagate_error:
            reader.result()
        else:
            # The reader may have failed after the send was already counted.
            reader.exception()


async def _send_loop(
    ws: "aiohttp.ClientWebSocketResponse[Any]",
    ws_config: "WebSocketConfig",
    stats: WorkerStats,
    ws_stats: WsStats,
    stop: asyncio.Event,
    run_start: float | None = None,
) -> "Exception | None":
    """Send payloads on a schedule, optionally timing each reply.

    Returns the error of a send that failed, for the caller to count.
    """
    if run_start is None:
        run_start = time.monotonic()
    replies = _ReplyWaiter(ws, stop)
    watcher = asyncio.create_task(replies.watch_stop())
    index = 0
    reply_lost = False
    try:
        while not stop.is_set():
            # A frame that came before the next message is sent cannot answer it:
            # a greeting, a push, or a reply whose message was given up. If it
            # stayed, every later round trip would be timed against it.
            while ws_config.expect_reply and (reply_lost or replies.has_buffered_frame()):
                early = await replies.receive(0)
                if early is None:
                    break
                if not _account_message(early, stats, ws_stats):
                    return None
                ws_stats.unexpected_replies += 1
                if stop.is_set():  # a peer that never pauses must not hold up the end
                    return None

            payload = ws_config.messages[index % len(ws_config.messages)]
            index += 1
            try:
                await ws.send_str(payload)
            except (aiohttp.ClientError, OSError, RuntimeError) as exc:
                return exc
            ws_stats.messages_sent += 1
            ws_stats.bytes_sent += len(payload.encode())
            stats.total_requests += 1
            _count_second(stats.rps_per_second, time.monotonic(), run_start)

            if ws_config.expect_reply:
                rtt = await _drain_reply(replies, stats, ws_stats, ws_config.reply_timeout)
                reply_lost = rtt is None
                if rtt is not None:
                    ws_stats.rtt_latencies.append(rtt)
                    _record_latency(stats, rtt)
                elif ws.closed:
                    return None

            if ws_config.message_interval <= 0:
                # Flat-out send loop: yield so the receive path and the stop event
                # get a turn instead of starving inside a tight coroutine.
                await asyncio.sleep(0)
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=ws_config.message_interval)
        return None
    finally:
        watcher.cancel()


async def _receive_loop(
    ws: "aiohttp.ClientWebSocketResponse[Any]",
    stats: WorkerStats,
    ws_stats: WsStats,
    shutdown: "asyncio.Event | None" = None,
    send_counted: "asyncio.Event | None" = None,
) -> bool:
    """Read until the socket ends, counting everything that arrives.

    Deliberately unbounded: it is stopped by *closing* the socket, never by
    cancelling or timing out the read. aiohttp stamps ``ABNORMAL_CLOSURE``
    (1006) on any ``receive()`` that is cancelled or times out, so a polling
    loop would report every clean shutdown as an abnormal one -- and, worse,
    can lose a partially-read frame. ``close()`` wakes a pending ``receive()``
    through aiohttp's own close-wait, which is the supported way out.

    Returns True if the end of the socket was counted as an error.
    """
    while True:
        msg = await ws.receive()
        expected = shutdown is not None and shutdown.is_set()
        # An ERROR frame can arrive during close, after the send timeout.
        counted = send_counted is not None and send_counted.is_set()
        if not _account_message(
            msg, stats, ws_stats, expected_close=expected, already_counted=counted
        ):
            return not counted and (msg.type is aiohttp.WSMsgType.ERROR or not expected)


async def run_websocket_benchmark(
    config: BenchmarkConfig,
    *,
    install_signal_handlers: bool = True,
    quiet: "bool | None" = None,
    interrupt: "Interrupt | None" = None,
) -> tuple[WorkerStats, int]:
    """Run a WebSocket benchmark and return merged stats with an exit code.

    Mirrors :func:`pywrkr.workers.run_benchmark`: same return contract, same
    threshold/baseline/export gates, same exit codes, and the same handling of
    SIGINT/SIGTERM (report, mark ``interrupted``, exit 130). The first signal
    abandons pending handshakes and closes the sockets; a second one also stops
    waiting for the peers' close frames.
    """
    if interrupt is None:
        return await run_with_own_interrupt(
            lambda own: run_websocket_benchmark(
                config, install_signal_handlers=False, quiet=quiet, interrupt=own
            ),
            install_signal_handlers=install_signal_handlers,
        )

    ws_config = config.websocket
    if ws_config is None:  # pragma: no cover - the CLI always supplies one
        from pywrkr.config import WebSocketConfig

        ws_config = WebSocketConfig()
    quiet = config._quiet if quiet is None else quiet

    stop = asyncio.Event()

    count = max(config.connections, 1)
    all_stats = [WorkerStats() for _ in range(count)]
    all_ws_stats = [WsStats() for _ in range(count)]
    fleet = _Fleet()
    delays = connection_start_times(count, config.ramp_up)
    # A followed redirect can lead from ws to a TLS address.
    uses_tls = urlparse(config.url).scheme == "wss" or config.follow_redirects
    ssl_ctx = _build_ssl_context(config) if uses_tls else None

    connector = aiohttp.TCPConnector(
        limit=0,
        ssl=ssl_ctx if ssl_ctx is not None else True,
        socket_factory=socket_factory_for_env(),
    )
    # One session per socket: each is a client of its own, with its own cookies.
    # ws_connect() follows redirects on its own; refuse them unless asked.
    sessions = [
        aiohttp.ClientSession(
            connector=connector,
            connector_owner=False,
            cookie_jar=create_cookie_jar(config),
            trace_configs=None if config.follow_redirects else [create_redirect_refusal_trace()],
            middlewares=(aiohttp_redirect_middleware,) if config.follow_redirects else (),
        )
        for _ in range(count)
    ]
    stop_stamp: list[float] = []
    # Every task of this run. All have ended before the sessions are closed.
    owned: "list[asyncio.Task[None]]" = []
    interrupted = False
    start_time = time.monotonic()
    started_at = started_at_now()
    try:
        owned.append(asyncio.create_task(_relay_interrupt(interrupt, stop)))
        tasks = [
            asyncio.create_task(
                _socket_worker(
                    sessions[i],
                    config.url,
                    config,
                    ws_config,
                    all_stats[i],
                    all_ws_stats[i],
                    fleet,
                    stop,
                    delays[i],
                    ssl_ctx,
                    start_time,
                )
            )
            for i in range(count)
        ]
        owned += tasks
        owned.append(asyncio.create_task(_run_timer(config, stop)))
        owned.append(asyncio.create_task(_stamp_when_stopped(stop, stop_stamp)))
        owned.append(asyncio.create_task(_cancel_when_forced(interrupt, tasks)))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        end_time = time.monotonic()
        # Read before stop.set(): the run's timer sets it too, and reaching -d is
        # not an interrupt.
        interrupted = interrupt.interrupted.is_set()
    finally:
        stop.set()
        # Also when the caller cancels this run, and even if it does so again.
        await finish_cleanup(_end_run(owned, sessions, connector), logger)

    crashed_workers = report_crashes(results, "Socket", logger)

    # Load ended when the stop event fired; anything after that is teardown.
    # Falls back to the gather time for a run that ended because every socket
    # finished on its own (a target that refuses every handshake, say).
    duration = (stop_stamp[0] if stop_stamp else end_time) - start_time
    merged = merge_stats(all_stats)
    merged.crashed_workers = crashed_workers
    merged.rps_per_second = fit_rps_per_second(
        merged.rps_per_second, rps_slot_duration(config.duration, duration)
    )
    merged_ws = merge_ws_stats(all_ws_stats)
    merged_ws.peak_concurrent = fleet.peak
    merged.ws = merged_ws
    # A run that ended before any answer came has measured nothing either.
    no_socket_opened = merged_ws.connections_opened == 0 and (
        merged_ws.connections_failed > 0 or merged_ws.connections_unfinished > 0
    )

    if merged_ws.connections_failed:
        text = (
            f"No WebSocket to {loggable_url(config.url)} opened: "
            f"{merged_ws.connections_failed} handshake(s) failed; exiting non-zero."
        )
    elif interrupted:
        text = ""  # the handshakes were cut off, which says nothing about the target
    else:
        text = (
            f"No WebSocket opened: {merged_ws.connections_unfinished} handshake(s) "
            "had no answer when the run ended."
        )
    exit_code = await finish_run(
        merged,
        duration,
        count,
        config,
        start_time=start_time,
        started_at=started_at,
        interrupted=interrupted,
        quiet=quiet,
        # Not all_requests_failed: a run where some sockets opened is not a
        # failed run, and one where every handshake failed is.
        nothing_worked=no_socket_opened,
        nothing_worked_text=text,
    )

    return merged, exit_code


async def _end_run(
    owned: "list[asyncio.Task[None]]",
    sessions: "list[aiohttp.ClientSession]",
    connector: aiohttp.TCPConnector,
) -> None:
    """End every task of a run, then close what the tasks were using."""
    for task in owned:
        task.cancel()
    # A socket's crash is reported from the run's own results, not from here.
    await asyncio.gather(*owned, return_exceptions=True)
    try:
        for session in sessions:
            await session.close()
    finally:
        await connector.close()


async def _run_timer(config: BenchmarkConfig, stop: asyncio.Event) -> None:
    """Stop the run once the requested duration has elapsed."""
    duration = config.duration
    if duration is None or duration <= 0:
        return
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=duration)
    stop.set()


async def _cancel_when_forced(interrupt: "Interrupt", tasks: "list[asyncio.Task[None]]") -> None:
    """End every socket at once on a second signal."""
    await interrupt.force.wait()
    for task in tasks:
        task.cancel()


async def _stamp_when_stopped(stop: asyncio.Event, stamp: list[float]) -> None:
    """Record when load stopped, which is not when the run finished.

    Closing a socket properly means waiting for the peer's close frame, and a
    server that is busy pushing may take seconds to send one. That teardown is
    not load: counting it would stretch the reported duration and deflate every
    rate derived from it.
    """
    await stop.wait()
    stamp.append(time.monotonic())


# ---------------------------------------------------------------------------
# Scenario `ws:` steps
# ---------------------------------------------------------------------------


@dataclass
class WsStepOutcome:
    """What one scenario ``ws:`` step did."""

    ok: bool
    latency: float = 0.0
    error: "str | None" = None
    #: Text of the message that satisfied ``expect_message_contains``, so the
    #: step's ``extract`` rules have something to run against.
    body: bytes = b""
    #: The reply phase completed, but the reader counted an error during hold.
    hold_failed: bool = False
    #: The worker was cancelled after the step was over, while its socket closed.
    #: The step counts; the worker must stop.
    cancelled: bool = False


async def _receive_during_hold(
    ws: "aiohttp.ClientWebSocketResponse[Any]",
    stats: WorkerStats,
    ws_stats: WsStats,
    shutdown: asyncio.Event,
) -> bool:
    """Count a failed hold here so joining the reader cannot raise it again."""
    try:
        return await _receive_loop(ws, stats, ws_stats, shutdown)
    except (aiohttp.ClientError, OSError, RuntimeError):
        if shutdown.is_set():
            # Our own close woke the reader after the step ended.
            return False
        ws_stats.connections_dropped += 1
        stats.errors += 1
        stats.error_types["ws_transport_error"] += 1
        return True


async def execute_ws_step(
    session: "aiohttp.ClientSession",
    url: str,
    headers: dict[str, str],
    *,
    send: "str | None",
    expect_contains: "str | None",
    hold: float,
    timeout: float,
    stats: WorkerStats,
    ws_stats: WsStats,
    stop: "asyncio.Event | None" = None,
    ssl_context: "ssl.SSLContext | None" = None,
) -> WsStepOutcome:
    """Run one WebSocket step of a scenario and report what happened.

    The step's latency is the whole thing -- handshake, send, and the wait for
    the expected reply -- because that is what the user of a "subscribe and get
    the first update" flow actually waits for. ``hold`` afterwards is passive
    listening and is deliberately not counted in it.

    *timeout* is one budget for those three phases, as for a whole HTTP request.
    ``hold`` is load that was asked for, not a wait on the server, so *timeout*
    does not limit it: it ends early, and the step still passes, when *stop* is set.
    """
    started = time.monotonic()
    reader: "asyncio.Task | None" = None
    shutdown = asyncio.Event()
    ws_kwargs: dict[str, Any] = {"headers": headers or None, "autoping": True}
    if ssl_context is not None:
        # Without this the handshake inherits the shared TCPConnector's TLS,
        # which AiohttpBackend builds from the *scenario's base URL*. A plain
        # http:// base therefore gave a wss:// step full verification and no
        # custom CA, whatever --ssl-verify / --ca-bundle said.
        ws_kwargs["ssl"] = ssl_context
    try:
        async with guard_redirects(ws_kwargs["headers"] or (), stats):
            ws = await asyncio.wait_for(session.ws_connect(url, **ws_kwargs), timeout=timeout)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
        _record_handshake_failure(exc, stats, ws_stats)
        return WsStepOutcome(ok=False, error=_error_name(exc))

    handshake = time.monotonic() - started
    ws_stats.connections_opened += 1
    ws_stats.handshake_latencies.append(handshake)
    stats.status_codes[_SWITCHING_PROTOCOLS] += 1

    body = b""
    outcome: "WsStepOutcome | None" = None
    try:
        if send is not None:
            # A peer that does not read blocks a large message.
            async with asyncio.timeout(timeout - (time.monotonic() - started)):
                await ws.send_str(send)
            ws_stats.messages_sent += 1
            ws_stats.bytes_sent += len(send.encode())

        if expect_contains is not None:
            remaining = timeout - (time.monotonic() - started)
            matched, body = await _await_matching(ws, expect_contains, remaining, stats, ws_stats)
            if not matched:
                outcome = WsStepOutcome(
                    ok=False,
                    latency=time.monotonic() - started,
                    error=f"WsExpect: no message containing {expect_contains!r}",
                )
                return outcome

        latency = time.monotonic() - started
        if hold > 0:
            reader = asyncio.create_task(_receive_during_hold(ws, stats, ws_stats, shutdown))
            # Wait for the reader, the hold deadline or shutdown. Never cancel
            # receive() on timeout: close() below wakes and drains the reader.
            if stop is None:
                await asyncio.wait({reader}, timeout=hold)
            else:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(_first_of(stop.wait(), reader), timeout=hold)
            if reader.done() and reader.result():
                outcome = WsStepOutcome(
                    ok=False,
                    latency=latency,
                    error="WebSocket closed during hold",
                    body=body,
                    hold_failed=True,
                )
                return outcome
        outcome = WsStepOutcome(ok=True, latency=latency, body=body)
        return outcome
    except (
        aiohttp.ClientError,
        OSError,
        RuntimeError,
        UnicodeEncodeError,
        asyncio.TimeoutError,  # the send: the waits below it handle their own
    ) as exc:
        ws_stats.connections_dropped += 1
        outcome = WsStepOutcome(
            ok=False, latency=time.monotonic() - started, error=_error_name(exc)
        )
        return outcome
    finally:
        shutdown.set()
        close_finished = False
        try:
            await _close_socket(ws, ws_stats, DEFAULT_WS_CLOSE_TIMEOUT)
            close_finished = True
            await _drain_reader(reader, DEFAULT_WS_CLOSE_TIMEOUT)
        except asyncio.CancelledError:
            if reader is not None:
                # The interrupted close may never wake receive(). A further
                # cancellation must not interrupt the reader's own cleanup.
                reader.cancel()
                while not reader.done():
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.wait({reader})
                if not reader.cancelled():
                    # Observe a racing failure without replacing the step result.
                    reader.exception()
            if outcome is None:
                raise
            # The step itself was over, so its result must not be lost.
            if not close_finished:
                ws_stats.close_unacked += 1
            outcome.cancelled = True


def _error_name(exc: BaseException) -> str:
    if isinstance(exc, aiohttp.WSServerHandshakeError):
        return f"WSHandshake {status_label(exc.status)}"
    if isinstance(exc, asyncio.TimeoutError):
        return "WSTimeout"
    return type(exc).__name__


async def _await_matching(
    ws: "aiohttp.ClientWebSocketResponse[Any]",
    needle: str,
    timeout: float,
    stats: WorkerStats,
    ws_stats: WsStats,
) -> tuple[bool, bytes]:
    """Read until a message contains *needle*, or the budget runs out.

    Scans every arriving message rather than only the first: a subscription
    confirmation routinely arrives behind a welcome frame or a heartbeat, and
    a step that only ever looked at message one would fail on a correct server.
    """
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            ws_stats.reply_timeouts += 1
            return False, b""
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
        except asyncio.TimeoutError:
            ws_stats.reply_timeouts += 1
            return False, b""
        if not _account_message(msg, stats, ws_stats):
            return False, b""
        text = msg.data if isinstance(msg.data, str) else msg.data.decode("utf-8", "replace")
        if needle in text:
            return True, text.encode()
        ws_stats.unexpected_replies += 1
