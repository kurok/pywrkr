#!/usr/bin/env python3
"""Tests for the pluggable HTTP backends and --http2."""

import asyncio
import collections
import gzip
import json
import os
import tempfile
import unittest
from io import StringIO
from unittest.mock import AsyncMock, MagicMock, patch

import pywrkr
from pywrkr.backends import (
    ALL_PHASES,
    HTTP2_INSTALL_HINT,
    HTTPX_PHASES,
    AiohttpBackend,
    BackendResponse,
    BackendUnavailableError,
    H2ConnectionError,
    H2StreamSlotError,
    HttpxBackend,
    _import_httpx,
    build_ssl_context,
    create_backend,
    create_cookie_jar,
    http2_available,
    normalize_http_version,
    target_is_ip_literal,
)
from pywrkr.config import LatencyBreakdown
from pywrkr.main import _build_parser, _parse_and_validate_args

HTTP2_READY = http2_available()
requires_http2 = unittest.skipUnless(HTTP2_READY, "requires pywrkr[http2]")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class TestNormalizeHttpVersion(unittest.TestCase):
    def test_http1(self):
        for raw in ("1.1", "HTTP/1.1", "http/1.0", "1.0"):
            self.assertEqual(normalize_http_version(raw), "1.1", raw)

    def test_http2(self):
        # httpx says "HTTP/2", an ASGI scope says "2", ALPN says "h2".
        for raw in ("2", "HTTP/2", "h2", "2.0"):
            self.assertEqual(normalize_http_version(raw), "2", raw)

    def test_http3(self):
        for raw in ("HTTP/3", "h3"):
            self.assertEqual(normalize_http_version(raw), "3", raw)

    def test_unknown(self):
        for raw in (None, "", "weird"):
            self.assertEqual(normalize_http_version(raw), "unknown", repr(raw))


class TestTargetIsIpLiteral(unittest.TestCase):
    def test_ipv4_and_ipv6(self):
        self.assertTrue(target_is_ip_literal("http://127.0.0.1:8080/x"))
        self.assertTrue(target_is_ip_literal("http://[::1]:8080/"))

    def test_hostname(self):
        self.assertFalse(target_is_ip_literal("https://api.example.com/"))

    def test_no_host(self):
        self.assertFalse(target_is_ip_literal("nonsense"))


class TestBuildSslContext(unittest.TestCase):
    def test_plain_http_gets_none(self):
        self.assertIsNone(build_ssl_context(pywrkr.BenchmarkConfig(url="http://example.com/")))

    def test_https_unverified(self):
        ctx = build_ssl_context(pywrkr.BenchmarkConfig(url="https://example.com/"))
        self.assertIsNotNone(ctx)
        self.assertFalse(ctx.check_hostname)

    def test_https_verified(self):
        config = pywrkr.BenchmarkConfig(
            url="https://example.com/", ssl_config=pywrkr.SSLConfig(verify=True)
        )
        self.assertTrue(build_ssl_context(config).check_hostname)


class TestCookieJarFactory(unittest.IsolatedAsyncioTestCase):
    async def test_sessions_off_yields_dummy(self):
        import aiohttp

        config = pywrkr.BenchmarkConfig(url="http://example.com/", session_cookies=False)
        self.assertIsInstance(create_cookie_jar(config), aiohttp.DummyCookieJar)

    async def test_plain_mode_keeps_the_library_default(self):
        config = pywrkr.BenchmarkConfig(url="http://example.com/")
        self.assertIsNone(create_cookie_jar(config, isolate_cookies=False))

    async def test_ip_target_opens_the_jar(self):
        for url in ("http://127.0.0.1:8080/", "http://[::1]:8080/"):
            config = pywrkr.BenchmarkConfig(url=url)
            for isolate in (True, False):
                with self.subTest(url=url, isolate_cookies=isolate):
                    self.assertTrue(create_cookie_jar(config, isolate)._unsafe)


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------


