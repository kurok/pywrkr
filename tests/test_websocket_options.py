"""Option checks for ws:// targets and autofind, and how a closed socket is counted."""

from __future__ import annotations

import asyncio
import unittest
from io import StringIO
from unittest.mock import patch

from aiohttp import WSMsgType, web

from pywrkr import websockets
from pywrkr.config import AutofindConfig, BenchmarkConfig, WebSocketConfig
from pywrkr.main import _build_parser, _parse_and_validate_args
from pywrkr.websockets import run_websocket_benchmark
from pywrkr.workers import run_autofind


class CliCase(unittest.TestCase):
    def setUp(self):
        self.stderr = StringIO()
        patcher = patch("sys.stderr", self.stderr)
        patcher.start()
        self.addCleanup(patcher.stop)

    def parse(self, *argv):
        parser = _build_parser()
        return _parse_and_validate_args(parser, parser.parse_args(list(argv)))

    def rejected(self, *argv) -> str:
        self.stderr.truncate(0)
        self.stderr.seek(0)
        with self.assertRaises(SystemExit) as ctx:
            self.parse(*argv)
        self.assertEqual(ctx.exception.code, 64)
        return self.stderr.getvalue()


class TestAutofindValues(CliCase):
    URL = "http://host/"

    def test_values_that_cannot_work_are_refused(self):
        for flag, value in (
            ("--start-users", "0"),
            ("--start-users", "-1"),
            ("--step-duration", "0"),
            ("--step-duration", "-5"),
            ("--step-duration", "nan"),
            ("--step-duration", "inf"),
            ("--max-p95", "0"),
            ("--max-p95", "-1"),
            ("--max-p95", "nan"),
            ("--max-error-rate", "-1"),
            ("--max-error-rate", "nan"),
            ("--step-multiplier", "nan"),
            ("--step-multiplier", "inf"),
        ):
            with self.subTest(flag=flag, value=value):
                self.assertIn(flag, self.rejected(self.URL, "--autofind", flag, value))

    def test_the_edges_that_work_are_accepted(self):
        self.parse(self.URL, "--autofind", "--start-users", "1", "--max-error-rate", "0")

    def test_run_autofind_refuses_a_step_duration_of_zero(self):
        """It ran 60-second steps: 0 fell back to the default of a user run."""
        for value in (0, -1.0, float("nan")):
            with self.subTest(value=value):
                config = AutofindConfig(url=self.URL, step_duration=value)
                with self.assertRaisesRegex(ValueError, "step_duration"):
                    asyncio.run(run_autofind(config))


class TestWebSocketTargetOptions(CliCase):
    URL = "ws://host/feed"

    def test_streaming_options_are_refused(self):
        for argv in (
            ("--live",),
            ("--export-interval", "5", "--prom-remote-write", "http://push:9091"),
            ("--export-interval", "5"),
        ):
            with self.subTest(argv=argv):
                message = self.rejected(self.URL, *argv)
                self.assertIn(argv[0], message)
                self.assertIn("exported once, at the end", message)

    def test_options_with_no_effect_are_refused(self):
        for argv in (
            ("-t", "99"),
            ("--think-time", "2"),
            ("--think-jitter", "0.1"),
            ("--no-keepalive",),
            ("--no-read-body",),
        ):
            with self.subTest(argv=argv):
                message = self.rejected(self.URL, *argv)
                self.assertIn(argv[0], message)
                self.assertIn("no effect on a ws://", message)

    def test_a_default_value_is_accepted(self):
        self.parse(self.URL, "--think-time", "1.0", "--think-jitter", "0.5", "--keepalive")

    def test_every_ws_option_is_refused_on_an_http_target(self):
        for argv in (
            ("--ws-message-interval", "3"),
            ("--ws-max-message-size", "10"),
            ("--ws-close-timeout", "1"),
            ("--ws-reconnect-delay", "2"),
        ):
            with self.subTest(argv=argv):
                message = self.rejected("http://host/", "-n", "1", *argv)
                self.assertIn(argv[0], message)
                self.assertIn("only apply to a ws://", message)

    def test_the_cookie_message_names_the_option(self):
        message = self.rejected(self.URL, "-C", "a=b")
        self.assertIn("-C/--cookie ", message)
        self.assertNotIn("--cookies", message)

    def test_no_session_cookies_is_accepted(self):
        config, _ = self.parse(self.URL, "--no-session-cookies")
        self.assertFalse(config.session_cookies)

    def test_follow_redirects_is_accepted(self):
        config, _ = self.parse(self.URL, "--follow-redirects")
        self.assertTrue(config.follow_redirects)


class _ServerCase(unittest.IsolatedAsyncioTestCase):
    async def serve(self, routes: dict) -> str:
        app = web.Application()
        for path, handler in routes.items():
            app.router.add_get(path, handler)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        return f"127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


def _config(
    url: str, *, duration: float = 1.0, follow: bool = False, headers=None, auth=None, **ws
):
    return BenchmarkConfig(
        url=url,
        connections=2,
        duration=duration,
        follow_redirects=follow,
        headers=headers or {},
        basic_auth=auth,
        websocket=WebSocketConfig(**ws),
        _quiet=True,
    )


