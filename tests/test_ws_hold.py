"""Scenario WebSocket holds and reader cleanup."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, WorkerStats, WsStats
from pywrkr.reporting import parse_threshold
from pywrkr.websockets import execute_ws_step
from pywrkr.workers import run_benchmark
from tests.helpers import WsServerCase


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


@pytest.mark.parametrize("completed", [True, False], ids=["stopped", "cancelled-during-hold"])
def test_execute_ws_step_cancels_reader_when_cancelled_during_close(completed):
    async def go():
        stop, closing = asyncio.Event(), asyncio.Event()
        reading = asyncio.get_running_loop().create_future()
        ws_stats = WsStats()

        class SlowClose:
            closed = False
            finished_before_step = False

            async def receive(self):
                reading.set_result(asyncio.current_task())
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    # Another interrupt while the step is joining the reader.
                    step.cancel()
                    await asyncio.sleep(0)
                    self.finished_before_step = not step.done()
                    raise

            async def close(self):
                closing.set()
                await asyncio.Future()

        ws = SlowClose()
        session = AsyncMock()
        session.ws_connect.return_value = ws
        step = asyncio.create_task(
            execute_ws_step(
                session,
                "ws://example.test/feed",
                {},
                send=None,
                expect_contains=None,
                hold=30,
                timeout=5,
                stats=WorkerStats(),
                ws_stats=ws_stats,
                stop=stop,
            )
        )
        async with asyncio.timeout(5):
            reader = await reading
            if completed:
                stop.set()
            else:
                step.cancel()
            await closing.wait()
            step.cancel()
            if completed:
                outcome = await step
                assert outcome.ok and outcome.cancelled
                assert ws_stats.close_unacked == 1
            else:
                with pytest.raises(asyncio.CancelledError):
                    await step
                assert ws_stats.close_unacked == 0
            assert reader.cancelled()
            assert ws.finished_before_step

    asyncio.run(go())
