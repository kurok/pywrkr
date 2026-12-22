import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, parse_extract_spec
from pywrkr.reporting import build_step_stats, parse_threshold
from pywrkr.workers import run_benchmark


class TestExtractStepErrors(unittest.IsolatedAsyncioTestCase):
    async def test_missing_fields_fail_login_threshold_once(self):
        async def reply(request):
            return web.json_response({}, status=500 if request.path == "/error" else 200)

        async def ws_reply(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_str("{}")
            await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/ws", ws_reply)
        app.router.add_get("/{name}", reply)
        extract = parse_extract_spec(
            {"token": {"json": "$.token"}, "id": {"json": "$.id"}}, "login"
        )
        async with TestServer(app) as server:
            url = str(server.make_url("/"))
            ws = str(server.make_url("/ws").with_scheme("ws"))
            for login in (
                ScenarioStep(name="login", path="/login", extract=extract),
                ScenarioStep(
                    name="login", path=ws, ws=ws, expect_message_contains="{}", extract=extract
                ),
                ScenarioStep(name="login", path="/error", extract=extract),
                ScenarioStep(name="login", path="/login", assert_status=201, extract=extract),
            ):
                with self.subTest(path=login.path, assertion=login.assert_status):
                    config = BenchmarkConfig(
                        url=url,
                        connections=1,
                        num_requests=2,
                        duration=None,
                        _quiet=True,
                        scenario=Scenario(steps=[ScenarioStep(path="/ping"), login]),
                        thresholds=[parse_threshold("step:login error_rate < 1%")],
                    )
                    stats, code = await run_benchmark(config, install_signal_handlers=False)
                    step = build_step_stats(stats, 1)["login"]
                    self.assertEqual(stats.extract_failures, 2)
                    self.assertEqual(stats.errors, 1)
                    self.assertEqual(step["count"], 1)
                    self.assertEqual(step["errors"], 1)
                    self.assertEqual(step["error_rate"], 100)
                    self.assertEqual(code, 2)
