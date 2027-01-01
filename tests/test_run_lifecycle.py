"""The start and the end of a run follow one set of rules in every mode (#709)."""

import asyncio
import json
import logging
from dataclasses import replace
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr import reporting, run_lifecycle
from pywrkr.config import (
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    WebSocketConfig,
    WorkerStats,
)
from pywrkr.distributed import run_master, run_worker_node
from pywrkr.feeders import Feeder
from pywrkr.reporting import parse_threshold
from pywrkr.websockets import run_websocket_benchmark
from pywrkr.workers import run_benchmark, run_user_simulation
from tests.helpers import closed_port, free_port

SECRET_URL = "https://bob:s3cret@example.com/x?token=t0k"


async def _http(config):
    return await run_benchmark(config, install_signal_handlers=False)


async def _websocket(config):
    config = replace(
        config, url=config.url.replace("http:", "ws:"), websocket=WebSocketConfig(), duration=0.3
    )
    return await run_websocket_benchmark(replace(config, num_requests=None), quiet=False)


async def _master(config):
    port, ready = free_port(), asyncio.Event()
    master = asyncio.create_task(run_master(config, "127.0.0.1", port, 1, ready=ready))
    await ready.wait()
    await run_worker_node("127.0.0.1", port)
    return await master


MODES = {"http": _http, "websocket": _websocket, "master": _master}
# The worker of the master test runs in the same process and judges its own share.
RUNS = {"http": 1, "websocket": 1, "master": 2}


def _run(mode, *, port=None, **options):
    """Run *mode* against a server, or against *port*; return the exit code."""

    async def handle(request):
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return web.Response(text="ok")
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for _ in ws:
            pass
        return ws

    async def main():
        app = web.Application()
        app.router.add_get("/", handle)
        async with Server(app) as server:
            url = f"http://127.0.0.1:{port or server.port}/"
            settings = {"connections": 2, "duration": None, "num_requests": 4, "threads": 1}
            config = BenchmarkConfig(url=url, **{**settings, **options})
            _, code = await MODES[mode](config)
            return code

    return asyncio.run(main())


@pytest.mark.parametrize("mode", MODES)
def test_a_target_that_never_answers_is_named(mode, caplog):
    port = closed_port()
    assert _run(mode, port=port) == 1
    named = [r for r in caplog.records if "exiting non-zero" in r.getMessage()]
    assert [f"127.0.0.1:{port}" in r.getMessage() for r in named] == [True] * RUNS[mode]


@pytest.mark.parametrize("mode", MODES)
def test_thresholds_are_evaluated_once_and_name_the_target(mode, tmp_path, capsys):
    out = tmp_path / "r.json"
    with (
        patch.object(
            run_lifecycle, "evaluate_thresholds", wraps=reporting.evaluate_thresholds
        ) as gate,
        patch.object(
            reporting, "evaluate_thresholds", wraps=reporting.evaluate_thresholds
        ) as writer,
    ):
        code = _run(mode, thresholds=[parse_threshold("p95 < 1us")], json_output=str(out))
    assert code == 2
    assert (gate.call_count, writer.call_count) == (RUNS[mode], 0)
    assert [t["passed"] for t in json.loads(out.read_text())["thresholds"]] == [False]
    heading = "(ws://127.0.0.1:" if mode == "websocket" else "(GET http://127.0.0.1:"
    assert f"SLO Threshold Results {heading}" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["http", "websocket"])
def test_the_text_of_a_crash_is_redacted(mode, caplog):
    target = "pywrkr.workers.worker" if mode == "http" else "pywrkr.websockets._socket_worker"

    async def crash(*args, **kwargs):
        raise RuntimeError(f"bad url {SECRET_URL}")

    with patch(target, crash):
        assert _run(mode, num_requests=None, duration=0.3) == 1
    crashes = [r.getMessage() for r in caplog.records if " crashed: " in r.getMessage()]
    assert len(crashes) == 2
    assert all("RuntimeError: bad url https://" in text for text in crashes)
    assert "s3cret" not in caplog.text and "t0k" not in caplog.text


