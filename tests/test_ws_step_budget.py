"""Scenario ``ws:`` steps respect the end of the run (#693) and share one TLS context (#695)."""

from __future__ import annotations

import asyncio
import ssl
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiohttp import web

import pywrkr
from pywrkr.backends import ssl_context_from
from pywrkr.config import (
    BenchmarkConfig,
    Interrupt,
    Scenario,
    ScenarioStep,
    SSLConfig,
    parse_extract_spec,
)
from pywrkr.exit_codes import EXIT_INTERRUPTED
from pywrkr.reporting import parse_threshold
from pywrkr.workers import run_benchmark, run_user_simulation
from tests.helpers import OPENSSL, make_test_pki

#: Fails a hung run instead of the whole test session. Never reached by a run that works.
HANG_LIMIT = 20


class WsStepServerCase(unittest.IsolatedAsyncioTestCase):
    """A server whose WebSocket peers misbehave, one way per path."""

    ssl_context: ssl.SSLContext | None = None

    async def asyncSetUp(self) -> None:
        self.release = asyncio.Event()
        self.opened = asyncio.Event()
        app = web.Application()
        app.router.add_get("/login", self.login)
        app.router.add_get("/{mode}", self.socket)
        self.runner = web.AppRunner(app, shutdown_timeout=1)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=self.ssl_context).start()
        self.netloc = f"127.0.0.1:{self.runner.addresses[0][1]}"

    async def asyncTearDown(self) -> None:
        self.release.set()
        await self.runner.cleanup()

    async def login(self, request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def socket(self, request: web.Request) -> web.WebSocketResponse:
        mode = request.match_info["mode"]
        if mode == "no-handshake":
            await self.release.wait()
        if mode == "slow-handshake":
            await asyncio.sleep(1)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.opened.set()
        if mode == "peer-close":
            await ws.receive()
            await ws.close()
            return ws
        if mode == "reply-then-deaf":
            await ws.receive()
            await ws.send_str("update")
        if mode in ("deaf", "reply-then-deaf"):
            # Reads nothing, so it neither takes a large message nor answers a close.
            assert request.transport is not None
            request.transport.pause_reading()
            await self.release.wait()
            request.transport.abort()
        async for _ in ws:
            if mode == "echo":
                await ws.send_str("update")
        return ws

    def step(self, mode: str, **kwargs) -> ScenarioStep:
        scheme = "wss" if self.ssl_context else "ws"
        url = f"{scheme}://{self.netloc}/{mode}"
        if "hold" not in kwargs:
            kwargs = {"send": "sub", "expect_message_contains": "update", **kwargs}
        return ScenarioStep(name="feed", path=url, ws=url, **kwargs)

    async def run_steps(self, *steps: ScenarioStep, interrupt: Interrupt | None = None, **kwargs):
        config = BenchmarkConfig(
            url=kwargs.pop("url", f"http://{self.netloc}/"),
            think_time=0,
            _quiet=True,
            scenario=Scenario(steps=list(steps)),
            thresholds=[parse_threshold("error_rate < 1")],
            **{"connections": 2, "duration": None, "timeout_sec": 30, **kwargs},
        )
        run = run_user_simulation if config.users else run_benchmark
        task = asyncio.create_task(run(config, install_signal_handlers=False, interrupt=interrupt))
        _, hung = await asyncio.wait({task}, timeout=HANG_LIMIT)
        if hung:
            self.release.set()  # the server drops its sockets, which lets the run end
            await task
            self.fail("the run did not end")
        return task.result()


class TestStepCutByTheEndOfTheRun(WsStepServerCase):
    def assert_counted_as_failed(self, stats, code: int) -> None:
        self.assertEqual(stats.step_requests["feed"], 2)
        self.assertEqual(stats.step_errors, {"feed": 2})
        self.assertEqual(stats.errors, 2)
        self.assertEqual(code, 2)

    async def test_missing_reply_is_an_error_when_the_duration_is_shorter_than_the_timeout(self):
        login = ScenarioStep(name="login", path="/login")
        for mode in ({}, {"users": 2}):
            with self.subTest(**mode):
                stats, code = await self.run_steps(login, self.step("mute"), duration=1, **mode)
                self.assert_counted_as_failed(stats, code)
                self.assertEqual(stats.total_requests, 4)
                self.assertEqual(
                    dict(stats.error_types), {"WsExpect: no message containing 'update'": 2}
                )

    async def test_unanswered_handshake_is_an_error(self):
        extract = parse_extract_spec({"token": {"json": "$.token"}}, "feed")
        stats, code = await self.run_steps(
            self.step("no-handshake", extract=extract), duration=0.5
        )
        self.assert_counted_as_failed(stats, code)
        self.assertEqual(stats.extract_failures, 0)
        self.assertEqual(stats.errors, 2)
        self.assertEqual(sum(stats.error_types.values()), stats.errors)
        self.assertEqual(dict(stats.error_types), {"ws_handshake_timeout": 2})

    async def test_ws_step_expect_peer_close_counts_error_type_once(self):
        extract = parse_extract_spec({"token": {"json": "$.token"}}, "feed")
        stats, _ = await self.run_steps(
            self.step("peer-close", extract=extract), num_requests=2
        )
        self.assertEqual(stats.errors, 2)
        self.assertEqual(stats.extract_failures, 0)
        self.assertEqual(sum(stats.error_types.values()), stats.errors)
        self.assertEqual(dict(stats.error_types), {"ws_closed_by_peer": 2})

    async def test_step_that_was_over_counts_although_the_peer_never_answers_the_close(self):
        for step in (self.step("reply-then-deaf"), self.step("deaf", hold=30)):
            with self.subTest(step=step.ws), patch("pywrkr.workers._STOP_GRACE_SECONDS", 0.3):
                stats, code = await self.run_steps(step, duration=1)
                self.assertEqual(code, 0)
                self.assertEqual(stats.step_requests, {"feed": 2})
                self.assertEqual(stats.errors, 0)
                self.assertEqual(len(stats.latencies), 2)
                self.assertEqual(stats.ws.close_unacked, 2)

    async def test_hold_ends_with_the_run_and_is_not_limited_by_the_timeout(self):
        started = time.monotonic()
        stats, code = await self.run_steps(self.step("mute", hold=30), duration=2, timeout_sec=1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(code, 0)
        self.assertEqual(stats.step_requests, {"feed": 2})
        self.assertEqual(stats.errors, 0)

    async def test_interrupted_step_is_not_counted(self):
        interrupt = Interrupt()

        async def signal_when_open() -> None:
            await self.opened.wait()
            interrupt.handle_signal()

        signaller = asyncio.create_task(signal_when_open())
        with patch("pywrkr.workers._STOP_GRACE_SECONDS", 0.2):
            stats, code = await self.run_steps(
                self.step("mute"), duration=30, connections=1, interrupt=interrupt
            )
        await signaller
        self.assertEqual(stats.total_requests, 0)
        self.assertEqual(stats.errors, 0)
        self.assertEqual(code, EXIT_INTERRUPTED)


class TestStepBudget(WsStepServerCase):
    """A run without a deadline: --timeout is the limit of the whole step."""

    async def test_handshake_and_reply_share_the_timeout(self):
        started = time.monotonic()
        stats, _ = await self.run_steps(
            self.step("slow-handshake"), num_requests=1, connections=1, timeout_sec=2
        )
        # 2s in all. With a budget each it was 1s and then 2s more.
        self.assertLess(time.monotonic() - started, 2.9)
        self.assertEqual(stats.step_errors, {"feed": 1})
        self.assertEqual(stats.ws.connections_opened, 1)

    async def test_message_that_the_peer_does_not_read_is_an_error(self):
        with patch("pywrkr.websockets.DEFAULT_WS_CLOSE_TIMEOUT", 0.1):
            stats, _ = await self.run_steps(
                self.step("deaf", send="x" * 16_000_000), num_requests=2, timeout_sec=1.5
            )
        self.assertEqual(stats.step_errors, {"feed": 2})
        self.assertEqual(dict(stats.error_types), {"WSTimeout": 2})
        self.assertEqual(stats.ws.messages_sent, 0)


@unittest.skipIf(OPENSSL is None, "the openssl command is needed to make a test certificate")
class TestStepTlsContext(WsStepServerCase):
    @classmethod
    def setUpClass(cls) -> None:
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        ca_pem, server_pem, server_key = make_test_pki(Path(tmp.name))
        cls.trusted = SSLConfig(verify=True, ca_bundle=str(ca_pem))
        cls.ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        cls.ssl_context.load_cert_chain(server_pem, server_key)

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        patcher = patch("pywrkr.backends.ssl_context_from", wraps=ssl_context_from)
        self.build = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_one_context_serves_every_step_of_a_run(self):
        # The base URL is http://, so the connector has no context to lend.
        for ssl_config in (SSLConfig(), self.trusted):
            for load in ({"num_requests": 9, "connections": 3}, {"users": 3, "duration": 0.5}):
                with self.subTest(verify=ssl_config.verify, **load):
                    self.build.reset_mock()
                    stats, _ = await self.run_steps(
                        self.step("echo"), ssl_config=ssl_config, **load
                    )
                    self.assertEqual(stats.errors, 0, dict(stats.error_types))
                    self.assertGreaterEqual(stats.total_requests, 3)
                    self.build.assert_called_once_with(ssl_config)

    async def test_https_base_url_keeps_its_own_context(self):
        stats, _ = await self.run_steps(
            ScenarioStep(name="login", path="/login"),
            self.step("echo"),
            url=f"https://{self.netloc}/",
            num_requests=8,
        )
        self.assertEqual(stats.errors, 0, dict(stats.error_types))
        self.assertEqual(self.build.call_count, 2)

    async def test_runs_in_one_process_do_not_share_tls_settings(self):
        """The Python API can run again with other settings in the same process."""
        for ssl_config, errors in (
            (SSLConfig(), 0),
            (SSLConfig(verify=True), 2),  # the test CA is not a system CA
            (self.trusted, 0),
            (SSLConfig(verify=True), 2),
        ):
            with self.subTest(ssl_config=ssl_config):
                result = await pywrkr.arun(
                    f"http://{self.netloc}/",
                    num_requests=2,
                    connections=1,
                    timeout_sec=30,
                    ssl_config=ssl_config,
                    scenario=Scenario(steps=[self.step("echo")]),
                )
                self.assertEqual(result.total_errors, errors)


if __name__ == "__main__":
    unittest.main()
