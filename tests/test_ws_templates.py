"""WebSocket sends follow the scenario template-error policy."""

from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep
from pywrkr.workers import run_benchmark
from tests.test_websockets import WsServerCase


class TestWsTemplates(WsServerCase):
    async def run_flow(self, **options):
        url = self.ws_url("/echo")
        config = BenchmarkConfig(
            url=self.http_url(),
            connections=1,
            num_requests=3,
            duration=None,
            think_time=0,
            _quiet=True,
            scenario=Scenario(
                steps=[
                    ScenarioStep(name="feed", ws=url, path=url, send="${missing}"),
                    ScenarioStep(name="next", ws=url, path=url, send="next"),
                ],
                **options,
            ),
        )
        stats, _ = await run_benchmark(config)
        self.assertEqual(stats.crashed_workers, 0)
        self.assertEqual(stats.total_requests, 3)
        return stats

    async def test_missing_send_aborts_only_this_iteration(self):
        stats = await self.run_flow()
        self.assertEqual(stats.template_errors, 3)
        self.assertEqual(stats.errors, 3)
        self.assertEqual(stats.step_requests, {"feed": 3})
        self.assertEqual(stats.step_errors, {"feed": 3})
        self.assertEqual(self.server.connects, [])

    async def test_keep_literal_sends_the_placeholder_and_continues(self):
        stats = await self.run_flow(on_template_error="keep_literal")
        self.assertEqual(stats.template_errors, 0)
        self.assertEqual(stats.errors, 0)
        self.assertEqual(self.server.received, ["${missing}", "next", "${missing}"])