async def _close_now(request):
    ws = web.WebSocketResponse(timeout=0.5)
    await ws.prepare(request)
    await ws.close(code=1001)
    return ws


async def _close_and_hang_up(request):
    """A close frame, then the TCP connection goes at once."""
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws._writer.close(1001, b"")
    request.transport.close()
    return ws


async def _reply_then_hang_up(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    msg = await ws.receive()
    await ws.send_str(msg.data)
    await asyncio.sleep(0.05)
    await ws._writer.close(1001, b"")
    request.transport.close()
    return ws


async def _echo(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    async for msg in ws:
        if msg.type is WSMsgType.TEXT:
            await ws.send_str(msg.data)
    return ws


class TestOneDropPerSocket(_ServerCase):
    def assert_counted_once(self, stats):
        self.assertEqual(stats.ws.connections_opened, 2)
        self.assertEqual(stats.ws.connections_dropped, 2)
        self.assertEqual(stats.errors, 2)
        self.assertEqual(dict(stats.error_types), {"ws_closed_by_peer": 2})
        self.assertEqual(dict(stats.ws.close_codes), {"1001": 2})

    async def test_the_reader_sees_the_close_first(self):
        netloc = await self.serve({"/": _close_now})
        for ws in ({"messages": ["x"], "message_interval": 0.1}, {"messages": ["x"]}, {}):
            with self.subTest(ws=ws):
                stats, _ = await run_websocket_benchmark(_config(f"ws://{netloc}/", **ws))
                self.assert_counted_once(stats)

    async def test_the_sender_sees_the_close_first(self):
        netloc = await self.serve({"/": _close_and_hang_up})
        read = websockets._receive_loop

        async def late_reader(*args):
            await asyncio.sleep(0.3)
            return await read(*args)

        with patch.object(websockets, "_receive_loop", late_reader):
            stats, _ = await run_websocket_benchmark(
                _config(f"ws://{netloc}/", messages=["x"], message_interval=0.05)
            )
        self.assert_counted_once(stats)

    async def test_a_failed_send_between_replies_keeps_the_close_code(self):
        netloc = await self.serve({"/": _reply_then_hang_up})
        stats, _ = await run_websocket_benchmark(
            _config(f"ws://{netloc}/", messages=["x"], message_interval=0.3, expect_reply=True)
        )
        self.assert_counted_once(stats)

    async def test_our_own_shutdown_is_not_a_drop(self):
        netloc = await self.serve({"/": _echo})
        for expect_reply in (False, True):
            with self.subTest(expect_reply=expect_reply):
                stats, _ = await run_websocket_benchmark(
                    _config(
                        f"ws://{netloc}/",
                        duration=0.4,
                        messages=["x"],
                        message_interval=0.01,
                        expect_reply=expect_reply,
                    )
                )
                self.assertEqual(stats.ws.connections_dropped, 0)
                self.assertEqual(stats.errors, 0)


class TestFollowRedirects(_ServerCase):
    async def asyncSetUp(self) -> None:
        self.seen: list = []

        async def target(request):
            """End the run when both sockets are open, however long that takes.

            A client sends its message only after it counted the socket as open.
            """
            self.seen.append(request.headers.copy())
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive()
            await self.both_open.wait()
            await ws.close()
            return ws

        async def redirect(request):
            raise web.HTTPFound(request.query["to"])

        self.other = await self.serve({"/ws": target})
        self.netloc = await self.serve({"/ws": target, "/moved": redirect})

    async def run_to(self, to: str, follow: bool):
        self.both_open = asyncio.Barrier(2)
        config = _config(
            f"ws://{self.netloc}/moved?to={to}",
            duration=30,  # only a limit: every socket ends by itself
            messages=["x"],
            follow=follow,
            headers={"X-Api-Key": "secret", "User-Agent": "mine"},
            auth="user:pass",
        )
        stats, _ = await run_websocket_benchmark(config)
        return stats

    async def test_without_the_option_the_redirect_is_a_failed_handshake(self):
        stats = await self.run_to(f"http://{self.netloc}/ws", follow=False)
        self.assertEqual(stats.ws.connections_opened, 0)
        self.assertEqual(stats.error_types["ws_handshake_302"], 2)
        self.assertEqual(self.seen, [])

    async def test_on_the_same_origin_the_headers_go_along(self):
        for to in ("/ws", f"http://{self.netloc}/ws"):
            with self.subTest(to=to):
                self.seen.clear()
                stats = await self.run_to(to, follow=True)
                self.assertEqual(stats.ws.connections_opened, 2)
                self.assertEqual(stats.redirect_headers_withheld, 0)
                for headers in self.seen:
                    self.assertEqual(headers["X-Api-Key"], "secret")
                    self.assertIn("Authorization", headers)

    async def test_another_origin_gets_no_custom_headers_or_credentials(self):
        stats = await self.run_to(f"http://{self.other}/ws", follow=True)
        self.assertEqual(stats.ws.connections_opened, 2)
        self.assertEqual(stats.redirect_headers_withheld, 2)
        self.assertEqual(len(self.seen), 2)
        for headers in self.seen:
            self.assertNotIn("X-Api-Key", headers)
            self.assertNotIn("Authorization", headers)
            self.assertNotEqual(headers["User-Agent"], "mine")


if __name__ == "__main__":
    unittest.main()
