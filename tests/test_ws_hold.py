"""A peer close during hold must fail the step and end its iteration."""

from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep
from pywrkr.reporting import parse_threshold
from pywrkr.workers import run_benchmark
from tests.test_websockets import WsServerCase


class TestHeldWebSocket(WsServerCase):
    async def run_flow(self, path):
        url = self.ws_url(path)
        config = BenchmarkConfig(
            url=self.http_url(),
            connections=1,
            num_requests=2,
            duration=None,
            think_time=0,
            _quiet=True,
            scenario=Scenario(
                steps=[
                    ScenarioStep(name="feed", path=url, ws=url, hold=0.05),
                    ScenarioStep(name="next", path="/login", method="POST"),
                ]
            ),
            thresholds=[parse_threshold("step:feed error_rate < 1%")],
        )
        return await run_benchmark(config)

    async def test_dropped_socket_fails_gate_and_restarts_iteration(self):
        stats, code = await self.run_flow("/hangup")
        self.assertEqual(code, 2)
        self.assertEqual(stats.step_requests, {"feed": 2})
        self.assertEqual(stats.step_errors, {"feed": 2})
        self.assertEqual(stats.total_requests, 2)
        self.assertEqual(stats.errors, 2)
        self.assertEqual(stats.error_types, {"ws_closed_by_peer": 2})

    async def test_completed_hold_closes_cleanly_and_continues(self):
        stats, code = await self.run_flow("/echo")
        self.assertEqual(code, 0)
        self.assertEqual(stats.step_requests, {"feed": 1, "next": 1})
        self.assertEqual(stats.errors, 0)
        self.assertEqual(stats.ws.close_frames_sent, 1)
        self.assertEqual(stats.ws.connections_dropped, 0)