class TestCreateBackend(unittest.IsolatedAsyncioTestCase):
    async def test_default_is_aiohttp(self):
        backend = create_backend(pywrkr.BenchmarkConfig(url="http://example.com/"), 4)
        self.addAsyncCleanup(backend.aclose)
        self.assertIsInstance(backend, AiohttpBackend)
        self.assertEqual(backend.name, "aiohttp")
        self.assertEqual(backend.phases, ALL_PHASES)
        self.assertIn("HTTP/1.1", backend.describe)

    async def test_connector_limit_is_the_pool_limit(self):
        backend = create_backend(pywrkr.BenchmarkConfig(url="http://example.com/"), 7)
        self.addAsyncCleanup(backend.aclose)
        self.assertEqual(backend.connector.limit, 7)

    async def test_connector_uses_ssl_cleanup_only_when_needed(self):
        config = pywrkr.BenchmarkConfig(url="https://example.com/")
        for needs_cleanup in (True, False):
            with self.subTest(needs_cleanup=needs_cleanup):
                with patch("aiohttp.connector.NEEDS_CLEANUP_CLOSED", needs_cleanup):
                    backend = create_backend(config, 1)
                self.addAsyncCleanup(backend.aclose)
                self.assertEqual(backend.connector._cleanup_closed_disabled, not needs_cleanup)

    async def test_aclose_is_idempotent(self):
        backend = create_backend(pywrkr.BenchmarkConfig(url="http://example.com/"), 1)
        await backend.aclose()
        await backend.aclose()

    @requires_http2
    async def test_http2_selects_httpx(self):
        backend = create_backend(pywrkr.BenchmarkConfig(url="https://example.com/", http2=True), 4)
        self.addAsyncCleanup(backend.aclose)
        self.assertIsInstance(backend, HttpxBackend)
        self.assertEqual(backend.name, "httpx")
        # No hooks for the connection phases.
        self.assertEqual(backend.phases, HTTPX_PHASES)
        self.assertNotIn("dns", backend.phases)

    @requires_http2
    async def test_describe_distinguishes_alpn_from_prior_knowledge(self):
        tls = create_backend(pywrkr.BenchmarkConfig(url="https://example.com/", http2=True), 1)
        clear = create_backend(pywrkr.BenchmarkConfig(url="http://example.com/", http2=True), 1)
        self.addAsyncCleanup(tls.aclose)
        self.addAsyncCleanup(clear.aclose)
        self.assertIn("ALPN", tls.describe)
        self.assertIn("prior knowledge", clear.describe)

    @requires_http2
    async def test_httpx_sessions_share_one_transport(self):
        # Every user used to get its own AsyncClient built with limits=, and
        # Limits is a value object -- so each client owned a pool of that size.
        # -u 200 --http2 -c 10 meant up to 2000 connections and 200 TLS
        # handshakes rather than 10 h2 connections multiplexed across users.
        backend = create_backend(pywrkr.BenchmarkConfig(url="https://example.com/", http2=True), 4)
        self.addAsyncCleanup(backend.aclose)
        sessions = [backend.create_session(pywrkr.WorkerStats()) for _ in range(3)]
        transports = {id(s._client._transport) for s in sessions}
        self.assertEqual(len(transports), 1, "each session built its own transport")
        pool = sessions[0]._client._transport._pool
        self.assertEqual(pool._max_connections, 4)

    @requires_http2
    async def test_one_session_finishing_does_not_close_the_shared_pool(self):
        # A virtual user leaving its `async with` must not take the pool with
        # it: AsyncClient.__aexit__ closes its transport, and that transport
        # belongs to the run, not to the user.
        from aiohttp import web

        async def handle(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.addAsyncCleanup(runner.cleanup)
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/"

        # An https:// config so the transport keeps HTTP/1.1 enabled (ALPN
        # mode). A cleartext config would send an h2c preface, which the
        # HTTP/1.1 test server cannot answer -- that is correct --http2
        # behaviour and not what this test is about.
        backend = create_backend(pywrkr.BenchmarkConfig(url="https://example.com/", http2=True), 4)
        self.addAsyncCleanup(backend.aclose)
        first = backend.create_session(pywrkr.WorkerStats())
        second = backend.create_session(pywrkr.WorkerStats())
        pool = first._client._transport._pool

        async with first:
            resp = await first.send("GET", url, {}, None, 5.0)
            self.assertEqual(resp.status, 200)
        # The pool still holds the keep-alive connection. Calling
        # AsyncClient.__aexit__ here would have closed the shared transport and
        # left this at 0, so the next user pays for a fresh handshake.
        self.assertEqual(
            len(pool.connections), 1, "a finishing user dropped the run's keep-alive connections"
        )

        async with second:
            resp = await second.send("GET", url, {}, None, 5.0)
            self.assertEqual(resp.status, 200)
        self.assertEqual(len(pool.connections), 1)

    async def test_missing_extra_names_the_pip_command(self):
        import sys

        with patch.dict(sys.modules, {"httpx": None}):
            with self.assertRaises(BackendUnavailableError) as ctx:
                _import_httpx()
        self.assertIn(HTTP2_INSTALL_HINT, str(ctx.exception))


class TestHttp2Cli(unittest.TestCase):
    def _parse(self, argv):
        parser = _build_parser()
        return _parse_and_validate_args(parser, parser.parse_args(argv))

    def test_default_is_off(self):
        config, _ = self._parse(["http://example.com"])
        self.assertFalse(config.http2)

    @requires_http2
    def test_flag_reaches_the_config(self):
        config, _ = self._parse(["--http2", "http://example.com"])
        self.assertTrue(config.http2)

    def test_missing_extra_is_a_startup_error(self):
        with (
            patch("pywrkr.main.http2_available", return_value=False),
            self.assertRaises(SystemExit),
            patch("sys.stderr", new_callable=StringIO) as err,
        ):
            self._parse(["--http2", "http://example.com"])
        self.assertIn(HTTP2_INSTALL_HINT, err.getvalue())

    @requires_http2
    def test_latency_breakdown_combination_warns(self):
        with self.assertLogs("pywrkr.main", level="WARNING") as logs:
            self._parse(["--http2", "--latency-breakdown", "http://example.com"])
        self.assertIn("only TTFB and transfer", logs.output[0])


# ---------------------------------------------------------------------------
# Phase availability
# ---------------------------------------------------------------------------


class TestPhaseAvailability(unittest.TestCase):
    def test_full_breakdown_reports_every_phase(self):
        samples = [
            LatencyBreakdown(dns=0.001, connect=0.002, tls=0.003, ttfb=0.01, transfer=0.005)
            for _ in range(5)
        ]
        agg = pywrkr.aggregate_breakdowns(samples)
        for phase in ("dns", "connect", "tls", "ttfb", "transfer", "total"):
            self.assertIn(phase, agg)
        self.assertIn("new_connections", agg)

    def test_reduced_breakdown_omits_unmeasured_phases(self):
        # The httpx backend cannot see DNS/TCP/TLS. Reporting them as 0.00us
        # would invent an impossibly fast connection phase.
        samples = [
            LatencyBreakdown(ttfb=0.01, transfer=0.005, available=HTTPX_PHASES) for _ in range(5)
        ]
        agg = pywrkr.aggregate_breakdowns(samples)
        self.assertIn("ttfb", agg)
        self.assertIn("transfer", agg)
        self.assertIn("total", agg)
        for phase in ("dns", "connect", "tls"):
            self.assertNotIn(phase, agg)

    def test_connection_counts_omitted_when_unobservable(self):
        # "200 new connections" under HTTP/2 would be flatly wrong: that is one
        # connection carrying 200 streams.
        samples = [LatencyBreakdown(ttfb=0.01, available=HTTPX_PHASES) for _ in range(3)]
        agg = pywrkr.aggregate_breakdowns(samples)
        self.assertNotIn("new_connections", agg)
        self.assertNotIn("reused_connections", agg)

    def test_mixed_samples_intersect(self):
        samples = [
            LatencyBreakdown(dns=0.001, ttfb=0.01),
            LatencyBreakdown(ttfb=0.01, available=HTTPX_PHASES),
        ]
        agg = pywrkr.aggregate_breakdowns(samples)
        self.assertIn("ttfb", agg)
        self.assertNotIn("dns", agg)

    def test_empty(self):
        self.assertEqual(pywrkr.aggregate_breakdowns([]), {})


class TestProtocolReporting(unittest.TestCase):
    def _stats(self, versions):
        stats = pywrkr.WorkerStats()
        stats.total_requests = sum(versions.values())
        for version, count in versions.items():
            stats.http_versions[version] = count
        return stats

    def _render(self, versions, http2=True):
        from pywrkr.reporting import _print_console_results

        out = StringIO()
        _print_console_results(
            self._stats(versions),
            1.0,
            1,
            0.0,
            pywrkr.BenchmarkConfig(url="http://example.com/", http2=http2),
            None,
            out,
        )
        return out.getvalue()

    def test_protocol_section_shown_for_http2(self):
        text = self._render({"2": 100})
        self.assertIn("NEGOTIATED PROTOCOL", text)
        self.assertIn("HTTP/2:", text)

    def test_h1_fallback_is_warned_about(self):
        text = self._render({"1.1": 100})
        self.assertIn("did not use HTTP/2", text)
        self.assertIn("not HTTP/2 numbers", text)

    def test_mixed_protocols_warn_about_the_h1_share(self):
        text = self._render({"2": 90, "1.1": 10})
        self.assertIn("10 request(s) did not use HTTP/2", text)

    def test_no_warning_when_all_http2(self):
        self.assertNotIn("did not use HTTP/2", self._render({"2": 50}))

    def test_section_hidden_for_a_plain_http1_run(self):
        self.assertNotIn("NEGOTIATED PROTOCOL", self._render({"1.1": 50}, http2=False))

    def test_json_carries_the_counts(self):
        results = pywrkr.build_results_dict(self._stats({"2": 7}), 1.0, 1)
        self.assertEqual(results["http_versions"], {"2": 7})


class TestStatsPlumbing(unittest.TestCase):
    def test_merge_sums_protocol_counts(self):
        a, b = pywrkr.WorkerStats(), pywrkr.WorkerStats()
        a.http_versions["2"] = 5
        b.http_versions["2"] = 3
        b.http_versions["1.1"] = 2
        merged = pywrkr.merge_stats([a, b])
        self.assertEqual(dict(merged.http_versions), {"2": 8, "1.1": 2})

    def test_distributed_round_trip(self):
        from pywrkr.distributed import _deserialize_stats, _serialize_stats

        stats = pywrkr.WorkerStats()
        stats.http_versions["2"] = 11
        restored = _deserialize_stats(json.loads(json.dumps(_serialize_stats(stats))))
        self.assertEqual(dict(restored.http_versions), {"2": 11})

    def test_config_round_trip(self):
        from pywrkr.distributed import _deserialize_config, _serialize_config

        config = pywrkr.BenchmarkConfig(url="https://example.com", http2=True)
        restored = _deserialize_config(json.loads(json.dumps(_serialize_config(config))))
        self.assertTrue(restored.http2)

    def test_config_default_when_absent(self):
        from pywrkr.distributed import _deserialize_config, _serialize_config

        payload = _serialize_config(pywrkr.BenchmarkConfig(url="https://example.com"))
        del payload["http2"]
        self.assertFalse(_deserialize_config(payload).http2)


# ---------------------------------------------------------------------------
# Integration against a real HTTP/2 server
# ---------------------------------------------------------------------------


GZIP_BODY = gzip.compress(b"z" * 5000)


class _H2Server:
    """A hypercorn server speaking cleartext HTTP/2 (h2c) on an ephemeral port.

    Cleartext keeps the fixture cert-free: there is no ALPN handshake, so the
    client reaches HTTP/2 by prior knowledge, which is exactly the path
    ``--http2`` takes against an ``http://`` target.
    """

    def __init__(self) -> None:
        self.port = 0
        self._shutdown = asyncio.Event()
        self._task: "asyncio.Task | None" = None
        self.protocols: list[str] = []

    async def _app(self, scope, receive, send):
        if scope["type"] != "http":
            return
        self.protocols.append(scope.get("http_version", "?"))
        # Drain the request body. Leaving it unread makes hypercorn's h2 stream
        # bookkeeping blow up on requests that actually carry one.
        while True:
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        if scope.get("path") == "/trickle":
            await self._trickle(send)
            return
        if scope.get("path") == "/hang":
            # Never answers; ends on shutdown.
            await self._shutdown.wait()
            return
        body = b'{"ok": true}'
        extra: list[tuple[bytes, bytes]] = []
        if scope.get("path") == "/gzip":
            body = GZIP_BODY
            extra = [(b"content-encoding", b"gzip")]
        if scope.get("path") == "/vary":
            # Declared lengths alternate between 100 and 101.
            body = b"v" * (100 + self.protocols.count("2") % 2)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    *extra,
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def _trickle(self, send) -> None:
        """Send 1 byte every 0.3 s for about 30 s, stopping early on shutdown.

        The gaps are far below any per-phase read timeout, so only a cap on the
        whole request can end it.
        """
        count = 100
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-length", str(count).encode())],
            }
        )
        try:
            for i in range(count):
                await send({"type": "http.response.body", "body": b"x", "more_body": i < count - 1})
                with __import__("contextlib").suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._shutdown.wait(), timeout=0.3)
                if self._shutdown.is_set():
                    return
        except Exception:  # client went away mid-body; nothing to clean up
            return

    async def start(self) -> None:
        import socket

        from hypercorn.asyncio import serve
        from hypercorn.config import Config

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()

        config = Config()
        config.bind = [f"127.0.0.1:{self.port}"]
        config.accesslog = None
        config.errorlog = None
        self._task = asyncio.create_task(
            serve(self._app, config, shutdown_trigger=self._shutdown.wait)
        )
        await self._wait_ready()

    async def _wait_ready(self) -> None:
        for _ in range(100):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                writer.close()
                await writer.wait_closed()
                return
            except OSError:
                await asyncio.sleep(0.05)
        raise RuntimeError("h2 test server did not come up")

    async def stop(self) -> None:
        self._shutdown.set()
        if self._task is not None:
            with __import__("contextlib").suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._task, timeout=5)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    @property
    def gzip_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/gzip"

    @property
    def vary_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/vary"

    @property
    def hang_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hang"

    @property
    def trickle_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/trickle"


