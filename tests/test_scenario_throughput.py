"""Each scenario attempt should advance the throughput series once."""

from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep
from pywrkr.workers import run_benchmark
from tests.test_websockets import WsServerCase


class TestScenarioThroughput(WsServerCase):
    async def check_attempts(self, step, errors):
        config = BenchmarkConfig(
            url=self.http_url(),
            connections=1,
            num_requests=4,
            duration=None,
            think_time=0,
            _quiet=True,
            scenario=Scenario(
                steps=[ScenarioStep(path="/login", method="POST", name="login"), step]
            ),
        )
        stats, _ = await run_benchmark(config)
        self.assertEqual(stats.total_requests, 4)
        self.assertEqual(stats.errors, errors)
        self.assertEqual(stats.step_requests, {"login": 2, "feed": 2})
        self.assertEqual(sum(stats.rps_per_second), 4)

    async def test_mixed_http_and_echo(self):
        url = self.ws_url("/echo")
        await self.check_attempts(
            ScenarioStep(
                path=url, ws=url, name="feed", send="echo", expect_message_contains="echo"
            ),
            errors=0,
        )

    async def test_failed_ws_handshake(self):
        url = self.ws_url("/deny")
        await self.check_attempts(ScenarioStep(path=url, ws=url, name="feed"), errors=2)

    async def test_unsendable_steps(self):
        for step in [
            ScenarioStep(path="/${missing}", name="feed"),
            ScenarioStep(path="/", headers={"X-Test": "bad\nvalue"}, name="feed"),
            ScenarioStep(path="https://other.invalid/", name="feed"),
        ]:
            with self.subTest(step=step):
                await self.check_attempts(step, errors=2)
