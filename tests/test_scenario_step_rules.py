"""How scenario steps run: header case, think_time 0, expected statuses, content type."""

import asyncio
import json
import socket
import time

import pytest
from aiohttp import web

from pywrkr.assertions import parse_step_assertions
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, load_scenario
from pywrkr.distributed import _deserialize_scenario, _serialize_scenario
from pywrkr.har_import import HarEntry, HarImportConfig, har_to_scenario
from pywrkr.openapi_import import OpenApiImportConfig, openapi_to_scenario
from pywrkr.templating import apply_extractors, compile_extractor
from pywrkr.workers import _prepare_step_body, run_benchmark


def _run(steps, *, num_requests, think_time=0.0, http2=False, scenario_think=None):
    """Run *steps* with one user against a local server; return (stats, seen)."""
    seen = []

    async def handler(request):
        seen.append((request.path, request.headers.getall("Content-Type", [])))
        status = int(request.query.get("status", 200))
        headers = {"X-Trace-Id": "abc"}
        return web.Response(status=status, text="ok", headers=headers)

    async def h2_app(scope, receive, send):
        if scope["type"] != "http":
            return
        while (await receive()).get("more_body"):
            pass
        seen.append((scope["path"], []))
        headers = [(b"x-trace-id", b"abc"), (b"content-length", b"2")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"ok"})

    async def bench(port):
        extra = {} if scenario_think is None else {"think_time": scenario_think}
        config = BenchmarkConfig(
            url=f"http://127.0.0.1:{port}/",
            connections=1,
            duration=None,
            num_requests=num_requests,
            scenario=Scenario(steps=steps, **extra),
            think_time=think_time,
            think_time_jitter=0.0,
            http2=http2,
            _quiet=True,
        )
        stats, _ = await run_benchmark(config)
        return stats

    async def go_h2():
        from hypercorn.asyncio import serve
        from hypercorn.config import Config

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server_config = Config()
        server_config.bind = [f"127.0.0.1:{port}"]
        server_config.errorlog = None
        shutdown = asyncio.Event()
        task = asyncio.create_task(serve(h2_app, server_config, shutdown_trigger=shutdown.wait))
        try:
            for _ in range(100):
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                except OSError:
                    await asyncio.sleep(0.05)
                    continue
                writer.close()
                break
            return await bench(port)
        finally:
            shutdown.set()
            await asyncio.wait_for(task, timeout=5)

    async def go():
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            return await bench(runner.addresses[0][1])
        finally:
            await runner.cleanup()

    return asyncio.run(go_h2() if http2 else go()), seen


def _step(path, **data):
    return ScenarioStep(
        path=path,
        name=path,
        assertions=parse_step_assertions(data, "Step 0"),
        assert_status=data.get("assert_status"),
    )


# -- header names ignore case (#552) ------------------------------------------


@pytest.mark.parametrize("name", ["x-trace-id", "X-TRACE-ID", "X-Trace-Id"])
def test_header_extractor_ignores_case(name):
    rule = compile_extractor("t", "header", name)
    for headers in ({"X-Trace-Id": "abc"}, {"x-trace-id": "abc"}):
        assert apply_extractors({"t": rule}, b"", headers) == ({"t": "abc"}, [])


def test_header_extractor_takes_the_first_of_two_spellings():
    rule = compile_extractor("t", "header", "x-a")
    assert apply_extractors({"t": rule}, b"", {"X-A": "1", "x-a": "2"})[0] == {"t": "1"}


@pytest.mark.parametrize("http2", [False, True])
def test_header_rules_ignore_case_on_both_backends(http2):
    if http2:
        pytest.importorskip("httpx")
        pytest.importorskip("h2")
        pytest.importorskip("hypercorn")
    login = _step("/login", assert_header={"x-TRACE-id": "abc"})
    login.extract = {"t": compile_extractor("t", "header", "x-TRACE-id")}
    stats, seen = _run([login, _step("/next/${t}")], num_requests=2, http2=http2)
    assert [path for path, _ in seen] == ["/login", "/next/abc"]
    assert stats.errors == 0, dict(stats.error_types)


# -- think_time 0 means no pause (#553) ---------------------------------------


