#!/usr/bin/env python3
"""A target's response must not end a virtual user or flood the error breakdown (#504).

A value extracted from a response is used in later requests. Some values raised
an exception nothing handled (an unpaired surrogate in a body or WebSocket
message, an unsendable URL or header under --http2), and the user stopped for
the rest of the run. The text of a JSON parse error, chosen by the server, also
became an error key.
"""

import gzip
import json
import logging
import os
import tempfile
import unittest
from io import StringIO
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import pywrkr
from pywrkr.backends import HttpxBackend, UnsendableRequestError, create_backend
from pywrkr.config import BenchmarkConfig, DeclaredLengths, WorkerStats, WsStats
from pywrkr.templating import TemplateError, apply_extractors, compile_extractor
from pywrkr.workers import _execute_request, _prepare_step_body
from tests.helpers import _H2Server, requires_http2

SURROGATE_JSON = '{"token":"\\ud800"}'


class _HostileServerMixin:
    """Loopback app whose ``/login`` answer is set by each test."""

    login_body = SURROGATE_JSON

    async def get_application(self):
        self.login_calls = 0
        self.bodies_seen: list[bytes] = []
        app = web.Application()
        app.router.add_route("*", "/login", self.handle_login)
        app.router.add_route("*", "/use", self.handle_use)
        app.router.add_get("/ws", self.handle_ws)
        return app

    async def handle_login(self, request):
        self.login_calls += 1
        return web.Response(text=self.login_body, content_type="application/json")

    async def handle_use(self, request):
        self.bodies_seen.append(await request.read())
        return web.Response(text="ok")

    async def handle_ws(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for _ in ws:
            pass
        return ws

    async def _run(self, steps, users=1, duration=1.5, **scenario_extra):
        f = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
        json.dump({"name": "s", "steps": steps, **scenario_extra}, f)
        f.close()
        try:
            scenario = pywrkr.load_scenario(f.name)
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{self.server.port}",
                users=users,
                duration=duration,
                think_time=0.05,
                ramp_up=0.0,
                timeout_sec=5,
                scenario=scenario,
            )
            with patch("sys.stdout", new_callable=StringIO):
                stats, _ = await pywrkr.run_user_simulation(config)
            return stats
        finally:
            os.unlink(f.name)


def _login_step(expr="$.token"):
    return {"name": "login", "path": "/login", "extract": {"token": {"json": expr}}}


class TestSurrogates(_HostileServerMixin, AioHTTPTestCase):
    async def test_surrogate_from_json_does_not_kill_the_user(self):
        stats = await self._run(
            [_login_step(), {"name": "use", "method": "POST", "path": "/use", "body": "t=${token}"}]
        )
        self.assertEqual(stats.crashed_workers, 0)
        self.assertGreater(self.login_calls, 1)
        self.assertEqual(self.bodies_seen, [])
        self.assertTrue(any("surrogate" in k for k in stats.error_types), stats.error_types)
        self.assertTrue(all(k.startswith("ExtractFailure") for k in stats.error_types))

    async def test_surrogate_in_ws_send_does_not_kill_the_user(self):
        ws_url = f"ws://127.0.0.1:{self.server.port}/ws"
        stats = await self._run(
            [_login_step(), {"name": "sock", "ws": ws_url, "send": "t=${token}"}]
        )
        self.assertEqual(stats.crashed_workers, 0)
        self.assertGreater(self.login_calls, 1)
        self.assertTrue(any("surrogate" in k for k in stats.error_types), stats.error_types)

    async def test_non_ascii_value_in_body_is_sent(self):
        self.login_body = json.dumps({"token": "é中😀"})
        stats = await self._run(
            [_login_step(), {"name": "use", "method": "POST", "path": "/use", "body": "t=${token}"}]
        )
        self.assertEqual(stats.crashed_workers, 0)
        self.assertEqual(stats.errors, 0)
        self.assertTrue(self.bodies_seen)
        self.assertEqual(self.bodies_seen[0].decode("utf-8"), "t=é中😀")

    async def test_deeply_nested_json_is_an_extract_failure(self):
        ex = {"token": compile_extractor("token", "json", "$.token")}
        values, failures = apply_extractors(ex, b"[" * 200_000, {})
        self.assertEqual(values, {})
        self.assertEqual(failures, ["token: response body is not valid JSON"])

    async def test_deep_json_scenario_user_survives(self):
        # Unclosed, so parsing fails on every interpreter: by RecursionError
        # where the stack is small, by a decode error where it is not. Both
        # must give the same constant key and keep the user alive.
        self.login_body = "[" * 100_000
        stats = await self._run([_login_step()])
        self.assertEqual(stats.crashed_workers, 0)
        self.assertGreater(self.login_calls, 1)
        self.assertEqual(
            list(stats.error_types), ["ExtractFailure: token: response body is not valid JSON"]
        )

    async def test_extract_failure_logged_once(self):
        self.login_body = "not json"
        with self.assertLogs("pywrkr.workers", level="WARNING") as logs:
            stats = await self._run([_login_step()])
        count = stats.error_types["ExtractFailure: token: response body is not valid JSON"]
        self.assertGreater(count, 2)
        extraction = [r for r in logs.records if "extraction failed" in r.getMessage()]
        self.assertEqual(len(extraction), 1)