@requires_http2
class TestHttp2Integration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = _H2Server()
        await self.server.start()
        self.addAsyncCleanup(self.server.stop)

    def _config(self, **kwargs):
        defaults = {"connections": 4, "duration": 1.0, "threads": 1, "timeout_sec": 5}
        return pywrkr.BenchmarkConfig(**{"url": self.server.url, **defaults, **kwargs})

    async def _run(self, **kwargs):
        with patch("sys.stdout", new_callable=StringIO) as out:
            stats, code = await pywrkr.run_benchmark(self._config(**kwargs))
        return stats, code, out.getvalue()

    async def test_http2_is_actually_negotiated(self):
        stats, code, text = await self._run(http2=True)
        self.assertEqual(code, 0)
        self.assertGreater(stats.total_requests, 0)
        self.assertEqual(stats.errors, 0)
        # Both ends agree it was HTTP/2.
        self.assertEqual(dict(stats.http_versions), {"2": stats.total_requests})
        self.assertTrue(all(v == "2" for v in self.server.protocols))
        self.assertIn("NEGOTIATED PROTOCOL", text)
        self.assertNotIn("did not use HTTP/2", text)

    async def test_default_backend_stays_http1(self):
        stats, code, _ = await self._run()
        self.assertEqual(code, 0)
        self.assertEqual(dict(stats.http_versions), {"1.1": stats.total_requests})
        self.assertTrue(all(v == "1.1" for v in self.server.protocols))

    async def test_request_count_mode(self):
        stats, _, _ = await self._run(http2=True, duration=None, num_requests=50)
        self.assertEqual(stats.total_requests, 50)
        self.assertEqual(stats.errors, 0)

    async def test_user_simulation_mode(self):
        config = self._config(http2=True, users=3, think_time=0.0, ramp_up=0.0, duration=1.0)
        with patch("sys.stdout", new_callable=StringIO):
            stats, code = await pywrkr.run_user_simulation(config)
        self.assertEqual(code, 0)
        self.assertGreater(stats.total_requests, 3)
        self.assertEqual(dict(stats.http_versions), {"2": stats.total_requests})

    async def test_rate_limited_mode(self):
        stats, _, _ = await self._run(http2=True, rate=50.0, duration=1.0)
        self.assertGreater(stats.total_requests, 0)
        self.assertEqual(stats.errors, 0)

    async def test_thresholds_apply(self):
        stats, code, _ = await self._run(
            http2=True, thresholds=[pywrkr.parse_threshold("p95 < 1us")]
        )
        self.assertEqual(code, 2)

    async def test_scenario_mode(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "scenario.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "name": "h2 flow",
                    "steps": [
                        {"name": "one", "path": "/", "assert_status": 200},
                        {
                            "name": "two",
                            "path": "/next",
                            "assert_status": 200,
                            "extract": {"ok": {"json": "$.ok"}},
                        },
                    ],
                },
                handle,
            )
        config = self._config(
            http2=True,
            users=2,
            think_time=0.0,
            ramp_up=0.0,
            duration=1.0,
            scenario=pywrkr.load_scenario(path),
        )
        with patch("sys.stdout", new_callable=StringIO):
            stats, code = await pywrkr.run_user_simulation(config)
        self.assertEqual(code, 0)
        self.assertEqual(stats.errors, 0)
        self.assertEqual(set(stats.step_latencies), {"one", "two"})
        self.assertEqual(dict(stats.http_versions), {"2": stats.total_requests})

    async def test_latency_breakdown_degrades_without_fake_zeros(self):
        stats, _, text = await self._run(
            http2=True, latency_breakdown=True, num_requests=25, duration=None
        )
        self.assertGreater(len(stats.breakdowns), 0)
        for sample in stats.breakdowns:
            self.assertEqual(sample.available, HTTPX_PHASES)
            self.assertGreater(sample.ttfb, 0.0)
        agg = pywrkr.aggregate_breakdowns(list(stats.breakdowns))
        self.assertIn("ttfb", agg)
        for phase in ("dns", "connect", "tls"):
            self.assertNotIn(phase, agg)
        self.assertIn("TTFB:", text)
        self.assertNotIn("DNS Lookup:", text)
        self.assertIn("not observable on this backend", text)

    async def test_post_body_round_trips(self):
        stats, _, _ = await self._run(
            http2=True, method="POST", body=b'{"hello": 1}', num_requests=10, duration=None
        )
        self.assertEqual(stats.total_requests, 10)
        self.assertEqual(stats.errors, 0)

    async def test_json_output_records_the_protocol(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "results.json")
        await self._run(http2=True, num_requests=20, duration=None, json_output=path)
        with open(path, encoding="utf-8") as handle:
            results = json.load(handle)
        self.assertEqual(results["http_versions"], {"2": 20})

    async def test_verify_length_compares_declared_lengths_over_http2(self):
        common = {"http2": True, "verify_content_length": True, "connections": 1, "duration": None}
        # The compressed size differs from the decoded one, which is not an error.
        stats, _, _ = await self._run(url=self.server.gzip_url, num_requests=4, **common)
        self.assertEqual(stats.content_length_errors, 0)
        # Half of the responses declare another length than the first one.
        stats, _, _ = await self._run(url=self.server.vary_url, num_requests=10, **common)
        self.assertEqual(stats.content_length_errors, 5)

    async def test_gzip_response_is_recorded_despite_lower_case_headers(self):
        """httpx hands over lower-case header names; the lookup must not miss (#450)."""
        stats, _, text = await self._run(
            http2=True, url=self.server.gzip_url, num_requests=4, duration=None
        )
        self.assertEqual(dict(stats.http_versions), {"2": 4})
        self.assertEqual(dict(stats.content_encodings), {"gzip": 4})
        self.assertEqual(stats.total_bytes, 4 * 5000)
        self.assertEqual(stats.total_wire_bytes, 4 * len(GZIP_BODY))
        self.assertEqual(stats.wire_bytes_responses, 4)
        self.assertIn("Body Encoding:", text)


