"""Scenario WebSocket holds and reader cleanup."""

import asyncio
from unittest.mock import AsyncMock, patch

import aiohttp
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

    async def test_reader_error_fails_only_the_current_iteration(self):
        sockets = [AsyncMock(closed=False, close_code=1000) for _ in range(2)]
        for ws in sockets:
            ws.receive.side_effect = OSError("read failed")
        with patch.object(aiohttp.ClientSession, "ws_connect", AsyncMock(side_effect=sockets)):
            stats, code = await self.run_flow("/echo")
        self.assertEqual(stats.crashed_workers, 0)
        self.assertEqual(code, 2)
        self.assertEqual(stats.step_requests, {"feed": 2})
        self.assertEqual(stats.step_errors, {"feed": 2})
        self.assertEqual(stats.total_requests, 2)
        self.assertEqual(stats.errors, 2)
        self.assertEqual(stats.error_types, {"ws_transport_error": 2})
        self.assertEqual(stats.ws.connections_dropped, 2)
        self.assertEqual(stats.ws.close_frames_sent, 2)


async def _run_hold(ws, stats, ws_stats, *, expect=None, stop=None):
    session = AsyncMock()
    session.ws_connect.return_value = ws
    return await execute_ws_step(
        session,
        "ws://example.test/feed",
        {},
        send=None,
        expect_contains=expect,
        hold=30,
        timeout=5,
        stats=stats,
        ws_stats=ws_stats,
        stop=stop,
    )


@pytest.mark.parametrize("error", [OSError, aiohttp.ClientError, RuntimeError])
def test_hold_receive_failure_keeps_reply_and_latency(error):
    stats, ws_stats = WorkerStats(), WsStats()
    ws = AsyncMock(closed=False, close_code=1000)
    with patch("pywrkr.websockets.time") as clock:
        clock.monotonic.return_value = 0

        async def receive():
            if ws.receive.await_count == 1:
                clock.monotonic.return_value = 1
                return aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, "ready", "")
            clock.monotonic.return_value = 10
            raise error("read failed")

        ws.receive.side_effect = receive
        outcome = asyncio.run(_run_hold(ws, stats, ws_stats, expect="ready"))
    assert not outcome.ok and outcome.hold_failed
    assert outcome.body == b"ready"
    assert outcome.latency == 1
    assert stats.errors == 1
    assert stats.error_types == {"ws_transport_error": 1}
    assert ws_stats.connections_dropped == 1
    assert ws_stats.close_frames_sent == 1


@pytest.mark.parametrize("cancel", [False, True], ids=["stop", "cancel"])
def test_receive_failure_during_close_preserves_stop_or_cancellation(cancel):
    async def go():
        reading, closing, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
        stats, ws_stats = WorkerStats(), WsStats()
        ws = AsyncMock(closed=False, close_code=1000)

        async def receive():
            reading.set()
            await closing.wait()
            raise OSError("closed")

        ws.receive.side_effect = receive
        ws.close.side_effect = closing.set
        step = asyncio.create_task(_run_hold(ws, stats, ws_stats, stop=stop))
        async with asyncio.timeout(5):
            await reading.wait()
            if cancel:
                step.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await step
            else:
                stop.set()
                assert (await step).ok
        assert stats.errors == ws_stats.connections_dropped == 0
        assert ws_stats.close_frames_sent == 1

    asyncio.run(go())


def test_hold_reader_programming_error_propagates():
    ws = AsyncMock(closed=False, close_code=1000)
    ws.receive.side_effect = AssertionError("reader bug")
    with pytest.raises(AssertionError, match="reader bug"):
        asyncio.run(_run_hold(ws, WorkerStats(), WsStats()))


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
        step = asyncio.create_task(_run_hold(ws, WorkerStats(), ws_stats, stop=stop))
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
