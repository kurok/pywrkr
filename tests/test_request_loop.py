"""The part of the request loop that every mode shares (#735)."""

import asyncio
import time

import pytest

from pywrkr import workers
from pywrkr.config import BenchmarkConfig, RequestCounter, WorkerStats
from pywrkr.traffic_profiles import RateLimiter


def _gate(config=None, *, deadline=None, stop=None, **kwargs):
    now = time.monotonic()
    config = config or BenchmarkConfig(url="http://h.test/", timeout_sec=7)
    stop = stop or asyncio.Event()
    return workers._RequestGate(config, WorkerStats(), stop, deadline, now, now, **kwargs)


def test_without_a_deadline_the_timeout_is_the_configured_one():
    assert asyncio.run(_gate().next_timeout()) == 7


def test_the_deadline_limits_the_timeout():
    timeout = asyncio.run(_gate(deadline=time.monotonic() + 2).next_timeout())
    assert 0.1 <= timeout <= 3


def test_an_autofind_step_keeps_the_configured_timeout():
    tail = workers.StepTail(1.0, 7)
    gate = _gate(deadline=time.monotonic() + 2, tail=tail)
    assert asyncio.run(gate.next_timeout()) == 7


def test_a_stopped_or_finished_run_claims_no_request():
    counter = RequestCounter(3)
    stop = asyncio.Event()
    stop.set()
    assert asyncio.run(_gate(stop=stop, request_counter=counter).next_timeout()) is None
    past = _gate(deadline=time.monotonic() - 1, request_counter=counter)
    assert asyncio.run(past.next_timeout()) is None
    assert counter.remaining == 3


def test_the_request_count_ends_the_loop():
    counter = RequestCounter(2)
    gate = _gate(request_counter=counter)

    async def claim():
        return [await gate.next_timeout() for _ in range(3)]

    assert asyncio.run(claim()) == [7, 7, None]
    assert counter.remaining == 0


def test_a_request_refused_by_the_rate_limiter_is_given_back():
    counter = RequestCounter(5)
    # One request in 1000 seconds: the second one cannot fit before the deadline.
    limiter = RateLimiter(rate=0.001, duration=1)
    gate = _gate(deadline=time.monotonic() + 1, request_counter=counter, rate_limiter=limiter)

    async def claim():
        sent = 0
        while await gate.next_timeout() is not None:
            sent += 1
        return sent

    sent = asyncio.run(asyncio.wait_for(claim(), 20))
    assert counter.remaining == 5 - sent
    assert sent < 5


def test_every_attempt_is_in_both_throughput_series():
    gate = _gate()
    for _ in range(3):
        gate.completed()
    gate.flush()
    gate.flush()  # nothing is left to record
    stats = gate._stats
    assert sum(stats.rps_per_second) == 3
    assert [count for _, count in stats.rps_timeline] == [3]


@pytest.mark.parametrize(
    ("key", "kind", "line"),
    [
        ("TemplateError: x", " template error", "Scenario user 4 step 'login' template error: why"),
        ("StepPathError", "", "Scenario user 4 step 'login': why"),
    ],
)
def test_an_unsendable_step_is_counted_each_time_and_logged_once(caplog, key, kind, line):
    stats = WorkerStats()
    for _ in range(2):
        workers._record_unsendable_step(stats, "login", key, "why", 4, kind)
    assert (stats.total_requests, stats.errors, stats.error_types[key]) == (2, 2, 2)
    assert [r.getMessage() for r in caplog.records] == [line]