@requires_http2
class TestHttpxTotalTimeout(unittest.IsolatedAsyncioTestCase):
    """--timeout caps the whole request on httpx, as it does on aiohttp (#377)."""

    async def asyncSetUp(self):
        self.server = _H2Server()
        await self.server.start()
        self.addAsyncCleanup(self.server.stop)

    def _config(self, **kwargs):
        defaults = {
            "url": self.server.trickle_url,
            "connections": 1,
            "duration": 1.0,
            "threads": 1,
            "timeout_sec": 10,
            "http2": True,
        }
        return pywrkr.BenchmarkConfig(**{**defaults, **kwargs})

    def _assert_timed_out(self, stats, code):
        self.assertGreaterEqual(stats.total_requests, 1)
        self.assertGreaterEqual(stats.error_types["TimeoutError"], 1)
        self.assertLessEqual(stats.errors, stats.total_requests)
        self.assertEqual(code, 1)

    async def test_duration_mode_counts_a_trickling_response(self):
        loop = asyncio.get_running_loop()
        started = loop.time()
        with patch("sys.stdout", new_callable=StringIO):
            stats, code = await pywrkr.run_benchmark(self._config())
        self.assertLess(loop.time() - started, 3.2)
        self._assert_timed_out(stats, code)

    async def test_duration_mode_with_latency_breakdown(self):
        loop = asyncio.get_running_loop()
        started = loop.time()
        with patch("sys.stdout", new_callable=StringIO):
            stats, code = await pywrkr.run_benchmark(self._config(latency_breakdown=True))
        self.assertLess(loop.time() - started, 3.2)
        self._assert_timed_out(stats, code)

    async def test_user_simulation_mode(self):
        loop = asyncio.get_running_loop()
        started = loop.time()
        config = self._config(users=1, think_time=0.0, ramp_up=0.0)
        with patch("sys.stdout", new_callable=StringIO):
            stats, code = await pywrkr.run_user_simulation(config)
        self.assertLess(loop.time() - started, 3.2)
        self._assert_timed_out(stats, code)

    async def test_request_count_mode_uses_timeout_as_total(self):
        loop = asyncio.get_running_loop()
        started = loop.time()
        config = self._config(duration=None, num_requests=1, timeout_sec=1)
        with patch("sys.stdout", new_callable=StringIO):
            stats, code = await pywrkr.run_benchmark(config)
        self.assertLess(loop.time() - started, 3.0)
        self.assertEqual(stats.total_requests, 1)
        self.assertEqual(stats.error_types["TimeoutError"], 1)
        self.assertEqual(stats.errors, 1)
        self.assertEqual(code, 1)

    async def _session(self, **kwargs):
        config = self._config(**kwargs)
        backend = create_backend(config, 2)
        self.addAsyncCleanup(backend.aclose)
        session = backend.create_session(pywrkr.WorkerStats())
        return backend, session

    async def test_send_raises_timeout_error_without_breakdown(self):
        backend, session = await self._session()
        async with session:
            with self.assertRaises(TimeoutError):
                await session.send("GET", self.server.trickle_url, {}, None, 0.3)
        self.assertIn(TimeoutError, backend.transport_errors)

    async def test_send_raises_timeout_error_with_breakdown(self):
        _, session = await self._session(latency_breakdown=True)
        async with session:
            with self.assertRaises(TimeoutError):
                await session.send("GET", self.server.trickle_url, {}, None, 0.3, trace_ctx={})

    async def _many_timeouts(self, url: str):
        # 50 workers on one pooled connection time out repeatedly; far more
        # than the 100 streams an h2 connection allows, so a leaked stream per
        # timeout would show up as LocalProtocolError. A slow CI runner (macOS)
        # managed only 100 at 3 s / 0.3 s, so the margin is now about 10x.
        config = self._config(
            url=url, connections=50, duration=4.0, timeout_sec=0.2, latency_breakdown=False
        )
        with patch("sys.stdout", new_callable=StringIO):
            stats, code = await pywrkr.run_benchmark(config)
        # More failures than the 100 streams an h2 connection allows. Some are
        # counted as the mapped httpcore errors, not as timeouts.
        failed = sum(
            stats.error_types[name]
            for name in ("TimeoutError", "H2StreamSlotError", "H2ConnectionError")
        )
        self.assertGreater(failed, 100)
        self.assertNotIn("LocalProtocolError", stats.error_types)
        self.assertEqual(code, 1)
        # The same pool still serves a fast request.
        backend = create_backend(config, 50)
        self.addAsyncCleanup(backend.aclose)
        session = backend.create_session(pywrkr.WorkerStats())
        async with session:
            resp = await session.send("GET", self.server.url, {}, None, 5)
        self.assertEqual(resp.status, 200)

    async def test_many_timeouts_do_not_leak_h2_streams_trickle(self):
        await self._many_timeouts(self.server.trickle_url)

    async def test_many_timeouts_do_not_leak_h2_streams_hang(self):
        await self._many_timeouts(self.server.hang_url)

    async def test_many_timeouts_on_one_connection_then_fast_request(self):
        backend = create_backend(self._config(), 1)
        self.addAsyncCleanup(backend.aclose)
        session = backend.create_session(pywrkr.WorkerStats())
        async with session:
            for url in (self.server.trickle_url, self.server.hang_url):
                for _ in range(101):
                    with self.assertRaises(TimeoutError):
                        await session.send("GET", url, {}, None, 0.01)
            resp = await session.send("GET", self.server.url, {}, None, 5)
        self.assertEqual(resp.status, 200)

    async def _cancel_connect_waiter(self, backend, session, *, timeout):
        import httpcore

        connecting = asyncio.Event()
        release = asyncio.Event()
        waiting = asyncio.Event()
        connect = httpcore.AsyncHTTPConnection._connect

        def send():
            return session.send("GET", self.server.url, {}, None, 5)

        async def hold_connect(conn, request):
            connecting.set()
            await release.wait()
            return await connect(conn, request)

        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            with patch.object(httpcore.AsyncHTTPConnection, "_connect", hold_connect):
                first = tasks.create_task(send())
                await connecting.wait()
                (conn,) = backend._transport._pool.connections
                self.addAsyncCleanup(conn.aclose)
                handle = conn.handle_async_request

                async def wait_for_connect(request):
                    waiting.set()
                    return await handle(request)

                # Cancel while the second request waits for the first's lock.
                # httpcore 1.0.9 drops the connection from the pool here, even
                # though the first request can still open a socket on it.
                with patch.object(conn, "handle_async_request", wait_for_connect):
                    if timeout:
                        # Fire the last-resort timeout at the first suspension.
                        with patch("pywrkr.backends._TOTAL_TIMEOUT_MARGIN", -5):
                            with self.assertRaises(TimeoutError):
                                await send()
                        self.assertTrue(waiting.is_set())
                    else:
                        second = tasks.create_task(send())
                        await waiting.wait()
                        second.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await second
                release.set()
                self.assertEqual((await first).status, 200)
        return conn

    async def test_cancelled_waiter_does_not_leak_the_connecting_socket(self):
        backend, session = await self._session(keepalive=False)
        async with session:
            first = await self._cancel_connect_waiter(backend, session, timeout=False)
            second = await self._cancel_connect_waiter(backend, session, timeout=True)
            self.assertTrue(first.is_closed())  # repeated cancellations don't accumulate sockets
        await backend.aclose()
        self.assertTrue(second.is_closed())

    async def test_last_resort_cancellation_does_not_leak_streams(self):
        # A negative margin makes the cancelling timeout fire before httpx's own,
        # as it does when the event loop lags. Each cancelled request used to
        # leave its h2 stream open; after 100 the connection refused everything.
        backend = create_backend(self._config(), 1)
        self.addAsyncCleanup(backend.aclose)
        session = backend.create_session(pywrkr.WorkerStats())
        async with session:
            with patch("pywrkr.backends._TOTAL_TIMEOUT_MARGIN", -0.2):
                for url in (self.server.trickle_url, self.server.hang_url):
                    for _ in range(105):
                        with self.assertRaises(TimeoutError):
                            await session.send("GET", url, {}, None, 0.25)
            resp = await session.send("GET", self.server.url, {}, None, 5)
        self.assertEqual(resp.status, 200)

    async def test_last_resort_cancellation_under_concurrency(self):
        backend = create_backend(self._config(), 50)
        self.addAsyncCleanup(backend.aclose)
        errors: collections.Counter = collections.Counter()
        messages: list[str] = []
        session = backend.create_session(pywrkr.WorkerStats())

        async def worker(url):
            for _ in range(6):
                try:
                    await session.send("GET", url, {}, None, 0.25)
                except Exception as exc:
                    errors[type(exc).__name__] += 1
                    messages.append(str(exc))

        async with session:
            with patch("pywrkr.backends._TOTAL_TIMEOUT_MARGIN", -0.2):
                await asyncio.gather(
                    *(worker(u) for u in (self.server.trickle_url, self.server.hang_url) * 30)
                )
            # No retry or tolerance here: a pool that cannot serve a plain
            # request after the cancellations is the bug this test is about.
            resp = await session.send("GET", self.server.url, {}, None, 5)
        # Cancelling dozens of requests at once makes hypercorn drop the
        # connection (it answers with GOAWAY), and streams still running on it
        # then fail with other errors, so "only TimeoutError" cannot be demanded
        # here. What must not happen is the h2 stream limit filling up with
        # leaks, and timeouts must still dominate.
        self.assertFalse([m for m in messages if "Max outbound streams" in m], errors)
        # H2StreamSlotError is httpcore's over-released semaphore on a connection
        # whose set-up the cancellations cut off (httpcore 1.0.9, unshielded
        # init loop). It cannot be avoided from here, so it is bounded on its
        # own and the rest must still be timeouts.
        slot_errors = errors["H2StreamSlotError"]
        self.assertLessEqual(slot_errors, 0.15 * sum(errors.values()), errors)
        self.assertGreaterEqual(
            errors["TimeoutError"], 0.9 * (sum(errors.values()) - slot_errors), errors
        )
        self.assertEqual(resp.status, 200)

    async def test_over_released_semaphore_is_a_counted_transport_error(self):
        backend, session = await self._session()
        calls = []

        async def broken(request, deadline, collect):
            calls.append(1)
            raise ValueError("semaphore released too many times")

        async with session:
            with patch.object(session, "_send_with_deadline", broken):
                with self.assertRaises(H2StreamSlotError) as ctx:
                    await session.send("GET", self.server.url, {}, None, 5)
        self.assertIsInstance(ctx.exception.__cause__, ValueError)
        self.assertEqual(len(calls), 1)  # never retried
        self.assertEqual(backend.generation, 1)  # pool retired
        self.assertIn(H2StreamSlotError, backend.transport_errors)
        self.assertEqual(H2StreamSlotError.__name__, "H2StreamSlotError")

    async def test_over_released_semaphore_retires_without_closing(self):
        import httpcore

        backend, session = await self._session()
        inner = MagicMock(spec=httpcore.AsyncHTTP2Connection)
        inner._events = {}
        conn = MagicMock()
        conn._connection = inner
        conn.aclose = AsyncMock()
        pool = MagicMock()
        pool.connections = [conn]

        async def broken(request, deadline, collect):
            raise ValueError("semaphore released too many times")

        async with session:
            with patch.object(backend, "_transport", MagicMock(_pool=pool)):
                with patch.object(session, "_send_with_deadline", broken):
                    with self.assertRaises(H2StreamSlotError):
                        await session.send("GET", self.server.url, {}, None, 5)
        self.assertTrue(inner._connection_error)
        conn.aclose.assert_not_called()

    async def test_other_value_errors_are_not_mapped_or_evicted(self):
        backend, session = await self._session()

        async def broken(request, deadline, collect):
            raise ValueError("something else")

        async with session:
            with patch.object(session, "_send_with_deadline", broken):
                with self.assertRaises(ValueError):
                    await session.send("GET", self.server.url, {}, None, 5)
        self.assertEqual(backend.generation, 0)

    async def test_over_release_while_closing_a_complete_response_keeps_it(self):
        backend, session = await self._session()
        real_send = session._client.send

        async def send(request, stream=False):
            resp = await real_send(request, stream=stream)
            real_aclose = resp.aclose
            calls = []

            async def aclose():
                # httpx closes once itself as the body ends; the failure is on
                # the explicit close that follows.
                calls.append(1)
                await real_aclose()
                if len(calls) > 1:
                    raise ValueError("semaphore released too many times")

            resp.aclose = aclose
            return resp

        async with session:
            with patch.object(session._client, "send", send):
                resp = await session.send("GET", self.server.url, {}, None, 5)
        self.assertEqual(resp.status, 200)
        self.assertEqual(backend.generation, 1)

    async def _retire(self, close=True, **inner_attrs):
        import httpcore

        backend = create_backend(self._config(), 2)
        self.addAsyncCleanup(backend.aclose)
        inner = MagicMock(spec=httpcore.AsyncHTTP2Connection)
        inner._sent_connection_init = True
        inner._max_streams = 1
        inner._events = {}
        inner._init_lock = MagicMock(_anyio_lock=MagicMock(locked=MagicMock(return_value=False)))
        inner._connection_error = False
        # Set-up took 3 of 99 slots before it was cut off: 97 left, 1 wanted.
        inner._max_streams_semaphore = MagicMock(_anyio_semaphore=MagicMock(value=97))
        for name, value in inner_attrs.items():
            setattr(inner, name, value)
        conn = MagicMock()
        conn._connection = inner
        conn.aclose = AsyncMock()
        pool = MagicMock()
        pool.connections = [conn]
        with patch.object(backend, "_transport", MagicMock(_pool=pool)):
            await backend.retire_cut_off_setups(close=close)
        return inner, conn, backend

    async def test_cut_off_setup_is_retired_and_closed(self):
        inner, conn, backend = await self._retire()
        self.assertTrue(inner._connection_error)
        conn.aclose.assert_awaited_once()
        self.assertEqual(backend.generation, 0)  # independent of the generation counter

    async def test_cut_off_setup_with_streams_running_is_not_closed(self):
        inner, conn, _ = await self._retire(_events={3: []})
        self.assertTrue(inner._connection_error)
        conn.aclose.assert_not_called()

    async def test_cut_off_setup_is_not_closed_with_close_false(self):
        inner, conn, _ = await self._retire(close=False)
        self.assertTrue(inner._connection_error)
        conn.aclose.assert_not_called()

    async def test_setup_in_progress_or_finished_is_left_alone(self):
        locked = MagicMock(_anyio_lock=MagicMock(locked=MagicMock(return_value=True)))
        for attrs in (
            {"_init_lock": locked},  # init lock held: still setting up
            {"_max_streams": 100},  # server limit known: set-up completed
            {"_sent_connection_init": False},
            # Healthy, waiting for the server's SETTINGS: the one slot taken
            # by the set-up loop is all that is left.
            {"_max_streams_semaphore": MagicMock(_anyio_semaphore=MagicMock(value=1))},
        ):
            inner, conn, _ = await self._retire(**attrs)
            self.assertFalse(inner._connection_error, attrs)
            conn.aclose.assert_not_called()

    async def test_raw_h2_protocol_error_on_closed_connection_is_retried_once(self):
        import h2.exceptions

        backend, session = await self._session()
        calls = []
        real = session._send_with_deadline

        async def flaky(request, deadline, collect):
            calls.append(1)
            if len(calls) == 1:
                raise h2.exceptions.ProtocolError(
                    "Invalid input ConnectionInputs.SEND_SETTINGS in state ConnectionState.CLOSED"
                )
            return await real(request, deadline, collect)

        async with session:
            with patch.object(session, "_send_with_deadline", flaky):
                resp = await session.send("GET", self.server.url, {}, None, 5)
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(calls), 2)

    async def test_raw_h2_protocol_error_twice_is_a_counted_transport_error(self):
        import h2.exceptions

        backend, session = await self._session()
        calls = []

        async def broken(request, deadline, collect):
            calls.append(1)
            raise h2.exceptions.ProtocolError(
                "Invalid input ConnectionInputs.SEND_SETTINGS in state ConnectionState.CLOSED"
            )

        async with session:
            with patch.object(session, "_send_with_deadline", broken):
                with self.assertRaises(H2ConnectionError) as ctx:
                    await session.send("GET", self.server.url, {}, None, 5)
        self.assertIsInstance(ctx.exception.__cause__, h2.exceptions.ProtocolError)
        self.assertEqual(len(calls), 2)  # one retry, no more
        self.assertEqual(backend.generation, 1)
        self.assertIn(H2ConnectionError, backend.transport_errors)

    async def test_other_raw_h2_and_anyio_errors_are_counted_not_retried(self):
        import anyio
        import h2.exceptions

        for exc in (
            h2.exceptions.StreamClosedError(1),
            anyio.ClosedResourceError(),
            anyio.BrokenResourceError(),
            anyio.EndOfStream(),
        ):
            backend, session = await self._session()
            calls = []

            async def broken(request, deadline, collect, exc=exc, calls=calls):
                calls.append(1)
                raise exc

            async with session:
                with patch.object(session, "_send_with_deadline", broken):
                    with self.assertRaises(H2ConnectionError):
                        await session.send("GET", self.server.url, {}, None, 5)
            self.assertEqual(len(calls), 1, exc)

    async def test_raw_h2_protocol_error_does_not_crash_a_worker(self):
        import h2.exceptions

        config = self._config(
            url=self.server.url, connections=3, duration=1.0, timeout_sec=2, latency_breakdown=False
        )

        async def broken(self_, request, deadline, collect):
            raise h2.exceptions.ProtocolError(
                "Invalid input ConnectionInputs.SEND_SETTINGS in state ConnectionState.CLOSED"
            )

        with self.assertNoLogs("pywrkr.workers", level="ERROR"):
            with patch("pywrkr.backends.HttpxSession._send_with_deadline", broken):
                with patch("sys.stdout", new_callable=StringIO):
                    stats, code = await pywrkr.run_benchmark(config)
        self.assertGreater(stats.error_types["H2ConnectionError"], 0)
        self.assertEqual(stats.error_types["H2ConnectionError"], stats.errors)
        self.assertEqual(code, 1)

    async def test_send_headers_on_closed_connection_is_retried_once(self):
        _, session = await self._session()
        calls = []
        real = session._send_with_deadline

        async def flaky(request, deadline, collect):
            calls.append(1)
            if len(calls) == 1:
                raise session._httpx.LocalProtocolError(
                    "Invalid input ConnectionInputs.SEND_HEADERS in state ConnectionState.CLOSED"
                )
            return await real(request, deadline, collect)

        async with session:
            with patch.object(session, "_send_with_deadline", flaky):
                resp = await session.send("GET", self.server.url, {}, None, 5)
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(calls), 2)

    async def test_send_data_on_closed_connection_is_not_retried(self):
        _, session = await self._session()
        calls = []

        async def broken(request, deadline, collect):
            calls.append(1)
            raise session._httpx.LocalProtocolError(
                "Invalid input ConnectionInputs.SEND_DATA in state ConnectionState.CLOSED"
            )

        async with session:
            with patch.object(session, "_send_with_deadline", broken):
                with self.assertRaises(session._httpx.LocalProtocolError):
                    await session.send("POST", self.server.url, {}, b"x", 5)
        self.assertEqual(len(calls), 1)

    async def test_eviction_only_touches_idle_h2_connections(self):
        import httpcore

        backend = create_backend(self._config(), 4)
        self.addAsyncCleanup(backend.aclose)

        def pooled(inner_cls, events):
            inner = MagicMock(spec=inner_cls)
            inner._events = events
            conn = MagicMock()
            conn._connection = inner
            conn.aclose = AsyncMock()
            return conn, inner

        h1_conn, h1 = pooled(httpcore.AsyncHTTP11Connection, {})
        busy_conn, busy = pooled(httpcore.AsyncHTTP2Connection, {1: []})
        idle_conn, idle = pooled(httpcore.AsyncHTTP2Connection, {})
        unconnected = MagicMock()
        unconnected._connection = None
        unconnected.aclose = AsyncMock()
        pool = MagicMock()
        pool.connections = [h1_conn, busy_conn, idle_conn, unconnected]
        with patch.object(backend, "_transport", MagicMock(_pool=pool)):
            # A cancellation retires h2 connections but closes nothing.
            await backend.evict_connections(backend.generation, close=False)
            for conn in (h1_conn, busy_conn, idle_conn, unconnected):
                conn.aclose.assert_not_called()
            self.assertIs(busy._connection_error, True)
            self.assertIs(idle._connection_error, True)
            self.assertNotIn("_connection_error", h1.__dict__)

            # The last-resort path closes only the idle h2 connection.
            await backend.evict_connections(backend.generation)
            idle_conn.aclose.assert_awaited_once()
            for conn in (h1_conn, busy_conn, unconnected):
                conn.aclose.assert_not_called()

    async def test_client_still_works_after_a_timeout(self):
        for breakdown in (False, True):
            with self.subTest(latency_breakdown=breakdown):
                _, session = await self._session(latency_breakdown=breakdown)
                trace = {} if breakdown else None
                async with session:
                    with self.assertRaises(TimeoutError):
                        await session.send(
                            "GET", self.server.trickle_url, {}, None, 0.3, trace_ctx=trace
                        )
                    resp = await session.send("GET", self.server.url, {}, None, 5, trace_ctx=trace)
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.http_version, "2")