class TestSurrogateUnits(unittest.IsolatedAsyncioTestCase):
    def test_surrogate_from_header_is_an_extract_failure(self):
        rules = {"h": compile_extractor("h", "header", "X-T")}
        values, failures = apply_extractors(rules, b"", {"X-T": "a\udcff"})
        self.assertEqual(values, {})
        self.assertEqual(len(failures), 1)
        self.assertIn("surrogate", failures[0])

    def test_literal_surrogate_body_is_a_template_error(self):
        with self.assertRaises(TemplateError) as ctx:
            _prepare_step_body("\ud800", {})
        self.assertFalse(any("\ud800" <= c <= "\udfff" for c in str(ctx.exception)))

    def test_surrogate_in_json_body_is_escaped_not_rejected(self):
        # json.dumps writes it as \\ud800, which is ASCII.
        self.assertEqual(_prepare_step_body({"k": "\ud800"}, {}), b'{"k": "\\ud800"}')

    async def test_ws_literal_surrogate_send_is_counted(self):
        from pywrkr.websockets import execute_ws_step

        ws = AsyncMock()
        ws.send_str.side_effect = UnicodeEncodeError(
            "utf-8", "\ud800", 0, 1, "surrogates not allowed"
        )
        ws.closed = False
        session = AsyncMock()
        session.ws_connect.return_value = ws
        ws_stats = WsStats()
        outcome = await execute_ws_step(
            session,
            "ws://127.0.0.1:1/x",
            {},
            send="\ud800",
            expect_contains=None,
            hold=0,
            timeout=2,
            stats=WorkerStats(),
            ws_stats=ws_stats,
        )
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error, "UnicodeEncodeError")


class TestJsonErrorKeys(unittest.TestCase):
    def test_invalid_json_uses_one_error_key(self):
        rules = {"token": compile_extractor("token", "json", "$.token")}
        keys: dict[str, int] = {}
        for n in range(50):
            body = b" " * n + b"x" + b"}" * (n % 7)
            _, failures = apply_extractors(rules, body, {})
            for f in failures:
                keys[f] = keys.get(f, 0) + 1
        self.assertEqual(keys, {"token: response body is not valid JSON": 50})

    def test_deeply_nested_json_assertion_fails_not_crashes(self):
        from pywrkr.assertions import evaluate_assertions, parse_step_assertions

        rules = parse_step_assertions({"assert_json": {"$.a": "x"}}, "Step 0")
        failures = evaluate_assertions(rules, 200, b"[" * 200_000, {}, 0.01)
        self.assertEqual(len(failures), 1)
        self.assertIn("not valid JSON", str(failures[0]))