@pytest.mark.parametrize("where", ["step", "scenario"])
def test_explicit_zero_think_time_does_not_pause(where):
    step = ScenarioStep(path="/", think_time=0 if where == "step" else None)
    started = time.monotonic()
    _run([step], num_requests=3, think_time=5.0, scenario_think=0 if where == "scenario" else None)
    assert time.monotonic() - started < 4.0


def test_step_zero_wins_over_scenario_value():
    started = time.monotonic()
    _run([ScenarioStep(path="/", think_time=0)], num_requests=3, scenario_think=5.0)
    assert time.monotonic() - started < 4.0


def test_unset_think_time_uses_the_option():
    started = time.monotonic()
    _run([ScenarioStep(path="/")], num_requests=3, think_time=0.3)
    assert time.monotonic() - started >= 0.6


@pytest.mark.parametrize(
    "extra, expected",
    [({}, None), ({"think_time": None}, None), ({"think_time": 0}, 0), ({"think_time": 2}, 2)],
)
def test_loader_and_wire_format_keep_unset_apart_from_zero(tmp_path, extra, expected):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"steps": [{"path": "/"}], **extra}))
    scenario = load_scenario(str(path))
    assert scenario.think_time == expected
    wire = json.loads(json.dumps(_serialize_scenario(scenario)))
    # A worker of an earlier version reads this key and needs a number.
    assert isinstance(wire.get("think_time", 0.0), (int, float))
    assert _deserialize_scenario(wire).think_time == expected


@pytest.mark.parametrize("sent, expected", [(0.0, None), (1.5, 1.5)])
def test_payload_of_an_earlier_master(sent, expected):
    # Earlier masters sent 0.0 for "not set".
    wire = {"think_time": sent, "steps": [{"path": "/"}]}
    assert _deserialize_scenario(wire).think_time == expected


def test_har_import_think_time():
    entries = [HarEntry(method="GET", url="http://h.test/", headers={})]
    assert har_to_scenario(entries, HarImportConfig())["think_time"] == 0.0
    assert "think_time" not in har_to_scenario(entries, HarImportConfig(add_think_time=False))


def test_openapi_import_writes_an_explicit_zero():
    spec = {"openapi": "3.0.0", "info": {"title": "t"}, "paths": {"/a": {"get": {}}}}
    assert "think_time" not in openapi_to_scenario(spec).scenario
    report = openapi_to_scenario(spec, OpenApiImportConfig(think_time=0.0))
    assert report.scenario["think_time"] == 0.0


# -- an expected status is not an error (#557) --------------------------------


@pytest.mark.parametrize("status", [404, 503])
def test_expected_status_is_a_success(status):
    stats, _ = _run([_step(f"/a?status={status}", assert_status=status)], num_requests=2)
    assert stats.errors == 0
    assert not stats.error_types
    assert not stats.step_errors
    assert stats.status_codes == {status: 2}


@pytest.mark.parametrize(
    "step, key",
    [
        (_step("/a?status=500", assert_status=404), "AssertStatus: expected 404, got 500"),
        (_step("/a?status=404", assert_status=200), "AssertStatus: expected 200, got 404"),
        (
            _step("/a?status=404", assert_status=404, assert_body_contains="no"),
            "AssertBody: 'no' not found",
        ),
        (_step("/a?status=404", assert_body_contains="ok"), "HTTP 404"),
    ],
)
def test_other_failures_stay_one_error_each(step, key):
    stats, _ = _run([step], num_requests=2)
    assert stats.errors == 2
    assert dict(stats.error_types) == {key: 2}
    assert sum(stats.step_errors.values()) == 2


def test_extract_failure_on_an_expected_status_is_one_error():
    step = _step("/a?status=404", assert_status=404)
    step.extract = {"t": compile_extractor("t", "header", "x-missing")}
    stats, _ = _run([step], num_requests=2)
    assert stats.errors == 2
    assert stats.extract_failures == 2


# -- a step's own content type is kept (#559) ---------------------------------


@pytest.mark.parametrize("name", ["content-type", "CONTENT-TYPE", "Content-type"])
def test_own_content_type_is_kept(name):
    step = ScenarioStep(
        path="/", method="POST", body={"a": 1}, headers={name: "application/vnd.x+json"}
    )
    _, seen = _run([step], num_requests=1)
    assert seen == [("/", ["application/vnd.x+json"])]


def test_content_type_is_added_when_absent():
    headers = {}
    _prepare_step_body([1], headers)
    assert headers == {"Content-Type": "application/json"}