class _TrickleH1Server:
    """aiohttp server that trickles 1 byte every 0.3 s on HTTP/1.1."""

    def __init__(self) -> None:
        self.port = 0
        self._runner = None

    async def start(self) -> None:
        from aiohttp import web

        async def handler(request):
            resp = web.StreamResponse()
            resp.content_length = 100
            await resp.prepare(request)
            for _ in range(100):
                await resp.write(b"x")
                await asyncio.sleep(0.3)
            return resp

        app = web.Application()
        app.router.add_get("/", handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


class TestAiohttpTotalTimeoutUnchanged(unittest.IsolatedAsyncioTestCase):
    async def test_trickling_response_times_out_on_aiohttp(self):
        server = _TrickleH1Server()
        await server.start()
        self.addAsyncCleanup(server.stop)
        config = pywrkr.BenchmarkConfig(
            url=f"http://127.0.0.1:{server.port}/",
            connections=1,
            duration=1.0,
            threads=1,
            timeout_sec=10,
        )
        loop = asyncio.get_running_loop()
        started = loop.time()
        with patch("sys.stdout", new_callable=StringIO):
            stats, code = await pywrkr.run_benchmark(config)
        self.assertLess(loop.time() - started, 3.2)
        self.assertGreaterEqual(stats.total_requests, 1)
        self.assertGreaterEqual(stats.error_types["TimeoutError"], 1)
        self.assertLessEqual(stats.errors, stats.total_requests)
        self.assertEqual(code, 1)


class TestBackendResponseShape(unittest.TestCase):
    def test_is_slotted(self):
        resp = BackendResponse(status=200, body=b"x", headers={}, http_version="2")
        self.assertFalse(hasattr(resp, "__dict__"))


if __name__ == "__main__":
    unittest.main()
