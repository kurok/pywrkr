"""CLI target selection when a URL file supplies scenario origins."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.compare import EXIT_USAGE
from pywrkr.main import _build_parser, _parse_and_validate_args
from tests.helpers import cli, run_main


def _write_inputs(tmp_path, urls, scenario):
    url_file = tmp_path / "urls.txt"
    url_file.write_text("\n".join(urls) + "\n")
    scenario_file = tmp_path / "scenario.json"
    scenario_file.write_text(json.dumps(scenario))
    return ["--url-file", str(url_file), "--scenario", str(scenario_file), "-n", "1"]


@pytest.mark.parametrize("base_url", [None, "https://fallback.test"], ids=["missing", "unused-tls"])
def test_url_file_supplies_scenario_targets(tmp_path, base_url):
    urls = ["http://first.test/prefix", "http://second.test/other"]
    scenario = {"steps": [{"method": "GET", "path": "/ok"}]}
    if base_url is not None:
        scenario["base_url"] = base_url
    argv = _write_inputs(tmp_path, urls, scenario)
    parser = _build_parser()

    _, args = _parse_and_validate_args(
        parser, parser.parse_args([*argv, "--ca-bundle", str(tmp_path / "missing.pem")])
    )

    assert [entry.url for entry in args.url_entries] == urls


@pytest.mark.parametrize(
    ("url", "step"),
    [
        ("https://target.test", {"path": "/ok"}),
        ("http://target.test", {"ws": "wss://socket.test/ok"}),
    ],
    ids=["https-entry", "wss-step"],
)
def test_url_file_scenario_still_checks_ca_bundle_for_active_tls_targets(tmp_path, url, step):
    argv = _write_inputs(tmp_path, [url], {"base_url": "http://fallback.test", "steps": [step]})
    missing_bundle = tmp_path / "missing.pem"

    result = run_main(*argv, "--ca-bundle", str(missing_bundle))

    assert result.returncode == EXIT_USAGE
    assert f"--ca-bundle {missing_bundle}" in result.stderr


class TestUrlFileScenarioExecution(unittest.IsolatedAsyncioTestCase):
    async def test_cli_runs_relative_steps_against_each_entry_origin(self):
        hits = []

        async def record(request):
            hits.append((request.host, request.method, request.path_qs))
            return web.Response(text="ok")

        def app():
            application = web.Application()
            application.router.add_route("*", "/{path:.*}", record)
            return application

        async with TestServer(app()) as first, TestServer(app()) as second:
            with TemporaryDirectory() as directory:
                argv = _write_inputs(
                    Path(directory),
                    [str(first.make_url("/prefix?entry=1")), str(second.make_url("/other"))],
                    {"steps": [{"method": "GET", "path": "/ok?step=1"}]},
                )
                result = await asyncio.to_thread(cli, *argv, "-c", "1", timeout=20)

            assert result.returncode == 0, result.stderr
            assert hits == [
                (f"127.0.0.1:{first.port}", "GET", "/ok?step=1"),
                (f"127.0.0.1:{second.port}", "GET", "/ok?step=1"),
            ]
