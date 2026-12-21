"""A rendered scenario step path cannot move a request to another host (#493)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

import pywrkr
import pywrkr.templating as templating
from pywrkr.config import (
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    WorkerStats,
    check_scenario_steps,
    load_scenario,
)
from pywrkr.workers import _render_step

# Looked up by name so a missing class fails the tests that need it, not the whole file.
StepPathError = getattr(templating, "StepPathError", None) or type("Missing", (BaseException,), {})

BAD_VALUES = [".evil.test/x", "@evil.test/x", ":8443/x", "7/x", "x", "https://evil.test/"]


class Servers:
    """Server A answers ``/login`` with a JSON body; server B records what reaches it."""

    def __init__(self, next_values: list[str]) -> None:
        self.next_values = next_values
        self.logins = 0
        self.a_paths: list[str] = []
        self.b_requests: list[dict[str, str]] = []
        self.port_a = 0
        self.port_b = 0

    async def login(self, request: web.Request) -> web.Response:
        self.a_paths.append(request.path_qs)
        index = min(self.logins, len(self.next_values) - 1)
        self.logins += 1
        value = self.next_values[index].replace("{B}", str(self.port_b))
        return web.json_response({"next": value})

    async def other(self, request: web.Request) -> web.Response:
        self.a_paths.append(request.path_qs)
        return web.Response(text="ok")

    async def target_b(self, request: web.Request) -> web.Response:
        self.b_requests.append({"path": request.path_qs, **request.headers})
        return web.Response(text="b")


async def _start(routes: dict[str, Any]) -> tuple[web.AppRunner, int]:
    app = web.Application()
    for route, handler in routes.items():
        app.router.add_get(route, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]


async def _run(
    servers: Servers,
    scenario_data: dict,
    tmp_path: Path,
    *,
    random_param: bool = False,
    cookies: list[str] | None = None,
) -> WorkerStats:
    runner_b, servers.port_b = await _start({"/{tail:.*}": servers.target_b})
    routes = {route: servers.other for route in ("/ok", "/a", "/a/{id}", "/")}
    runner_a, servers.port_a = await _start({"/login": servers.login, **routes})
    try:
        data = dict(scenario_data)
        data.setdefault("base_url", f"http://127.0.0.1:{servers.port_a}")
        path = tmp_path / "s.json"
        path.write_text(json.dumps(data))
        config = BenchmarkConfig(
            url=f"http://127.0.0.1:{servers.port_a}/",
            connections=1,
            threads=1,
            duration=1.0,
            timeout_sec=5,
            think_time=0.0,
            scenario=load_scenario(str(path)),
            random_param=random_param,
            cookies=cookies or [],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            stats, _ = await pywrkr.run_benchmark(config)
        return stats
    finally:
        await runner_a.cleanup()
        await runner_b.cleanup()


def _two_step(path: str) -> dict:
    return {
        "name": "s",
        "steps": [
            {"name": "login", "path": "/login", "extract": {"next": {"json": "next"}}},
            {"name": "follow", "path": path},
        ],
    }


def test_extracted_path_cannot_change_host(tmp_path: Path) -> None:
    servers = Servers(["@127.0.0.1:{B}/x"])
    stats = asyncio.run(_run(servers, _two_step("${next}"), tmp_path, cookies=["sid=1"]))
    assert servers.b_requests == []
    assert stats.error_types["StepPathError"] >= 1
    assert stats.crashed_workers == 0


@pytest.mark.parametrize("value", BAD_VALUES)
def test_rendered_path_forms_are_refused(value: str) -> None:
    step = ScenarioStep(path="${next}")
    with pytest.raises(StepPathError) as excinfo:
        _render_step(step, {}, {"next": value}, False)
    assert value not in str(excinfo.value)


def test_data_file_path_cannot_change_host(tmp_path: Path) -> None:
    (tmp_path / "rows.csv").write_text("path\n@evil.test/x\n")
    scenario_path = tmp_path / "s.json"
    scenario_path.write_text(
        json.dumps(
            {
                "name": "s",
                "data": {"rows": {"file": "rows.csv"}},
                "steps": [{"name": "follow", "path": "${rows.path}"}],
            }
        )
    )
    scenario = load_scenario(str(scenario_path))
    step = scenario.steps[0]
    with pytest.raises(StepPathError) as excinfo:
        _render_step(step, {}, {}, False, {"rows": {"path": "@evil.test/x"}})
    assert "evil.test" not in str(excinfo.value)


def test_bad_path_is_one_error_and_the_user_lives_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    servers = Servers(["@evil.test/secret-token", "/ok"])
    caplog.set_level(logging.WARNING)
    stats = asyncio.run(_run(servers, _two_step("${next}"), tmp_path))
    assert stats.error_types["StepPathError"] == 1
    assert "/ok" in servers.a_paths
    assert stats.crashed_workers == 0
    assert stats.errors == 1
    assert "secret-token" not in caplog.text
    assert not any("secret-token" in key for key in stats.error_types)


def test_random_param_with_malformed_value_does_not_crash(tmp_path: Path) -> None:
    servers = Servers(["@[::1/x"])
    stats = asyncio.run(_run(servers, _two_step("${next}"), tmp_path, random_param=True))
    assert stats.crashed_workers == 0
    assert stats.errors >= 1
    assert servers.b_requests == []


def test_bad_url_from_make_url_is_counted_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(url: str, random_param: bool) -> str:
        raise ValueError("Invalid IPv6 URL")

    monkeypatch.setattr("pywrkr.workers.make_url", broken)
    servers = Servers(["/ok"])
    stats = asyncio.run(_run(servers, _two_step("${next}"), tmp_path))
    assert stats.crashed_workers == 0
    assert stats.error_types["InvalidURL"] >= 1


def test_literal_host_changing_path_is_refused_at_load(tmp_path: Path) -> None:
    for bad in ("@10.0.0.5/x", ".evil.test/x", "x", "https://evil.test/"):
        path = tmp_path / "s.json"
        path.write_text(json.dumps({"name": "s", "steps": [{"path": bad}]}))
        with pytest.raises(ValueError, match="must start with") as excinfo:
            load_scenario(str(path))
        assert bad not in str(excinfo.value)
        config = BenchmarkConfig(
            url="http://10.0.0.1", scenario=Scenario(steps=[ScenarioStep(path=bad)]), _quiet=True
        )
        with pytest.raises(ValueError, match="must start with") as excinfo:
            check_scenario_steps(config)
        assert bad not in str(excinfo.value)


def test_literal_prefix_before_placeholder_is_refused_at_load(tmp_path: Path) -> None:
    for bad in ("@evil.test/${id}", "api/${id}"):
        path = tmp_path / "s.json"
        path.write_text(json.dumps({"name": "s", "steps": [{"path": bad}]}))
        with pytest.raises(ValueError, match="must start with"):
            load_scenario(str(path))
        config = BenchmarkConfig(
            url="http://10.0.0.1", scenario=Scenario(steps=[ScenarioStep(path=bad)]), _quiet=True
        )
        with pytest.raises(ValueError, match="must start with"):
            check_scenario_steps(config)
    for good in ("${next}", "/a/${id}"):
        path = tmp_path / "s.json"
        path.write_text(json.dumps({"name": "s", "steps": [{"path": good}]}))
        load_scenario(str(path))
        config = BenchmarkConfig(
            url="http://10.0.0.1", scenario=Scenario(steps=[ScenarioStep(path=good)]), _quiet=True
        )
        check_scenario_steps(config)


def test_same_origin_paths_still_work(tmp_path: Path) -> None:
    for path in ("", "/a", "?q=1", "/a/${id}"):
        servers = Servers(["7"])
        data = {
            "name": "s",
            "steps": [
                {"name": "login", "path": "/login", "extract": {"id": {"json": "next"}}},
                {"name": "follow", "path": path},
            ],
        }
        stats = asyncio.run(_run(servers, data, tmp_path))
        assert stats.errors == 0, path
        assert len(servers.a_paths) > 1, path


def test_rendered_leading_slash_value_still_works(tmp_path: Path) -> None:
    servers = Servers(["/ok?page=2"])
    stats = asyncio.run(_run(servers, _two_step("${next}"), tmp_path))
    assert stats.errors == 0
    assert "/ok?page=2" in servers.a_paths


def test_ws_step_with_absolute_url_is_exempt() -> None:
    step = ScenarioStep(path="ws://127.0.0.1:9/echo", ws="ws://127.0.0.1:9/echo")
    path, _headers, _body = _render_step(step, {}, {}, False)
    assert path == "ws://127.0.0.1:9/echo"
