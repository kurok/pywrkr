"""A step of --autofind reports the numbers of a -u run with the same load (#711)."""

import asyncio
import json
import signal

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr.api import Result
from pywrkr.ci import _multi_url_metric
from pywrkr.config import AutofindConfig, StepResult, WorkerStats, error_percentage
from pywrkr.workers import _extract_step_result, _write_autofind_json, run_autofind


def _steps(delay, *, interrupt_after=None, **options):
    async def handle(request):
        await asyncio.sleep(delay)
        return web.Response(text="ok")

    async def main():
        app = web.Application()
        app.router.add_get("/", handle)
        async with Server(app) as server:
            if interrupt_after is not None:
                loop = asyncio.get_running_loop()
                loop.call_later(interrupt_after, signal.raise_signal, signal.SIGINT)
            url = f"http://127.0.0.1:{server.port}/"
            return await run_autofind(AutofindConfig(url=url, think_time=0, **options))

    return asyncio.run(main())


def test_the_rate_covers_the_time_of_the_last_requests():
    # Two rounds of requests fit: at 0 s and at 0.7 s. The second ends at 1.4 s.
    (step,) = _steps(0.7, start_users=4, max_users=4, step_duration=1.0)
    assert step.total_requests == 8
    assert 8 / 2.4 < step.rps < 8 / 1.35


def test_the_rate_of_an_interrupted_step_is_not_spread_over_the_whole_step():
    (step,) = _steps(0.05, interrupt_after=1.0, start_users=2, max_users=2, step_duration=60)
    assert step.interrupted
    assert step.rps > step.total_requests / 10


@pytest.mark.parametrize(("errors", "total", "limit"), [(7, 25, 28.0), (7, 1000, 0.7)])
def test_an_error_rate_on_the_limit_passes(errors, total, limit):
    assert errors / total * 100 > limit  # the rounding error of the other order
    assert error_percentage(errors, total) == limit
    stats = WorkerStats(total_requests=total, errors=errors, latencies=[0.01] * total)
    config = AutofindConfig(url="http://h/", max_error_rate=limit)
    assert _extract_step_result(stats, 1.0, 1, config).passed
    stats.errors += 1
    assert not _extract_step_result(stats, 1.0, 1, config).passed


def test_every_error_rate_uses_the_same_formula():
    counters = {"total_requests": 25, "total_errors": 7}
    assert Result(counters, WorkerStats()).error_rate == 28.0
    assert _multi_url_metric({"endpoints": [counters]}, "error_rate") == 28.0
    assert error_percentage(0, 0) == 0.0


def test_the_file_is_not_rounded(tmp_path):
    values = {
        "rps": 98.70146600508342,
        "p50": 0.00014123,
        "p95": 0.00025678,
        "p99": 0.00031234,
        "error_rate": 1.004,
    }
    step = StepResult(users=1, total_requests=1000, total_errors=10, passed=False, **values)
    out = tmp_path / "a.json"
    _write_autofind_json(AutofindConfig(url="http://h/", json_output=str(out)), [step], None)
    (written,) = json.loads(out.read_text())["steps"]
    assert {name: written[name] for name in values} == values
