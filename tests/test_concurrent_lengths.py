"""The first declared length is a reference for one target and one run."""

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from pywrkr import BenchmarkConfig, Scenario, ScenarioStep, run_benchmark


class TestConcurrentLengths(AioHTTPTestCase):
    async def get_application(self):
        self.bodies = iter((b"x", b"xx"))

        async def respond(request):
            if request.path == "/fixed":
                return web.Response(body=b"fixed")
            return web.Response(body=next(self.bodies))

        app = web.Application()
        app.router.add_get("/{path:.*}", respond)
        return app

    def config(self):
        return BenchmarkConfig(
            url=str(self.server.make_url("/")),
            connections=2,
            threads=2,
            duration=None,
            num_requests=2,
            verify_content_length=True,
            think_time=0,
        )

    async def test_two_first_responses_are_compared_across_connections(self):
        stats, _ = await run_benchmark(self.config())
        self.assertEqual(stats.status_codes, {200: 2})
        self.assertEqual(stats.content_length_errors, 1)

    async def test_identical_lengths_and_reference_reset_on_config_reuse(self):
        config = self.config()
        for body in (b"x", b"xx"):
            self.bodies = iter((body, body))
            stats, _ = await run_benchmark(config)
            self.assertEqual(stats.status_codes, {200: 2})
            self.assertEqual(stats.content_length_errors, 0)

    async def test_scenario_endpoints_have_separate_references(self):
        config = self.config()
        config.connections = 1
        config.scenario = Scenario(steps=[ScenarioStep(path="/"), ScenarioStep(path="/fixed")])
        stats, _ = await run_benchmark(config)
        self.assertEqual(stats.status_codes, {200: 2})
        self.assertEqual(stats.content_length_errors, 0)

    async def test_scenario_connections_compare_same_target(self):
        config = self.config()
        config.scenario = Scenario(steps=[ScenarioStep(path="/")])
        stats, _ = await run_benchmark(config)
        self.assertEqual(stats.status_codes, {200: 2})
        self.assertEqual(stats.content_length_errors, 1)