class TestNestedTooDeepToWrite(unittest.TestCase):
    """json.loads accepts nesting that json.dumps cannot write back."""

    DEEP = b'{"a":' + b"[" * 50_000 + b"]" * 50_000 + b"}"

    def test_extract_dumps_recursion_is_an_extract_failure(self):
        rules = {"t": compile_extractor("t", "json", "$.a")}
        with patch("pywrkr.templating.json.dumps", side_effect=RecursionError):
            values, failures = apply_extractors(rules, b'{"a":[1]}', {})
        self.assertEqual(values, {})
        self.assertEqual(failures, ["t: extracted value is nested too deeply"])

    def test_assert_dumps_recursion_is_a_failed_assertion(self):
        from pywrkr.assertions import evaluate_assertions, parse_step_assertions

        rules = parse_step_assertions({"assert_json": {"$.a": "x"}}, "Step 0")
        with patch("pywrkr.templating.json.dumps", side_effect=RecursionError):
            failures = evaluate_assertions(rules, 200, b'{"a":[1]}', {}, 0.01)
        self.assertEqual([f.key for f in failures], ["AssertJson: $.a: value nested too deeply"])

    def test_real_depth_extract_and_assert(self):
        from pywrkr.assertions import evaluate_assertions, parse_step_assertions

        try:
            document = json.loads(self.DEEP)
        except (RecursionError, ValueError):  # RecursionError before Python 3.14
            document = None
        if document is None:
            self.skipTest("this interpreter cannot parse the document")
        try:
            json.dumps(document)
        except RecursionError:
            pass  # the case of this test
        else:
            self.skipTest("this interpreter can write the document back")
        rules = {"t": compile_extractor("t", "json", "$.a")}
        values, failures = apply_extractors(rules, self.DEEP, {})
        self.assertEqual(values, {})
        self.assertEqual(failures, ["t: extracted value is nested too deeply"])
        arules = parse_step_assertions({"assert_json": {"$.a": "x"}}, "Step 0")
        found = evaluate_assertions(arules, 200, self.DEEP, {}, 0.01)
        self.assertEqual([f.key for f in found], ["AssertJson: $.a: value nested too deeply"])


@requires_http2
class TestHttpxUnsendable(unittest.IsolatedAsyncioTestCase):
    CASES = {
        "control char in path": ("http://127.0.0.1:9/a\x01b", {}),
        "70k path": ("http://127.0.0.1:9/" + "a" * 70000, {}),
        "non-ascii header": ("http://127.0.0.1:9/", {"X": "é"}),
        "surrogate path": ("http://127.0.0.1:9/\ud800", {}),
    }

    async def test_httpx_unsendable_request_is_a_transport_error(self):
        for name, (url, headers) in self.CASES.items():
            with self.subTest(name):
                backend = HttpxBackend(BenchmarkConfig(url="http://127.0.0.1:9/", http2=True), 4)
                session = backend.create_session(WorkerStats())
                try:
                    with self.assertRaises(UnsendableRequestError) as ctx:
                        await session.send("GET", url, headers, None, 2.0)
                finally:
                    await backend.aclose()
                self.assertIsInstance(ctx.exception, backend.transport_errors)
                text = str(ctx.exception)
                self.assertNotIn("\x01", text)
                self.assertNotIn("é", text)
                self.assertNotIn("\ud800", text)
                self.assertLess(len(text), 200)

    async def test_unknown_value_error_from_httpx_still_propagates(self):
        backend = HttpxBackend(BenchmarkConfig(url="http://127.0.0.1:9/", http2=True), 4)
        session = backend.create_session(WorkerStats())
        try:
            with patch.object(session, "_send_with_deadline", side_effect=ValueError("other")):
                with self.assertRaises(ValueError) as ctx:
                    await session.send("GET", "http://127.0.0.1:9/", {}, None, 2.0)
        finally:
            await backend.aclose()
        self.assertNotIsInstance(ctx.exception, UnsendableRequestError)
        self.assertEqual(str(ctx.exception), "other")


class _ResponseServer(_H2Server):
    """One loopback server for HTTP/1.1 and h2c, with tiny decoded bodies."""

    def __init__(self):
        super().__init__()
        self.paths = []
        self.peers = []

    async def _app(self, scope, receive, send):
        if scope["type"] != "http":
            return
        while (await receive()).get("more_body"):
            pass
        path = scope["path"]
        self.paths.append(path)
        self.peers.append(scope["client"])
        status, headers, body = 200, [], b"x" * 32
        if path == "/gzip":
            body = gzip.compress(b"x" * 33)
            headers = [(b"content-encoding", b"gzip")]
        elif path in ("/redirect", "/large-hop", "/loop"):
            location = {"/redirect": b"/gzip", "/large-hop": b"/ok", "/loop": b"/loop"}
            status, headers = 302, [(b"location", location[path])]
            body = b"x" * 33 if path == "/large-hop" else b""
        if path != "/chunked":
            headers.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        if path == "/chunked":
            for chunk in (body, b"!"):
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            # Waiting for EOF before checking the limit would time out here.
            await self._shutdown.wait()
            return
        await send({"type": "http.response.body", "body": body})