def _finish(config, stats, **options):
    run = run_lifecycle.finish_run(
        stats, 1.0, 1, config, start_time=0.0, started_at=None, interrupted=False, **options
    )
    return asyncio.run(run)


def test_a_ramp_says_that_the_target_is_an_average(caplog):
    config = BenchmarkConfig(url="http://h/", duration=1.0, rate=50, rate_ramp=150, fail_on_rate=90)
    assert _finish(config, WorkerStats(total_requests=2), quiet=True) == 1
    assert "of the 100.00 average target, below the --fail-on-rate 90% floor" in caplog.text


@pytest.mark.parametrize(
    ("rate", "floor", "threshold_fails", "existing", "expected_code", "save"),
    [
        pytest.param(100, 90, False, False, 1, False, id="rate-floor-miss"),
        pytest.param(100, 90, True, True, 2, False, id="rate-floor-and-threshold-miss"),
        pytest.param(10, 90, False, False, 0, True, id="rate-floor-met"),
        pytest.param(100, 5, False, False, 0, True, id="advisory-shortfall"),
    ],
)
def test_baseline_save_uses_rate_floor_verdict(
    rate, floor, threshold_fails, existing, expected_code, save, tmp_path, capsys
):
    baseline, report = tmp_path / "baseline.json", tmp_path / "report.json"
    if existing:
        baseline.write_bytes(b"prior baseline")
    config = BenchmarkConfig(
        url="http://h/",
        duration=1.0,
        rate=rate,
        fail_on_rate=floor,
        thresholds=[parse_threshold("p95 < 0ms")] if threshold_fails else [],
        save_baseline=str(baseline),
        json_output=str(report),
    )

    code = _finish(config, WorkerStats(total_requests=10, latencies=[0.01] * 10))

    assert code == expected_code
    verdict = json.loads(report.read_text())["rate_verdict"]
    assert verdict["floor_failed"] is (not save)
    assert verdict["passed"] is (rate == 10)
    if save:
        assert json.loads(baseline.read_text())["rate_verdict"] == verdict
    else:
        if existing:
            assert baseline.read_bytes() == b"prior baseline"
        else:
            assert not baseline.exists()
        assert f"Baseline not saved to {baseline}:" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, 0),
        ({"export_errors": [{"exporter": "otel"}]}, 4),
        ({"failure": "only 1 of 2 workers returned results"}, 1),
        ({"nothing_worked": True, "export_errors": [{"exporter": "otel"}]}, 1),
    ],
)
def test_exit_codes(options, expected):
    config = BenchmarkConfig(url="http://h/")
    assert _finish(config, WorkerStats(total_requests=2), quiet=True, **options) == expected


SETTINGS = [
    "Method: GET",
    "Auth: Basic (user=bob)",
    "Cookies: 1",
    "Sessions: ",
    "Data: d -- 1 rows",
]


@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("users", [None, 1])
def test_both_http_runners_log_the_same_settings(users, quiet, caplog):
    async def handle(request):
        return web.Response(text="ok")

    async def main():
        app = web.Application()
        app.router.add_get("/", handle)
        async with Server(app) as server:
            scenario = Scenario(
                steps=[ScenarioStep(path="/")], data={"d": Feeder("d", "sequential", ({"a": "1"},))}
            )
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                connections=1,
                threads=1,
                users=users,
                duration=0.2,
                basic_auth="bob:s3cret",
                cookies=["a=b"],
                scenario=scenario,
                _quiet=quiet,
            )
            run = run_user_simulation if users else run_benchmark
            await run(config, install_signal_handlers=False)

    with caplog.at_level(logging.INFO, logger="pywrkr"):
        asyncio.run(main())
    assert [text in caplog.text for text in SETTINGS] == [not quiet] * len(SETTINGS)
    assert "s3cret" not in caplog.text
