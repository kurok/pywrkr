"""What an autofind step does with the requests in flight when it ends (#694).

A step used to give them one more second and book a ``TimeoutError``, so a target
that needed longer than that failed the 1% error gate with errors pywrkr had made
itself. They now get more than ``--max-p95`` to be answered; the ones still open
are cut off and counted apart. The other half of these tests is about targets
that stop answering: those must not pass because their open requests are no
longer errors.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from io import StringIO
from typing import Awaitable, Callable

import pytest

from pywrkr.ci import render_markdown
from pywrkr.config import (
    AutofindConfig,
    BenchmarkConfig,
    DeclaredLengths,
    Interrupt,
    StepResult,
    WorkerStats,
)
from pywrkr.exit_codes import EXIT_FAILED, EXIT_THRESHOLD, autofind_exit_code
from pywrkr.reporting import print_autofind_summary
from pywrkr.workers import StepTail, _execute_request, run_autofind, run_user_simulation

HANG = 3600.0


class Target:
    """Answers each request with the ``(delay, status)`` that *plan* gives it.

    *plan* is called with the request's number (from 1), the seconds since the
    first request and the number of requests being served, this one included.
    """

    def __init__(self, plan: "Callable[[int, float, int], tuple[float, int]]") -> None:
        self._plan = plan
        self._first: "float | None" = None
        self._count = 0
        self._active = 0

    async def __aenter__(self) -> str:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/"

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                await reader.readuntil(b"\r\n\r\n")
                now = time.monotonic()
                if self._first is None:
                    self._first = now
                self._count += 1
                self._active += 1
                try:
                    delay, status = self._plan(self._count, now - self._first, self._active)
                    # Wait on the client too: a request cut off ends the wait.
                    with contextlib.suppress(asyncio.TimeoutError):
                        if delay and not await asyncio.wait_for(reader.read(1), delay):
                            return
                finally:
                    self._active -= 1
                writer.write(b"HTTP/1.1 %d X\r\nContent-Length: 2\r\n\r\nok" % status)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # The client closed the connection, which ends its loop here.
        finally:
            writer.close()


def with_target(plan, run: "Callable[[str], Awaitable]"):
    async def _main():
        async with Target(plan) as url:
            return await run(url)

    return asyncio.run(_main())


def one_step(plan, **options) -> StepResult:
    """Run a ramp whose first step is also the last one that --max-users allows."""
    users = options.setdefault("start_users", 2)
    options.setdefault("max_users", users + 1)
    options.setdefault("think_time", 0.05)
    options.setdefault("step_multiplier", 3.0)
    steps = with_target(plan, lambda url: run_autofind(AutofindConfig(url=url, **options)))
    assert len(steps) == 1
    return steps[0]


# --- a healthy target ----------------------------------------------------------------


def test_slow_healthy_target_finds_its_level(tmp_path):
    """1.5s for every answer is far below the default --max-p95 of 5s.

    The second request of each user starts with less than 0.5s of the step left,
    so it used to be timed out. The target takes 3 users: the ramp passes 2, fails
    4 and has to pass 3 in the binary search.
    """
    out = tmp_path / "af.json"

    def plan(number, elapsed, active):
        return (0.0, 503) if active > 3 else (1.5, 200)

    steps = with_target(
        plan,
        lambda url: run_autofind(
            AutofindConfig(
                url=url,
                start_users=2,
                max_users=4,
                step_duration=2.0,
                think_time=0.1,
                json_output=str(out),
            )
        ),
    )
    assert [(s.users, s.passed) for s in steps] == [(2, True), (4, False), (3, True)]
    for step in (steps[0], steps[2]):
        assert step.total_errors == 0
        assert step.cut_off == 0
        assert not step.stalled
        assert 1.5 <= step.p50 <= step.p95 < 5.0
        # The requests of the last second are in the result.
        assert step.latency_samples == step.total_requests
    data = json.loads(out.read_text())
    assert data["max_sustainable_users"] == 3
    assert [(s["cut_off"], s["stalled"]) for s in data["steps"]] == [(0, False)] * 3
    assert autofind_exit_code(steps) == 0


def test_rare_slow_answers_are_cut_off_and_do_not_fail_the_step():
    """Two answers of 3.5s among many fast ones: within the limits (p95, no error)."""
    slow = []

    def plan(number, elapsed, active):
        if number == 5 or (elapsed > 2.5 and len(slow) == 1):
            slow.append(number)
            return 3.5, 200
        return 0.0, 200

    step = one_step(plan, start_users=4, step_duration=4.0, max_p95=1.0)
    assert len(slow) == 2
    assert step.passed
    assert (step.cut_off, step.total_errors, step.stalled) == (1, 0, False)
    assert step.p95 < 1.0
    # Not a request that was completed, but a sample: it was slower than 1s.
    assert step.latency_samples == step.total_requests + 1


# --- a target that stops answering ----------------------------------------------------


def test_target_that_never_answers_fails():
    step = one_step(lambda *_: (HANG, 200), step_duration=1.0, max_p95=1.0)
    assert not step.passed
    assert step.stalled
    assert (step.total_requests, step.total_errors, step.cut_off) == (0, 0, 2)
    assert step.p95 > 1.0
    # As before: nothing was answered, so the run failed (1), not the gate (2).
    assert autofind_exit_code([step]) == EXIT_FAILED


@pytest.mark.parametrize("timeout_sec", [30.0, 1.5])
def test_target_that_hangs_in_the_middle_of_a_step_fails(timeout_sec):
    """250 fast answers, then none: both limits still hold, but not the target."""
    step = one_step(
        lambda number, *_: (HANG if number > 250 else 0.0, 200),
        step_duration=3.0,
        max_p95=1.0,
        max_error_rate=5.0,
        think_time=0.0,
        timeout_sec=timeout_sec,
    )
    assert step.total_requests >= 250
    assert step.error_rate <= 5.0
    assert step.p95 <= 1.0
    assert not step.passed
    assert step.stalled
    if timeout_sec == 30.0:
        assert (step.cut_off, step.total_errors) == (2, 0)
    else:
        # These had their full --timeout: they stay errors.
        assert step.total_errors >= 2


def test_target_that_hangs_in_part_fails():
    """Three requests never get an answer; the other users go on until the end."""
    step = one_step(
        lambda number, *_: (HANG if number in (10, 20, 30) else 0.0, 200),
        start_users=5,
        step_duration=2.0,
        max_p95=1.0,
        max_error_rate=0.5,
    )
    assert (step.cut_off, step.total_errors) == (3, 0)
    assert step.stalled
    assert not step.passed


# --- errors of the target -------------------------------------------------------------


def test_http_errors_still_fail_the_step():
    step = one_step(
        lambda number, *_: (0.0, 500 if number % 20 == 0 else 200), start_users=5, step_duration=2.0
    )
    assert step.total_errors == step.total_requests // 20 > 0
    assert (step.cut_off, step.stalled, step.passed) == (0, False, False)
    assert autofind_exit_code([step]) == EXIT_THRESHOLD


def test_requests_that_use_their_full_timeout_stay_errors():
    """--timeout is shorter than the step: also the last requests get all of it."""
    step = one_step(
        lambda number, *_: (HANG if number % 10 == 0 else 0.0, 200),
        start_users=5,
        step_duration=2.0,
        timeout_sec=0.4,
    )
    assert step.total_errors > 0
    assert (step.cut_off, step.passed) == (0, False)
    assert step.latency_samples == step.total_requests


class _HangingSession:
    async def send(self, *args, **kwargs):
        await asyncio.sleep(HANG)


@pytest.mark.parametrize(
    "over,timeout_sec,errors,cut_off,samples",
    [
        (True, 60.0, 0, 1, 1),
        # aiohttp rounds a timeout up to a whole second, so a request can be
        # cancelled after its --timeout but before the client reports it.
        (True, 0.05, 1, 0, 1),
        # Cancelled by Ctrl-C.
        (False, 60.0, 0, 0, 0),
    ],
)
def test_what_a_cancelled_request_counts_as(over, timeout_sec, errors, cut_off, samples):
    stats = WorkerStats()
    tail = StepTail(max_p95=1.0, timeout_sec=timeout_sec)

    async def _main() -> None:
        config = BenchmarkConfig(url="http://x/", timeout_sec=timeout_sec)
        request = asyncio.create_task(
            _execute_request(
                _HangingSession(),  # type: ignore[arg-type]
                "GET",
                config.url,
                {},
                None,
                True,
                timeout_sec,
                stats,
                config,
                None,
                DeclaredLengths(),
                tail=tail,
            )
        )
        await asyncio.sleep(0.2)
        tail.over = over
        request.cancel()
        assert (await request).cancelled

    asyncio.run(_main())
    assert (stats.total_requests, stats.errors, len(tail.cut_waits)) == (errors, errors, cut_off)
    assert dict(stats.error_types) == ({"TimeoutError": 1} if errors else {})
    assert len(stats.latencies) == samples


# --- the rule for a target that stopped answering -------------------------------------


def _tail(answers, cut_waits, sent_after=0) -> StepTail:
    """*answers* latencies in order of sending; *cut_waits* were sent before them."""
    tail = StepTail(max_p95=5.0, timeout_sec=30.0)
    for wait in cut_waits:
        tail.send()
        tail.cut_waits.append(wait)
    for latency in answers:
        tail.answered(tail.send(), latency)
    for _ in range(sent_after):
        tail.send()
    return tail


@pytest.mark.parametrize(
    "tail,errors,users,stalled",
    [
        (_tail([0.1] * 200, []), 0, 10, False),
        # The last requests got no answer: three, or one per user.
        (_tail([0.1] * 1000, [], sent_after=2), 0, 10, False),
        (_tail([0.1] * 1000, [], sent_after=3), 0, 10, True),
        (_tail([0.1] * 1000, [], sent_after=1), 0, 1, True),
        # Cut off after 6s where answers take up to 12s: just slow.
        (_tail([0.1] * 199 + [12.0], [6.0] * 5), 0, 10, False),
        # Cut off after 6s where answers take 0.1s: they must fit in the 1%.
        (_tail([0.1] * 200, [6.0] * 2), 0, 10, False),
        (_tail([0.1] * 200, [6.0] * 3), 0, 10, True),
        (_tail([0.1] * 200, [6.0] * 2), 1, 10, True),
        # Exactly on the limit is within it.
        (_tail([0.1] * 99, [6.0]), 0, 10, False),
    ],
)
def test_stalled(tail, errors, users, stalled):
    stats = WorkerStats()
    stats.total_requests = tail._sent - len(tail.cut_waits)
    stats.errors = errors
    assert tail.stalled(stats, users, 1.0) is stalled


@pytest.mark.parametrize(
    "max_p95,timeout_sec,grace",
    [
        (5.0, 30.0, 5.1),
        (0.2, 30.0, 1.1),  # not less than a plain run gives
        (5.0, 0.5, 1.6),  # every request ends by its own timeout
        (1e9, 30.0, 31.1),
    ],
)
def test_grace(max_p95, timeout_sec, grace):
    assert StepTail(max_p95, timeout_sec).grace == pytest.approx(grace)


# --- Ctrl-C ---------------------------------------------------------------------------


def test_signal_while_a_step_waits_for_its_last_answers():
    """Ctrl-C ends that wait like any other: 2s of grace, then nothing is counted."""
    interrupt = Interrupt()
    tail = StepTail(max_p95=60.0, timeout_sec=90.0)

    async def _run(url: str) -> "tuple[WorkerStats, float]":
        config = BenchmarkConfig(
            url=url, users=2, connections=2, duration=0.3, timeout_sec=90.0, _quiet=True
        )
        # Well after the deadline, so the step is already waiting.
        asyncio.get_running_loop().call_later(1.0, interrupt.handle_signal)
        start = time.monotonic()
        stats, _ = await run_user_simulation(config, interrupt=interrupt, tail=tail)
        return stats, time.monotonic() - start

    stats, took = with_target(lambda *_: (HANG, 200), _run)
    assert took < 30.0
    assert (stats.total_requests, stats.errors, len(stats.latencies)) == (0, 0, 0)
    assert tail.cut_waits == []


# --- what the user sees ---------------------------------------------------------------


def _result(**extra) -> StepResult:
    return StepResult(10, 5.0, 0.01, 0.02, 6.0, 0.0, 100, 0, extra.pop("passed", True), **extra)


def _summary_text(steps) -> str:
    out = StringIO()
    with contextlib.redirect_stdout(out):
        print_autofind_summary(steps, 10)
    return out.getvalue()


def test_table_shows_cut_off_requests_and_explains_them():
    text = _summary_text([_result(cut_off=2), _result(passed=False, cut_off=9, stalled=True)])
    assert "| OK (2 cut off)\n" in text
    assert "| FAIL (stalled, 9 cut off)\n" in text
    assert text.count("cut off: no answer when the step ended") == 1
    assert text.count("stalled: the target stopped answering") == 1


def test_table_without_cut_off_requests_is_unchanged():
    text = _summary_text([_result(), _result(passed=False)])
    assert "| OK\n" in text and "| FAIL\n" in text
    assert "cut off" not in text and "stalled" not in text


def _markdown(**step) -> str:
    return render_markdown(
        {
            "url": "http://h/",
            "max_sustainable_users": None,
            "steps": [{"users": 1, "rps": 1.0, "error_rate": 0.0, "passed": False, **step}],
        }
    )


def test_summary_shows_cut_off_requests():
    text = _markdown(cut_off=3, stalled=True)
    assert "| **fail** (stalled, 3 cut off) |" in text
    assert "_cut off: no answer when the step ended" in text


@pytest.mark.parametrize("step", [{}, {"cut_off": 0, "stalled": False}])
def test_summary_of_a_file_without_cut_off_requests(step):
    # {}: a file from 6.0.0 has neither key.
    text = _markdown(**step)
    assert "| **fail** |" in text
    assert "cut off" not in text and "stalled" not in text


@pytest.mark.parametrize("value", ["3 | x", True, -1, None, [3], 2.5])
def test_summary_ignores_a_bad_value(value):
    assert "| **fail** |" in _markdown(cut_off=value, stalled=value if value is not True else "x")