@requires_http2
class TestResponseLimit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = _ResponseServer()
        await self.server.start()
        self.addAsyncCleanup(self.server.stop)

    async def test_oversized_response_body_is_bounded_and_counted_as_error(self):
        for http2 in (False, True):
            paths = ["chunked", "gzip", "redirect"]
            if http2:
                # HTTPX also reads intermediate redirects. aiohttp releases them.
                paths.append("large-hop")
            for path in paths:
                with self.subTest(http2=http2, path=path):
                    config = BenchmarkConfig(
                        url=self.server.url,
                        http2=http2,
                        follow_redirects=True,
                        latency_breakdown=True,
                        max_response_bytes=32,
                    )
                    backend = create_backend(config, pool_limit=1)
                    self.addAsyncCleanup(backend.aclose)
                    stats = WorkerStats()
                    self.server.paths.clear()
                    async with backend.create_session(stats) as session:
                        result = await _execute_request(
                            session,
                            "GET",
                            config.url + path,
                            {},
                            None,
                            2,
                            stats,
                            config,
                            {},
                            DeclaredLengths(),
                            capture_response=True,
                            transport_errors=backend.transport_errors,
                        )
                        self.assertEqual(stats.error_types, {"ResponseTooLargeError": 1})
                        self.assertEqual(
                            (stats.total_requests, stats.errors, stats.total_bytes), (1, 1, 0)
                        )
                        self.assertFalse(stats.status_codes)
                        self.assertFalse(stats.breakdowns)
                        self.assertIsNone(result.body)
                        self.assertEqual(
                            self.server.paths,
                            ["/redirect", "/gzip"] if path == "redirect" else ["/" + path],
                        )
                        # A body exactly at the limit succeeds on the same one-slot pool.
                        response = await session.send("GET", config.url + "ok", {}, None, 2, {})
                        self.assertEqual(response.body, b"x" * 32)
                        self.assertEqual(len(stats.breakdowns), 1)
                        if http2 and path == "chunked":
                            # An unfinished stream can leak even if the next
                            # request succeeds. It must use a fresh connection.
                            self.assertNotEqual(self.server.peers[-2], self.server.peers[-1])

    async def test_httpx_respects_the_redirect_hop_limit(self):
        import httpx

        config = BenchmarkConfig(url=self.server.url, http2=True, follow_redirects=True)
        backend = create_backend(config, pool_limit=1)
        self.addAsyncCleanup(backend.aclose)
        async with backend.create_session(WorkerStats()) as session:
            session._client.max_redirects = 1
            with self.assertRaises(httpx.TooManyRedirects):
                await session.send("GET", config.url + "loop", {}, None, 2)
        self.assertEqual(self.server.paths, ["/loop", "/loop"])


class _TokenH2Server(_H2Server):
    """h2c server whose ``/login`` hands out a token with a control character."""

    async def _app(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/login":
            while True:
                message = await receive()
                if message["type"] != "http.request" or not message.get("more_body"):
                    break
            body = json.dumps({"token": "a\x01b"}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await super()._app(scope, receive, send)


@requires_http2
class TestHttp2Survives(unittest.IsolatedAsyncioTestCase):
    async def test_http2_user_survives_an_unsendable_path(self):
        server = _TokenH2Server()
        await server.start()
        self.addAsyncCleanup(server.stop)
        f = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
        json.dump(
            {
                "name": "s",
                "steps": [
                    {"name": "login", "path": "/login", "extract": {"token": {"json": "$.token"}}},
                    {"name": "use", "path": "/use/${token}"},
                ],
            },
            f,
        )
        f.close()
        try:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}",
                users=1,
                duration=1.5,
                think_time=0.05,
                ramp_up=0.0,
                timeout_sec=5,
                http2=True,
                scenario=pywrkr.load_scenario(f.name),
            )
            with patch("sys.stdout", new_callable=StringIO):
                stats, _ = await pywrkr.run_user_simulation(config)
        finally:
            os.unlink(f.name)
        self.assertEqual(stats.crashed_workers, 0)
        self.assertGreaterEqual(stats.error_types["UnsendableRequestError"], 2)


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()
