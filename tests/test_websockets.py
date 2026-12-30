"""Tests for WebSocket benchmarking (``ws://`` targets and scenario ``ws:`` steps).

The integration tests run against a real aiohttp WebSocket server rather than a
mock, because most of what can go wrong here is in the protocol interaction:
whether the close handshake completes, whether a cancelled read loses a frame,
whether a connection the peer drops is distinguishable from one we closed.
"""

from __future__ import annotations

import asyncio
import math
import time
import unittest
from unittest.mock import patch

import aiohttp

from pywrkr.config import (
    BenchmarkConfig,
    ScenarioStep,
    WebSocketConfig,
    WorkerStats,
    merge_stats,
)
from pywrkr.main import _build_parser, _parse_and_validate_args
from pywrkr.reporting import build_results_dict, print_results
from pywrkr.websockets import (
    WsStats,
    _close_socket,
    _count_send_failure,
    _drain_reader,
    _Fleet,
    _run_one_connection,
    connection_start_times,
    execute_ws_step,
    is_websocket_url,
    merge_ws_stats,
    run_websocket_benchmark,
    ws_results_section,
)
from tests.helpers import WsServerCase


class _SendFailureSocket:
    closed = False
    close_code = None

    def __init__(self, error: OSError) -> None:
        self.error = error

    async def send_str(self, _data: str) -> None:
        raise self.error

    async def close(self) -> bool:
        self.closed = True
        self.close_code = 1000
        return True

    def exception(self) -> None:
        return None


class _SendFailureSession:
    def __init__(self, ws: _SendFailureSocket) -> None:
        self.ws = ws

    async def ws_connect(self, _url: str, **_kwargs) -> _SendFailureSocket:
        return self.ws


# ---------------------------------------------------------------------------
# Test server
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestUrlDetection(unittest.TestCase):
    def test_ws_and_wss_are_websocket_urls(self):
        self.assertTrue(is_websocket_url("ws://host/path"))
        self.assertTrue(is_websocket_url("wss://host/path"))

    def test_http_urls_are_not(self):
        for url in ("http://host/", "https://host/", "ftp://host/", "host/path"):
            with self.subTest(url=url):
                self.assertFalse(is_websocket_url(url))


class TestConnectionStartTimes(unittest.TestCase):
    def test_no_ramp_starts_everything_at_once(self):
        self.assertEqual(connection_start_times(4, 0.0), [0.0, 0.0, 0.0, 0.0])

    def test_a_ramp_spreads_connections_evenly(self):
        self.assertEqual(connection_start_times(5, 4.0), [0.0, 1.0, 2.0, 3.0, 4.0])

    def test_the_last_socket_starts_at_the_end_of_the_ramp(self):
        """A ramp that finishes early is not the ramp that was asked for."""
        offsets = connection_start_times(10, 9.0)
        self.assertEqual(offsets[-1], 9.0)
        self.assertEqual(len(offsets), 10)

    def test_gaps_are_uniform(self):
        offsets = connection_start_times(8, 7.0)
        gaps = [round(b - a, 6) for a, b in zip(offsets, offsets[1:])]
        self.assertEqual(len(set(gaps)), 1)

    def test_a_single_socket_never_waits(self):
        self.assertEqual(connection_start_times(1, 30.0), [0.0])

    def test_zero_sockets_is_empty(self):
        self.assertEqual(connection_start_times(0, 5.0), [])


class _ClosingSocket:
    """Stands in for a client socket whose close() returns with a given code."""

    def __init__(self, close_code: int, exc: BaseException | None = None) -> None:
        self.closed = False
        self.close_code: int | None = None
        self._code = close_code
        self._exc = exc

    async def close(self) -> bool:
        self.closed = True
        self.close_code = self._code
        return True

    def exception(self) -> BaseException | None:
        return self._exc


class TestCloseSocket(unittest.IsolatedAsyncioTestCase):
    async def test_an_acknowledged_close_records_its_code(self):
        ws_stats = WsStats()
        await _close_socket(_ClosingSocket(1000), ws_stats, timeout=1.0)  # type: ignore[arg-type]
        self.assertEqual(ws_stats.close_frames_sent, 1)
        self.assertEqual(ws_stats.close_unacked, 0)
        self.assertEqual(ws_stats.close_codes, {"1000": 1})

    async def test_an_abnormal_closure_is_counted_as_unacknowledged(self):
        """aiohttp's close() swallows a transport error and returns normally.

        It stamps 1006 instead, which no peer can send, so the close was never
        answered. This was what made the slow-close test flaky on macOS.
        """
        ws_stats = WsStats()
        ws = _ClosingSocket(1006, ConnectionResetError("peer went away"))
        await _close_socket(ws, ws_stats, timeout=1.0)  # type: ignore[arg-type]
        self.assertEqual(ws_stats.close_frames_sent, 1)
        self.assertEqual(ws_stats.close_unacked, 1)
        self.assertEqual(ws_stats.close_codes, {})


class TestWebSocketSendOSError(unittest.IsolatedAsyncioTestCase):
    async def test_send_loop_returns_all_oserrors_without_accounting_a_send(self):
        from pywrkr.websockets import _send_loop

        for error_type in (BrokenPipeError, ConnectionAbortedError, OSError):
            with self.subTest(error_type=error_type.__name__):
                error = error_type("send failed")
                stats = WorkerStats()
                ws_stats = WsStats(primary_metric="messages")
                result = await _send_loop(
                    _SendFailureSocket(error),
                    WebSocketConfig(messages=["hello"], message_interval=0.01),
                    stats,
                    ws_stats,
                    asyncio.Event(),
                )

                self.assertIs(result, error)
                self.assertEqual(ws_stats.messages_sent, 0)
                self.assertEqual(stats.total_requests, 0)
                ws = _SendFailureSocket(error)
                with patch("pywrkr.websockets._receive_loop", return_value=False):
                    await _run_one_connection(
                        _SendFailureSession(ws),  # type: ignore[arg-type]
                        "ws://example.test/socket",
                        BenchmarkConfig(url="ws://example.test/socket"),
                        WebSocketConfig(
                            messages=["hello"],
                            message_interval=0.01,
                            expect_reply=False,
                        ),
                        stats,
                        ws_stats,
                        _Fleet(),
                        asyncio.Event(),
                        None,
                    )
                self.assertEqual(ws_stats.connections_dropped, 1)
                self.assertEqual(stats.error_types[f"ws_send_{error_type.__name__}"], 1)
                self.assertEqual(stats.errors, 1)
                self.assertTrue(ws.closed)
                self.assertEqual(ws_stats.messages_sent, 0)
                self.assertEqual(stats.total_requests, 0)

    async def test_scenario_step_returns_failed_outcome_for_all_oserrors(self):
        for error_type in (BrokenPipeError, ConnectionAbortedError, OSError):
            with self.subTest(error_type=error_type.__name__):
                stats = WorkerStats()
                ws_stats = WsStats()
                error = error_type("send failed")
                outcome = await execute_ws_step(
                    _SendFailureSession(_SendFailureSocket(error)),  # type: ignore[arg-type]
                    "ws://example.test/socket",
                    {},
                    send="hello",
                    expect_contains=None,
                    hold=0,
                    timeout=1,
                    stats=stats,
                    ws_stats=ws_stats,
                )

                self.assertFalse(outcome.ok)
                self.assertEqual(outcome.error, error_type.__name__)
                self.assertEqual(ws_stats.connections_dropped, 1)
                self.assertEqual(ws_stats.messages_sent, 0)
                self.assertEqual(stats.total_requests, 0)


