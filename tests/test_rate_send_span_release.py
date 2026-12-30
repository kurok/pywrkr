"""The send span closes at the latest slot that let a request through (#886)."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pywrkr import traffic_profiles
from pywrkr.traffic_profiles import RateLimiter, parse_traffic_profile


class TestSendSpanReleases(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 100.0
        self.waiting = asyncio.Queue()
        self.enterContext(
            patch.object(traffic_profiles, "time", SimpleNamespace(monotonic=lambda: self.now))
        )
        self.enterContext(
            patch.object(
                traffic_profiles,
                "asyncio",
                SimpleNamespace(
                    sleep=self._sleep,
                    wait_for=self._wait_for_stop,
                    TimeoutError=asyncio.TimeoutError,
                ),
            )
        )

    async def _sleep(self, delay):
        wake = asyncio.Event()
        self.waiting.put_nowait((delay, wake))
        await wake.wait()

    async def _wait_for_stop(self, stopped, timeout):
        self.waiting.put_nowait((timeout, None))
        await stopped

    async def _reserve(self, limiter, expected_delay, stop_event=None):
        task = asyncio.create_task(limiter.acquire(stop_event=stop_event))
        delay, wake = await asyncio.wait_for(self.waiting.get(), timeout=5)
        self.assertAlmostEqual(delay, expected_delay)
        return task, wake

    async def test_send_span_excludes_cancelled_reservations(self):
        for label, options, delays, span in (
            ("plain", {}, (1.0, 2.0, 3.0), 1.0),
            ("sharded", {"shard": (0, 2)}, (1.0, 2.0, 3.0), 0.5),
            (
                "step profile",
                {"traffic_profile": parse_traffic_profile("step:1,2,4"), "duration": 3},
                (1.0, 1.5, 2.0),
                None,
            ),
        ):
            with self.subTest(label=label):
                limiter = RateLimiter(rate=1.0, **options)
                stop = asyncio.Event()
                self.assertTrue(await limiter.acquire(stop_event=stop))
                pending = []
                for delay in delays:
                    task, _ = await self._reserve(limiter, delay, stop)
                    pending.append(task)
                stop.set()
                self.assertEqual(await asyncio.gather(*pending), [False, False, False])
                self.assertEqual(limiter.send_span(), span)

    async def test_send_span_excludes_task_cancelled_reservations(self):
        limiter = RateLimiter(rate=1.0, shard=(1, 2))
        first, wake_first = await self._reserve(limiter, 0.5)
        cancelled, _ = await self._reserve(limiter, 1.5)
        self.assertIsNone(limiter.send_span())

        self.now = 100.5
        wake_first.set()
        self.assertTrue(await first)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled

        self.assertEqual(limiter.send_span(), 1.0)

    async def test_out_of_order_releases_keep_the_later_shaped_slot_and_its_interval(self):
        profile = parse_traffic_profile("step:1,2,4")
        limiter = RateLimiter(rate=1.0, traffic_profile=profile, duration=3)
        self.assertTrue(await limiter.acquire())
        early, wake_early = await self._reserve(limiter, 1.0)
        later, wake_later = await self._reserve(limiter, 1.5)
        third, _ = await self._reserve(limiter, 2.0)
        fourth, _ = await self._reserve(limiter, 2.25)

        self.now = 101.5
        wake_later.set()
        self.assertTrue(await later)
        wake_early.set()
        self.assertTrue(await early)
        for pending in (third, fourth):
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending

        # The slot at 1.5 s covers 0.5 s, while the one at 1.0 s covers 1.0 s.
        self.assertAlmostEqual(limiter.send_span(), 2.0)

    async def test_late_release_keeps_its_credit_adjusted_schedule_position(self):
        limiter = RateLimiter(rate=1.0)
        self.assertTrue(await limiter.acquire())
        self.now = 101.25
        self.assertTrue(await limiter.acquire())
        # The second slot was 0.25 s late. The schedule keeps 0.1 s of credit.
        pending, _ = await self._reserve(limiter, 0.9)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending

        self.assertAlmostEqual(limiter.send_span(), 2.15)
