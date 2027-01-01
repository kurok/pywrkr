"""StepAssertions given as an object must be evaluated the same way on workers."""

import asyncio
import json
import re

import pytest
from aiohttp import web

from pywrkr import BenchmarkConfig, Scenario, ScenarioStep, StepAssertions
from pywrkr.assertions import HeaderAssertion
from pywrkr.distributed import (
    _deserialize_scenario_step,
    _pattern_text,
    _serialize_scenario_step,
    run_master,
    run_worker_node,
)
from pywrkr.workers import run_benchmark


async def _run(step, distributed):
    async def target(_request):
        return web.Response(status=200, text="body OK")

    app = web.Application()
    app.router.add_get("/", target)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    config = BenchmarkConfig(
        url=f"http://127.0.0.1:{port}/",
        connections=1,
        duration=None,
        num_requests=4,
        scenario=Scenario(name="s", steps=[step]),
        _quiet=True,
    )
    try:
        if not distributed:
            stats, code = await asyncio.wait_for(
                run_benchmark(config, install_signal_handlers=False), 20
            )
        else:
            probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
            control = probe.sockets[0].getsockname()[1]
            probe.close()
            await probe.wait_closed()
            ready = asyncio.Event()
            master = asyncio.create_task(run_master(config, "127.0.0.1", control, 2, ready=ready))
            await asyncio.wait_for(ready.wait(), 5)
            nodes = [asyncio.create_task(run_worker_node("127.0.0.1", control)) for _ in range(2)]
            stats, code = await asyncio.wait_for(master, 20)
            await asyncio.wait_for(asyncio.gather(*nodes), 20)
    finally:
        await runner.cleanup()
    return stats.total_requests, stats.errors, code


RULES = {
    "status": lambda: StepAssertions(status=201),
    "body_contains": lambda: StepAssertions(body_contains="missing"),
}


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize("distributed", [False, True], ids=["single", "distributed"])
def test_failing_rule_fails_every_request(rule, distributed):
    step = ScenarioStep(path="/", assertions=RULES[rule]())
    assert asyncio.run(_run(step, distributed)) == (4, 4, 1)


@pytest.mark.parametrize("distributed", [False, True], ids=["single", "distributed"])
def test_regex_flags_are_kept(distributed):
    rules = StepAssertions(body_regex=re.compile("body ok", re.IGNORECASE))
    step = ScenarioStep(path="/", assertions=rules)
    assert asyncio.run(_run(step, distributed)) == (4, 0, 0)


@pytest.mark.parametrize("distributed", [False, True], ids=["single", "distributed"])
def test_control_legacy_fields(distributed):
    step = ScenarioStep(path="/", assert_status=201)
    assert asyncio.run(_run(step, distributed)) == (4, 4, 1)


@pytest.mark.parametrize(
    "pattern",
    [
        re.compile("a.b", re.IGNORECASE | re.DOTALL),
        re.compile("(?m)^b$", re.IGNORECASE),
        re.compile("a b  # text", re.VERBOSE),
        re.compile("a b  # (", re.VERBOSE | re.IGNORECASE),
        re.compile(r"\w+", re.ASCII),
        re.compile("(?i)plain"),
        re.compile("plain"),
    ],
)
def test_a_pattern_has_the_same_flags_on_the_worker(pattern):
    header = HeaderAssertion("X", pattern=pattern)
    step = ScenarioStep("/", assertions=StepAssertions(body_regex=pattern, header_rules=(header,)))
    received = _deserialize_scenario_step(json.loads(json.dumps(_serialize_scenario_step(step))))
    assert received.assertions.body_regex.flags == pattern.flags
    assert received.assertions.header_rules[0].pattern.flags == pattern.flags
    assert _pattern_text(re.compile("plain")) == "plain"