class TestConcurrentReaderFailure(unittest.IsolatedAsyncioTestCase):
    async def test_count_send_failure_handles_failed_reader_task(self):
        for error in (RuntimeError("read failed"), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                stats, ws_stats = WorkerStats(), WsStats()

                async def fail():
                    raise error

                reader = asyncio.create_task(fail())
                await asyncio.wait({reader})
                await _count_send_failure(
                    None, ConnectionResetError(), reader, stats, ws_stats, 1.0
                )
                self.assertEqual(ws_stats.connections_dropped, 1)
                self.assertEqual(stats.errors, 1)
                self.assertEqual(stats.error_types, {"ws_send_ConnectionResetError": 1})

    async def run_connection(self, result, *, late=False, send=True, cancel_send=False):
        closing = asyncio.Event()

        class Socket(_SendFailureSocket):
            async def send_str(self, data):
                if cancel_send:
                    raise asyncio.CancelledError
                await super().send_str(data)

            async def receive(self):
                if late:
                    await closing.wait()
                if isinstance(result, BaseException):
                    raise result
                return result

            async def close(self):
                closing.set()
                return await super().close()

        url = "ws://example.test/socket"
        ws = Socket(BrokenPipeError())
        stats, ws_stats, fleet = WorkerStats(), WsStats(primary_metric="messages"), _Fleet()
        try:
            await _run_one_connection(
                _SendFailureSession(ws),  # type: ignore[arg-type]
                url,
                BenchmarkConfig(url=url),
                WebSocketConfig(messages=["hello"] if send else [], close_timeout=0.05),
                stats,
                ws_stats,
                fleet,
                asyncio.Event(),
                None,
            )
        finally:
            self.assertTrue(ws.closed)
            self.assertEqual(ws_stats.close_frames_sent, 1)
            self.assertEqual(ws_stats.close_unacked, 0)
            self.assertEqual(fleet.active, 0)
        return stats, ws_stats

    async def test_reader_failure_does_not_escape_or_duplicate_send_error_during_close(self):
        for result, late in (
            (RuntimeError("read failed"), False),
            (asyncio.CancelledError(), False),
            (OSError("read failed during close"), True),
            (aiohttp.WSMessage(aiohttp.WSMsgType.ERROR, OSError(), None), True),
        ):
            with self.subTest(result=type(result).__name__, late=late):
                stats, ws_stats = await self.run_connection(result, late=late)
                self.assertEqual(ws_stats.connections_dropped, 1)
                self.assertEqual(stats.errors, 1)
                self.assertEqual(stats.error_types, {"ws_send_BrokenPipeError": 1})

    async def test_peer_close_already_counted_by_reader_wins(self):
        msg = aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, 1001, "")
        stats, ws_stats = await self.run_connection(msg)
        self.assertEqual(ws_stats.connections_dropped, 1)
        self.assertEqual(ws_stats.close_codes["1001"], 1)
        self.assertEqual(stats.errors, 1)
        self.assertEqual(stats.error_types, {"ws_closed_by_peer": 1})

    async def test_reader_bug_without_send_failure_still_propagates(self):
        with self.assertRaisesRegex(AssertionError, "reader bug"):
            await self.run_connection(AssertionError("reader bug"), send=False)

    async def test_reader_failure_does_not_replace_sender_cancellation(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.run_connection(RuntimeError("read failed"), cancel_send=True)

    async def test_cancellation_during_drain_preserves_acknowledged_close(self):
        class Socket(_SendFailureSocket):
            async def receive(self):
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    # Only the drain timeout cancels this reader, after close completed.
                    worker.cancel()
                    raise

        url = "ws://example.test/socket"
        ws_stats, fleet = WsStats(), _Fleet()
        worker = asyncio.create_task(
            _run_one_connection(
                _SendFailureSession(Socket(BrokenPipeError())),  # type: ignore[arg-type]
                url,
                BenchmarkConfig(url=url),
                WebSocketConfig(messages=["hello"], close_timeout=0.05),
                WorkerStats(),
                ws_stats,
                fleet,
                asyncio.Event(),
                None,
            )
        )
        with self.subTest(caller="benchmark"):
            with self.assertRaises(asyncio.CancelledError):
                await worker
            self.assertEqual(fleet.active, 0)
            self.assertEqual(ws_stats.close_codes, {"1000": 1})
            self.assertEqual(ws_stats.close_unacked, 0)

        ws_stats = WsStats()
        with patch("pywrkr.websockets.DEFAULT_WS_CLOSE_TIMEOUT", 0.05):
            worker = asyncio.create_task(
                execute_ws_step(
                    _SendFailureSession(Socket(BrokenPipeError())),  # type: ignore[arg-type]
                    url,
                    {},
                    send=None,
                    expect_contains=None,
                    hold=0.01,
                    timeout=1,
                    stats=WorkerStats(),
                    ws_stats=ws_stats,
                )
            )
            outcome = await worker
        with self.subTest(caller="scenario"):
            self.assertTrue(outcome.ok and outcome.cancelled)
            self.assertEqual(ws_stats.close_codes, {"1000": 1})
            self.assertEqual(ws_stats.close_unacked, 0)

    async def test_drain_cancels_and_joins_reader_on_timeout(self):
        reader = asyncio.create_task(asyncio.Event().wait())
        await _drain_reader(reader, 0)
        self.assertTrue(reader.cancelled())


class TestMergeWsStats(unittest.TestCase):
    def test_counters_add_up(self):
        a = WsStats(connections_opened=2, messages_sent=10, bytes_received=100)
        b = WsStats(connections_opened=3, messages_sent=5, bytes_received=50)
        merged = merge_ws_stats([a, b])
        self.assertEqual(merged.connections_opened, 5)
        self.assertEqual(merged.messages_sent, 15)
        self.assertEqual(merged.bytes_received, 150)

    def test_peak_concurrency_is_a_maximum_not_a_sum(self):
        """Every socket reads the same shared counter; summing would multiply it."""
        merged = merge_ws_stats([WsStats(peak_concurrent=50), WsStats(peak_concurrent=50)])
        self.assertEqual(merged.peak_concurrent, 50)

    def test_close_codes_are_summed_per_code(self):
        a = WsStats(close_codes={"1000": 2, "1001": 1})
        b = WsStats(close_codes={"1000": 3})
        self.assertEqual(merge_ws_stats([a, b]).close_codes, {"1000": 5, "1001": 1})

    def test_latency_samples_are_pooled(self):
        a, b = WsStats(), WsStats()
        a.rtt_latencies.append(0.1)
        b.rtt_latencies.extend([0.2, 0.3])
        self.assertEqual(sorted(merge_ws_stats([a, b]).rtt_latencies), [0.1, 0.2, 0.3])

    def test_merging_nothing_yields_empty_stats(self):
        self.assertEqual(merge_ws_stats([]).connections_opened, 0)

    def test_merge_stats_carries_the_sidecar(self):
        one, two = WorkerStats(), WorkerStats()
        one.ws = WsStats(connections_opened=1)
        two.ws = WsStats(connections_opened=2)
        self.assertEqual(merge_stats([one, two]).ws.connections_opened, 3)

    def test_merge_stats_leaves_http_runs_alone(self):
        self.assertIsNone(merge_stats([WorkerStats(), WorkerStats()]).ws)


class TestResultsSection(unittest.TestCase):
    def section(self, **kwargs) -> dict:
        return ws_results_section(WsStats(**kwargs), 10.0)

    def test_every_documented_key_is_present(self):
        section = self.section()
        self.assertEqual(
            sorted(section),
            [
                "close",
                "connections",
                "handshake",
                "latency_metric",
                "messages",
                "primary_metric",
                "rtt",
            ],
        )
        self.assertEqual(
            sorted(section["connections"]),
            ["dropped", "failed", "opened", "peak_concurrent", "reconnects", "unfinished"],
        )
        self.assertEqual(sorted(section["close"]), ["codes", "frames_sent", "unacknowledged"])

    def test_rates_are_per_second_of_the_run(self):
        section = self.section(messages_sent=50, messages_received=100)
        self.assertEqual(section["messages"]["sent_per_sec"], 5.0)
        self.assertEqual(section["messages"]["received_per_sec"], 10.0)

    def test_a_zero_length_run_does_not_divide_by_zero(self):
        section = ws_results_section(WsStats(messages_sent=5), 0.0)
        self.assertEqual(section["messages"]["sent_per_sec"], 0.0)

    def test_latency_families_are_reported_separately(self):
        stats = WsStats()
        stats.handshake_latencies.extend([0.01, 0.02])
        stats.rtt_latencies.extend([0.5, 0.6])
        section = ws_results_section(stats, 10.0)
        self.assertEqual(section["handshake"]["count"], 2)
        self.assertEqual(section["rtt"]["count"], 2)
        self.assertNotEqual(section["handshake"]["mean"], section["rtt"]["mean"])

    def test_an_unmeasured_family_is_empty_not_zero(self):
        self.assertEqual(self.section()["rtt"], {})

    def test_the_results_dict_carries_the_section(self):
        stats = WorkerStats(total_requests=10)
        stats.ws = WsStats(connections_opened=2)
        results = build_results_dict(stats, 5.0, 2, BenchmarkConfig(url="ws://h/p"))
        self.assertEqual(results["websocket"]["connections"]["opened"], 2)

    def test_an_http_run_has_no_websocket_section(self):
        results = build_results_dict(WorkerStats(), 5.0, 2, BenchmarkConfig(url="http://h/"))
        self.assertNotIn("websocket", results)


# ---------------------------------------------------------------------------
# CLI validation
# ---------------------------------------------------------------------------


class TestCliValidation(unittest.TestCase):
    def parse(self, *argv):
        parser = _build_parser()
        with patch("sys.argv", ["pywrkr", *argv]):
            return _parse_and_validate_args(parser, parser.parse_args(list(argv)))

    def assert_rejected(self, *argv, containing: str = ""):
        with self.assertRaises(SystemExit) as ctx:
            self.parse(*argv)
        self.assertEqual(ctx.exception.code, 64)
        if containing:
            self.assertIn(containing, self.stderr.getvalue())

    def setUp(self):
        from io import StringIO

        self.stderr = StringIO()
        self._patch = patch("sys.stderr", self.stderr)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_a_ws_url_selects_websocket_mode(self):
        config, _ = self.parse("ws://host/feed", "-d", "1")
        self.assertIsNotNone(config.websocket)

    def test_a_wss_url_selects_websocket_mode(self):
        config, _ = self.parse("wss://host/feed", "-d", "1")
        self.assertIsNotNone(config.websocket)

    def test_an_http_url_does_not(self):
        config, _ = self.parse("http://host/", "-d", "1")
        self.assertIsNone(config.websocket)

    def test_an_unknown_scheme_names_every_accepted_one(self):
        self.assert_rejected("ftp://host/", "-d", "1", containing="ws://")

    def test_http_request_flags_are_rejected_not_ignored(self):
        """A -m POST that quietly did nothing is worse than an error."""
        for flag, value in (
            ("-m", "POST"),
            ("-b", "payload"),
            ("-n", "100"),
            ("-u", "5"),
        ):
            with self.subTest(flag=flag):
                self.stderr.truncate(0)
                self.assert_rejected(
                    "ws://host/feed", flag, value, containing="not apply to a ws://"
                )

    def test_boolean_http_flags_are_rejected(self):
        for flag in ("--http2", "-l", "-R", "--latency-breakdown"):
            with self.subTest(flag=flag):
                self.stderr.truncate(0)
                self.assert_rejected(
                    "ws://host/feed", flag, "-d", "1", containing="not apply to a ws://"
                )

    def test_output_flags_still_work_on_a_websocket_target(self):
        """-w/--html and --json describe output, not an HTTP request."""
        config, _ = self.parse("ws://host/feed", "-d", "1", "-w")
        self.assertTrue(config.html_output)

    def test_rate_shaping_is_rejected(self):
        self.assert_rejected("ws://host/feed", "--rate", "100", "-d", "1")

    def test_unsupported_modes_are_rejected(self):
        self.assert_rejected("ws://host/feed", "--autofind", containing="not supported")
        self.stderr.truncate(0)
        self.assert_rejected(
            "ws://host/feed", "--master", "--expect-workers", "2", containing="not supported"
        )

    def test_ws_flags_on_an_http_target_are_rejected(self):
        """Silently ignoring them is how a run ends up not testing what was asked."""
        self.assert_rejected(
            "http://host/", "--ws-message", "hi", "-d", "1", containing="only apply to a ws://"
        )

    def test_expect_reply_needs_something_to_reply_to(self):
        self.assert_rejected("ws://host/feed", "--ws-expect-reply", "-d", "1")

    def test_out_of_range_websocket_numbers_are_rejected(self):
        self.assert_rejected("ws://host/f", "--ws-message-interval", "-1", "-d", "1")
        self.stderr.truncate(0)
        self.assert_rejected("ws://host/f", "--ws-close-timeout", "0", "-d", "1")
        self.stderr.truncate(0)
        self.assert_rejected("ws://host/f", "--ws-max-message-size", "0", "-d", "1")

    def test_messages_and_intervals_reach_the_config(self):
        config, _ = self.parse(
            "ws://host/feed",
            "-d",
            "1",
            "--ws-message",
            "a",
            "--ws-message",
            "b",
            "--ws-message-interval",
            "0.25",
            "--ws-expect-reply",
            "--ws-subprotocol",
            "graphql-ws",
        )
        self.assertEqual(config.websocket.messages, ["a", "b"])
        self.assertEqual(config.websocket.message_interval, 0.25)
        self.assertTrue(config.websocket.expect_reply)
        self.assertEqual(config.websocket.subprotocols, ["graphql-ws"])

    def test_reply_timeout_defaults_to_the_request_timeout(self):
        config, _ = self.parse("ws://host/f", "-d", "1", "--ws-message", "x", "--timeout", "7")
        self.assertEqual(config.websocket.reply_timeout, 7)

    def test_ws_options_appear_in_help(self):
        text = _build_parser().format_help()
        self.assertIn("--ws-message", text)
        self.assertIn("--ws-expect-reply", text)


# ---------------------------------------------------------------------------
# Integration: standalone ws:// mode
# ---------------------------------------------------------------------------


class TestWebSocketBenchmark(WsServerCase):
    async def test_a_messaging_run_sends_and_receives(self):
        config = self.config("/echo", ws_messages=["hello"], ws_message_interval=0.01)
        stats, exit_code = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(exit_code, 0)
        self.assertGreater(stats.ws.messages_sent, 0)
        self.assertGreater(stats.ws.messages_received, 0)
        self.assertEqual(stats.ws.connections_opened, 2)
        self.assertEqual(stats.errors, 0)

    async def test_rps_per_second_counts_messages_by_second(self):
        config = self.config("/echo", ws_messages=["hello"], ws_message_interval=0.01)
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertGreater(stats.total_requests, 0)
        self.assertEqual(len(stats.rps_per_second), math.ceil(config.duration))
        self.assertEqual(sum(stats.rps_per_second), stats.total_requests)

    async def test_fire_and_forget_still_drains_the_socket(self):
        """Without a reader, incoming frames are invisible and the socket backs up."""
        config = self.config("/echo", ws_messages=["x"], ws_message_interval=0.01)
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertGreater(stats.ws.messages_received, 0)
        self.assertGreater(stats.ws.bytes_received, 0)

    async def test_expect_reply_measures_the_round_trip_not_the_handshake(self):
        config = self.config(
            "/echo", ws_messages=["ping"], ws_message_interval=0.0, ws_expect_reply=True
        )
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(stats.ws.latency_metric, "rtt")
        self.assertGreater(len(stats.ws.rtt_latencies), 0)
        self.assertGreater(len(stats.ws.handshake_latencies), 0)
        # The run's headline latency is the round trip, and there is one sample
        # per message rather than one per socket.
        self.assertEqual(len(stats.latencies), len(stats.ws.rtt_latencies))

    async def test_without_expect_reply_the_latency_is_the_handshake(self):
        config = self.config("/echo", ws_messages=["x"], ws_message_interval=0.05)
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(stats.ws.latency_metric, "handshake")
        self.assertEqual(len(stats.latencies), stats.ws.connections_opened)

    async def test_a_listen_only_run_counts_pushed_messages(self):
        config = self.config("/push")
        stats, exit_code = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(exit_code, 0)
        self.assertEqual(stats.ws.messages_sent, 0)
        self.assertGreater(stats.ws.messages_received, 10)
        self.assertEqual(stats.ws.primary_metric, "connections")
        self.assertEqual(stats.total_requests, stats.ws.connections_opened)

    async def test_every_socket_is_closed_with_a_close_frame(self):
        """The acceptance criterion only the server can attest to."""
        config = self.config("/echo", connections=4, ws_messages=["x"], ws_message_interval=0.05)
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        await self.server.wait_for_closes(4)
        self.assertEqual(len(self.server.closes), 4)
        self.assertEqual(self.server.closes, [1000] * 4)
        self.assertEqual(stats.ws.close_frames_sent, 4)
        self.assertEqual(stats.ws.close_unacked, 0)
        # No close that completed was recorded as abnormal. aiohttp stamps
        # ABNORMAL_CLOSURE (1006) on any receive() that is cancelled or times
        # out, so this is the client-side half of the same claim.
        self.assertEqual(set(stats.ws.close_codes) - {"1000"}, set(), stats.ws.close_codes)

    async def test_our_own_close_is_not_counted_as_a_dropped_connection(self):
        config = self.config("/push", connections=3)
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(stats.ws.connections_dropped, 0)
        self.assertEqual(stats.errors, 0)

    async def test_a_server_hangup_is_counted_as_a_drop(self):
        config = self.config("/hangup", connections=2)
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(stats.ws.connections_dropped, 2)
        self.assertIn("ws_closed_by_peer", stats.error_types)

    async def test_a_refused_upgrade_records_the_http_status(self):
        config = self.config("/deny", connections=3)
        stats, exit_code = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(stats.ws.connections_failed, 3)
        self.assertEqual(stats.ws.connections_opened, 0)
        self.assertEqual(stats.status_codes[401], 3)
        self.assertIn("ws_handshake_401", stats.error_types)
        # A run where nothing connected must never look like a clean pass.
        self.assertEqual(exit_code, 1)

    async def test_ramp_up_staggers_connection_establishment(self):
        """The connection storm has the shape that was asked for."""
        config = self.config("/echo", connections=4, duration=2.0, ramp_up=1.0)
        await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(len(self.server.connects), 4)
        span = self.server.connects[-1] - self.server.connects[0]
        # Four sockets over a 1s ramp land at ~0/0.33/0.66/1.0s. Asserting on
        # the total span rather than each gap: CI runners jitter individual
        # intervals, but cannot compress the whole ramp.
        self.assertGreater(span, 0.5)
        self.assertLess(span, 1.6)

    async def test_without_ramp_up_everything_connects_at_once(self):
        config = self.config("/echo", connections=4, duration=1.0, ramp_up=0.0)
        await run_websocket_benchmark(config, install_signal_handlers=False)
        span = self.server.connects[-1] - self.server.connects[0]
        self.assertLess(span, 0.5)

    async def test_teardown_time_is_not_counted_as_load(self):
        """Waiting on a peer that never answers a close is not load.

        Counting it would stretch the reported duration and deflate every rate
        derived from it, against exactly the kind of server most likely to be
        benchmarked over WebSockets.
        """
        config = self.config("/slowclose", connections=2, duration=0.5)
        config.websocket.close_timeout = 0.6
        config._quiet = False
        reported: list[float] = []

        with patch(
            "pywrkr.run_lifecycle.print_results",
            side_effect=lambda stats, duration, *a, **kw: reported.append(duration),
        ):
            started = time.monotonic()
            stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
            wall = time.monotonic() - started

        # At least one close went unanswered, so there really is a teardown gap
        # to get wrong. Not both: whether the peer's reader happens to process
        # the close frame before the handler notices is a race, and this test is
        # about the duration, not about how many sockets lost it.
        self.assertGreaterEqual(stats.ws.close_unacked, 1)
        self.assertGreater(wall, 1.0)
        self.assertLess(reported[0], 0.9, f"teardown leaked into the duration: {reported[0]}")
        self.assertGreater(reported[0], 0.4)

    async def test_a_crashed_socket_fails_the_run_and_is_counted(self):
        from pywrkr import websockets as ws_mod

        real = ws_mod._run_one_connection
        calls = {"n": 0}

        async def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return await real(*args, **kwargs)

        config = self.config("/echo", connections=3, ws_messages=["hi"], ws_message_interval=0.01)
        with patch("pywrkr.websockets._run_one_connection", flaky):
            with self.assertLogs("pywrkr.websockets", level="ERROR"):
                stats, exit_code = await run_websocket_benchmark(
                    config, install_signal_handlers=False
                )
        self.assertEqual(exit_code, 1)
        self.assertEqual(stats.crashed_workers, 1)

    async def test_a_threshold_on_round_trip_latency_gates_the_run(self):
        from pywrkr.reporting import parse_threshold

        config = self.config(
            "/echo",
            ws_messages=["ping"],
            ws_message_interval=0.0,
            ws_expect_reply=True,
            thresholds=[parse_threshold("p95 < 1us")],
        )
        _, exit_code = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(exit_code, 2)

    async def test_a_satisfied_threshold_leaves_the_run_green(self):
        from pywrkr.reporting import parse_threshold

        config = self.config(
            "/echo",
            ws_messages=["ping"],
            ws_message_interval=0.0,
            ws_expect_reply=True,
            thresholds=[parse_threshold("p95 < 30s")],
        )
        _, exit_code = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(exit_code, 0)

    async def test_messages_cycle_through_every_payload(self):
        config = self.config(
            "/echo", connections=1, ws_messages=["one", "two"], ws_message_interval=0.0
        )
        await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertIn("one", self.server.received)
        self.assertIn("two", self.server.received)

    async def test_custom_headers_reach_the_handshake(self):
        config = self.config("/echo", headers={"X-Trace": "abc"}, connections=1)
        await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(self.server.headers[0].get("X-Trace"), "abc")

    async def test_basic_auth_reaches_the_handshake(self):
        config = self.config("/echo", basic_auth="u:p", connections=1)
        await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(self.server.headers[0].get("Authorization"), "Basic dTpw")

    async def test_reconnect_waits_after_the_server_closed_the_socket(self):
        config = self.config("/hangup", connections=1, duration=1.0, ws_reconnect=True)
        config.websocket.reconnect_delay = 0.4
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertGreater(stats.ws.reconnects, 0)
        # One second holds at most two pauses of 0.4 s; without the pause a
        # local server takes thousands of handshakes.
        self.assertLessEqual(stats.ws.reconnects, 2)

    async def test_reconnect_reopens_a_socket_the_server_closed(self):
        config = self.config("/hangup", connections=1, duration=1.0, ws_reconnect=True)
        config.websocket.reconnect_delay = 0.05
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertGreater(stats.ws.reconnects, 0)
        self.assertGreater(stats.ws.connections_opened, 1)

    async def test_without_reconnect_a_dropped_socket_stays_down(self):
        config = self.config("/hangup", connections=1, duration=1.0)
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(stats.ws.reconnects, 0)
        self.assertEqual(stats.ws.connections_opened, 1)

    async def test_peak_concurrency_reflects_the_fleet(self):
        config = self.config("/push", connections=5, duration=1.0)
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(stats.ws.peak_concurrent, 5)

    async def test_a_stop_before_any_socket_opens_connects_nothing(self):
        config = self.config("/echo", connections=3, duration=1.0, ramp_up=30.0)
        config.duration = 0.05
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertLessEqual(stats.ws.connections_opened, 1)

    async def test_the_console_report_names_what_the_latency_measures(self):
        from io import StringIO

        config = self.config(
            "/echo", ws_messages=["x"], ws_message_interval=0.0, ws_expect_reply=True
        )
        stats, _ = await run_websocket_benchmark(config, install_signal_handlers=False)
        buf = StringIO()
        print_results(stats, 1.0, 2, 0.0, config, file=buf)
        text = buf.getvalue()
        self.assertIn("WEBSOCKET STATISTICS", text)
        self.assertIn("message round-trip time", text)
        self.assertNotIn("Keep-Alive", text)


class TestWebSocketOutputFailure(WsServerCase):
    async def test_an_unwritable_json_path_exits_1_not_a_traceback(self):
        config = self.config(
            "/echo", ws_messages=["x"], ws_message_interval=0.05, json_output="/nonexistent-358/x"
        )
        config._quiet = False
        with patch("sys.stderr") as err:
            _, exit_code = await run_websocket_benchmark(config, install_signal_handlers=False)
        self.assertEqual(exit_code, 1)
        written = "".join(c.args[0] for c in err.write.call_args_list)
        self.assertIn("cannot write JSON results to /nonexistent-358/x", written)


class TestRttResync(WsServerCase):
    """One slow reply must not skew every RTT that follows it."""

    async def test_rtt_resyncs_after_reply_timeout(self):
        from pywrkr.config import WsStats
        from pywrkr.websockets import _send_loop

        ws_config = WebSocketConfig(
            messages=["ping"],
            message_interval=0.2,
            expect_reply=True,
            reply_timeout=0.3,
        )
        stats = WorkerStats()
        ws_stats = WsStats()
        stop = asyncio.Event()

        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(self.ws_url("/laggy")) as ws:
                sender = asyncio.create_task(_send_loop(ws, ws_config, stats, ws_stats, stop))
                await asyncio.sleep(1.8)
                stop.set()
                await asyncio.wait_for(sender, timeout=5)

        self.assertEqual(ws_stats.reply_timeouts, 1)
        self.assertGreater(len(ws_stats.rtt_latencies), 1)
        # Pre-fix this read [97.9, 0.1, 0.1, 0.1, 0.1, 0.1]: after the timeout
        # every message was timed against the previous message's reply.
        self.assertTrue(
            all(rtt >= 0.01 for rtt in ws_stats.rtt_latencies),
            f"near-zero RTT after the timeout: "
            f"{[round(r * 1000, 1) for r in ws_stats.rtt_latencies]}",
        )
        # The replies that arrived too late to time are counted, not dropped.
        self.assertGreaterEqual(ws_stats.unexpected_replies, 1)


class TestTlsOptions(unittest.TestCase):
    def test_wss_shares_the_https_tls_settings(self):
        """--ssl-verify and --ca-bundle must mean the same on wss:// as https://."""
        from pywrkr.backends import ssl_context_from
        from pywrkr.config import SSLConfig
        from pywrkr.websockets import _build_ssl_context

        insecure = SSLConfig(verify=False)
        from_ws = _build_ssl_context(BenchmarkConfig(url="wss://h/p", ssl_config=insecure))
        from_http = ssl_context_from(insecure)
        self.assertFalse(from_ws.check_hostname)
        self.assertEqual(from_ws.verify_mode, from_http.verify_mode)

    def test_ws_step_honours_ssl_config_on_http_base(self):
        """A wss:// step under an http:// base must still get the TLS options.

        execute_ws_step passed no ``ssl`` at all, so the handshake inherited the
        shared TCPConnector -- which AiohttpBackend builds from the scenario's
        base URL. A plain http:// base means ``ssl=True``: full verification and
        no custom CA, whatever --ssl-verify / --ca-bundle said.
        """
        import ssl as ssl_mod

        from pywrkr.backends import create_backend
        from pywrkr.config import SSLConfig
        from pywrkr.workers import _run_ws_step

        captured: dict = {}

        async def _drive():
            config = BenchmarkConfig(
                url="http://app.internal/", ssl_config=SSLConfig(verify=False), connections=1
            )
            backend = create_backend(config, 1)
            stats = WorkerStats()
            session = backend.create_session(stats)
            client = session.raw_websocket_session()

            async def _fake_ws_connect(_self, url, **kwargs):
                captured["url"] = url
                captured["kwargs"] = kwargs
                raise OSError("handshake not attempted in this test")

            try:
                with patch.object(type(client), "ws_connect", _fake_ws_connect):
                    await _run_ws_step(
                        ScenarioStep(method="GET", path="wss://h/feed", name="feed"),
                        "wss://h/feed",
                        {},
                        session,
                        backend,
                        stats,
                        "feed",
                        0,
                        None,
                        asyncio.Event(),
                        5.0,
                    )
            finally:
                await backend.aclose()

        asyncio.run(_drive())

        context = captured["kwargs"].get("ssl")
        self.assertIsInstance(context, ssl_mod.SSLContext)
        self.assertEqual(context.verify_mode, ssl_mod.CERT_NONE)
        self.assertFalse(context.check_hostname)

    def test_ws_step_over_plain_ws_gets_no_tls_context(self):
        """A ws:// step has nothing to verify; it must not be handed a context."""
        from pywrkr.backends import create_backend
        from pywrkr.workers import _run_ws_step

        captured: dict = {}

        async def _drive():
            config = BenchmarkConfig(url="http://app.internal/", connections=1)
            backend = create_backend(config, 1)
            stats = WorkerStats()
            session = backend.create_session(stats)
            client = session.raw_websocket_session()

            async def _fake_ws_connect(_self, url, **kwargs):
                captured["kwargs"] = kwargs
                raise OSError("handshake not attempted in this test")

            try:
                with patch.object(type(client), "ws_connect", _fake_ws_connect):
                    await _run_ws_step(
                        ScenarioStep(method="GET", path="ws://h/feed", name="feed"),
                        "ws://h/feed",
                        {},
                        session,
                        backend,
                        stats,
                        "feed",
                        0,
                        None,
                        asyncio.Event(),
                        5.0,
                    )
            finally:
                await backend.aclose()

        asyncio.run(_drive())
        self.assertNotIn("ssl", captured["kwargs"])

    def test_ssl_verify_turns_verification_on_for_wss(self):
        """--ssl-verify is opt-in for http(s); wss:// must follow the same rule."""
        from pywrkr.config import SSLConfig
        from pywrkr.websockets import _build_ssl_context

        default = _build_ssl_context(BenchmarkConfig(url="wss://h/p"))
        self.assertFalse(default.check_hostname)
        verified = _build_ssl_context(
            BenchmarkConfig(url="wss://h/p", ssl_config=SSLConfig(verify=True))
        )
        self.assertTrue(verified.check_hostname)


# ---------------------------------------------------------------------------
# Scenario ws: steps
# ---------------------------------------------------------------------------


class TestScenarioStepParsing(unittest.TestCase):
    def load(self, step: dict):
        import json as _json
        import os
        import tempfile

        from pywrkr.config import load_scenario

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            _json.dump({"name": "s", "steps": [step]}, handle)
            path = handle.name
        try:
            return load_scenario(path).steps[0]
        finally:
            os.unlink(path)

    def test_a_ws_step_is_recognised(self):
        step = self.load({"ws": "ws://h/feed", "send": "hi"})
        self.assertTrue(step.is_websocket)
        self.assertEqual(step.ws, "ws://h/feed")
        self.assertEqual(step.send, "hi")

    def test_the_ws_url_also_becomes_the_path(self):
        """So per-step naming, stats and ${var} validation work unchanged."""
        self.assertEqual(self.load({"ws": "ws://h/feed"}).path, "ws://h/feed")

    def test_hold_accepts_a_duration_string(self):
        self.assertEqual(self.load({"ws": "ws://h/f", "hold": "1.5s"}).hold, 1.5)
        self.assertEqual(self.load({"ws": "ws://h/f", "hold": "250ms"}).hold, 0.25)

    def test_hold_accepts_a_bare_number_as_seconds(self):
        self.assertEqual(self.load({"ws": "ws://h/f", "hold": 2}).hold, 2)

    def test_an_http_step_is_not_a_websocket_step(self):
        self.assertFalse(self.load({"path": "/api"}).is_websocket)

    def test_a_step_with_neither_path_nor_ws_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self.load({"send": "hi"})
        self.assertIn("'path' or 'ws'", str(ctx.exception))

    def test_http_only_keys_are_rejected_on_a_ws_step(self):
        for key, value in (
            ("method", "POST"),
            ("body", "x"),
            ("assert_status", 200),
            ("assert_body_contains", "ok"),
        ):
            with self.subTest(key=key):
                with self.assertRaises(ValueError) as ctx:
                    self.load({"ws": "ws://h/f", key: value})
                self.assertIn("does not apply", str(ctx.exception))

    def test_expecting_a_reply_without_sending_anything_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self.load({"ws": "ws://h/f", "expect_message_contains": "ok"})
        self.assertIn("nothing", str(ctx.exception))

    def test_a_negative_hold_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load({"ws": "ws://h/f", "hold": -1})

    def test_a_non_string_ws_url_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load({"ws": 123})

    def test_a_conflicting_path_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self.load({"ws": "ws://h/f", "path": "/other"})
        self.assertIn("both", str(ctx.exception))

    def test_a_hand_built_step_defaults_to_http(self):
        self.assertFalse(ScenarioStep(path="/x").is_websocket)


class TestScenarioWsStep(WsServerCase):
    def scenario_config(self, steps, **kwargs) -> BenchmarkConfig:
        from pywrkr.config import Scenario

        kwargs.setdefault("users", 1)
        kwargs.setdefault("duration", 1.0)
        return BenchmarkConfig(
            url=self.http_url(),
            _quiet=True,
            scenario=Scenario(name="mixed", steps=steps),
            **kwargs,
        )

    async def test_an_http_login_hands_a_token_to_a_ws_step(self):
        """The acceptance criterion: correlation across the protocol boundary."""
        from pywrkr.config import parse_extract_spec
        from pywrkr.workers import run_user_simulation

        steps = [
            ScenarioStep(
                path="/login",
                method="POST",
                name="login",
                extract=parse_extract_spec({"token": {"json": "$.token"}}, "step"),
            ),
            ScenarioStep(
                path=self.ws_url("/feed?auth=${token}"),
                ws=self.ws_url("/feed?auth=${token}"),
                name="subscribe",
                send='{"op":"subscribe","channel":"orders"}',
                expect_message_contains="subscribed",
            ),
        ]
        stats, exit_code = await run_user_simulation(
            self.scenario_config(steps), install_signal_handlers=False
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(stats.errors, 0)
        self.assertGreater(stats.ws.connections_opened, 0)
        # The extracted token really reached the socket's query string.
        self.assertTrue(all(q == "auth=tok-123" for q in self.server.queries))

    async def test_the_send_payload_is_templated_too(self):
        from pywrkr.config import parse_extract_spec
        from pywrkr.workers import run_user_simulation

        steps = [
            ScenarioStep(
                path="/login",
                method="POST",
                name="login",
                extract=parse_extract_spec({"token": {"json": "$.token"}}, "step"),
            ),
            ScenarioStep(
                path=self.ws_url("/feed"),
                ws=self.ws_url("/feed"),
                name="subscribe",
                send='{"channel":"${token}"}',
                expect_message_contains="subscribed",
            ),
        ]
        await run_user_simulation(self.scenario_config(steps), install_signal_handlers=False)
        self.assertTrue(any("tok-123" in msg for msg in self.server.received))

    async def test_a_ws_step_can_extract_from_the_matched_message(self):
        from pywrkr.config import parse_extract_spec
        from pywrkr.workers import run_user_simulation

        steps = [
            ScenarioStep(
                path=self.ws_url("/feed"),
                ws=self.ws_url("/feed"),
                name="subscribe",
                send='{"channel":"orders"}',
                expect_message_contains="subscribed",
                extract=parse_extract_spec({"sid": {"json": "$.sid"}}, "step"),
            ),
        ]
        stats, _ = await run_user_simulation(
            self.scenario_config(steps), install_signal_handlers=False
        )
        self.assertEqual(stats.extract_failures, 0)

    async def test_the_expected_message_is_found_behind_earlier_frames(self):
        """The confirmation routinely arrives behind a welcome and a heartbeat."""
        from pywrkr.workers import run_user_simulation

        steps = [
            ScenarioStep(
                path=self.ws_url("/feed"),
                ws=self.ws_url("/feed"),
                name="subscribe",
                send='{"channel":"orders"}',
                expect_message_contains="subscribed",
            )
        ]
        stats, _ = await run_user_simulation(
            self.scenario_config(steps), install_signal_handlers=False
        )
        self.assertEqual(stats.errors, 0)
        self.assertGreater(stats.ws.unexpected_replies, 0)

    async def test_a_message_that_never_arrives_fails_the_step(self):
        from pywrkr.workers import run_user_simulation

        steps = [
            ScenarioStep(
                path=self.ws_url("/feed"),
                ws=self.ws_url("/feed"),
                name="subscribe",
                send='{"channel":"orders"}',
                expect_message_contains="this-never-arrives",
            )
        ]
        config = self.scenario_config(steps, duration=1.0, timeout_sec=0.3)
        stats, _ = await run_user_simulation(config, install_signal_handlers=False)
        self.assertGreater(stats.errors, 0)
        self.assertGreater(stats.ws.reply_timeouts, 0)

    async def test_hold_keeps_the_socket_open_and_counts_pushed_messages(self):
        from pywrkr.workers import run_user_simulation

        steps = [
            ScenarioStep(
                path=self.ws_url("/push"),
                ws=self.ws_url("/push"),
                name="listen",
                hold=0.3,
            )
        ]
        stats, _ = await run_user_simulation(
            self.scenario_config(steps, duration=1.0), install_signal_handlers=False
        )
        self.assertGreater(stats.ws.messages_received, 5)

    async def test_a_peer_drop_during_hold_with_an_extract_failure_is_charged_once(self):
        from pywrkr.config import parse_extract_spec
        from pywrkr.workers import run_user_simulation

        steps = [
            ScenarioStep(
                path=self.ws_url("/hangup"),
                ws=self.ws_url("/hangup"),
                name="listen",
                hold=0.5,
                extract=parse_extract_spec({"sid": {"json": "$.sid"}}, "step"),
            )
        ]
        stats, _ = await run_user_simulation(
            self.scenario_config(steps, duration=1.0), install_signal_handlers=False
        )
        self.assertGreater(stats.error_types["ws_closed_by_peer"], 0)
        self.assertGreater(stats.extract_failures, 0)
        # One attempt, one error: the drop and the failed extraction are the
        # same attempt, so errors never exceed total_requests.
        self.assertEqual(stats.errors, stats.total_requests)

    async def test_a_ws_step_closes_its_socket(self):
        from pywrkr.workers import run_user_simulation

        steps = [
            ScenarioStep(
                path=self.ws_url("/feed"),
                ws=self.ws_url("/feed"),
                name="subscribe",
                send='{"channel":"o"}',
                expect_message_contains="subscribed",
            )
        ]
        await run_user_simulation(
            self.scenario_config(steps, duration=0.5), install_signal_handlers=False
        )
        await self.server.wait_for_closes(1)
        self.assertTrue(self.server.closes)
        self.assertTrue(all(code == 1000 for code in self.server.closes), self.server.closes)

    async def test_a_refused_upgrade_fails_the_step_rather_than_the_run(self):
        from pywrkr.workers import run_user_simulation

        steps = [
            ScenarioStep(path=self.ws_url("/deny"), ws=self.ws_url("/deny"), name="denied"),
        ]
        stats, _ = await run_user_simulation(
            self.scenario_config(steps, duration=0.5), install_signal_handlers=False
        )
        self.assertGreater(stats.errors, 0)
        self.assertIn("denied", stats.step_errors)

    async def test_a_backend_without_websocket_support_says_so(self):
        from pywrkr.websockets import WsStepOutcome
        from pywrkr.workers import _run_ws_step

        class NoWs:
            def raw_websocket_session(self):
                return None

        outcome = await _run_ws_step(
            ScenarioStep(path="ws://h/f", ws="ws://h/f"),
            "ws://h/f",
            {},
            NoWs(),
            None,
            WorkerStats(),
            "step",
            0,
            None,
            asyncio.Event(),
            5.0,
        )
        self.assertIsInstance(outcome, WsStepOutcome)
        self.assertFalse(outcome.ok)
        self.assertIn("aiohttp backend", outcome.error)


class TestWebSocketDistributed(unittest.TestCase):
    """Distributed WebSocket mode is not implemented; make that unambiguous."""

    def test_master_mode_rejects_a_websocket_target(self):
        from io import StringIO

        parser = _build_parser()
        argv = ["wss://host/feed", "--master", "--expect-workers", "2"]
        with (
            patch("sys.stderr", new_callable=StringIO) as err,
            patch("sys.argv", ["pywrkr", *argv]),
            self.assertRaises(SystemExit),
        ):
            _parse_and_validate_args(parser, parser.parse_args(argv))
        self.assertIn("not supported", err.getvalue())

    def test_a_scenario_ws_step_survives_the_wire(self):
        """A distributed scenario must not silently become an HTTP request."""
        from pywrkr.distributed import _deserialize_scenario_step, _serialize_scenario_step

        step = ScenarioStep(
            path="ws://h/feed?auth=${token}",
            ws="ws://h/feed?auth=${token}",
            name="subscribe",
            send='{"op":"subscribe"}',
            expect_message_contains="subscribed",
            hold=2.5,
        )
        restored = _deserialize_scenario_step(_serialize_scenario_step(step))
        self.assertTrue(restored.is_websocket)
        self.assertEqual(restored.ws, step.ws)
        self.assertEqual(restored.send, step.send)
        self.assertEqual(restored.expect_message_contains, step.expect_message_contains)
        self.assertEqual(restored.hold, 2.5)

    def test_an_http_step_still_round_trips_as_http(self):
        from pywrkr.distributed import _deserialize_scenario_step, _serialize_scenario_step

        restored = _deserialize_scenario_step(
            _serialize_scenario_step(ScenarioStep(path="/api", method="POST"))
        )
        self.assertFalse(restored.is_websocket)
        self.assertEqual(restored.method, "POST")


class TestRawWebSocketSession(unittest.IsolatedAsyncioTestCase):
    async def test_the_aiohttp_backend_exposes_its_session(self):
        """A ws: step must inherit the cookies an earlier HTTP step set."""
        from pywrkr.backends import create_backend

        backend = create_backend(BenchmarkConfig(url="http://h/"), 4)
        try:
            async with backend.create_session(WorkerStats()) as session:
                self.assertIsInstance(session.raw_websocket_session(), aiohttp.ClientSession)
        finally:
            await backend.aclose()

    def test_the_interface_default_is_no_websocket_support(self):
        from pywrkr.backends import BackendSession

        self.assertIsNone(BackendSession.raw_websocket_session(object()))


if __name__ == "__main__":
    unittest.main()
