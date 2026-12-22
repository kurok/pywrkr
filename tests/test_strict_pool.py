"""Strict comparison must report the requested pool and the final verdict (#598)."""

import io
import json
import tempfile
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from pywrkr.compare import config_differences, parse_fail_on
from pywrkr.config import BenchmarkConfig
from pywrkr.main import _build_compare_parser, _run_compare
from pywrkr.multi_baseline import compare_multi_results, render_multi_report
from pywrkr.reporting import _compare_with_baseline
from pywrkr.workers import run_user_simulation


class TestUserPool(AioHTTPTestCase):
    async def get_application(self):
        async def handle(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handle)
        return app

    async def test_user_pool_is_separate_from_concurrency(self):
        runs = []
        with tempfile.TemporaryDirectory() as tmp:
            for pool in (1, 10):
                path = Path(tmp) / f"{pool}.json"
                config = BenchmarkConfig(
                    url=f"http://127.0.0.1:{self.server.port}/",
                    users=10,
                    connections=pool,
                    duration=1,
                    think_time=0.1,
                    json_output=str(path),
                )
                stats, code = await run_user_simulation(config, install_signal_handlers=False)
                self.assertEqual(code, 0)
                self.assertGreater(stats.total_requests, 0)
                runs.append(json.loads(path.read_text()))
        self.assertEqual([run["connections"] for run in runs], [10, 10])
        self.assertEqual([run["config"]["connections"] for run in runs], [10, 10])
        self.assertEqual([run["config"]["pool_size"] for run in runs], [1, 10])
        self.assertIn("pool_size", " ".join(config_differences(*runs)))
        # A file from 6.0.0 has the user count as connections and no pool_size.
        old = json.loads(json.dumps(runs[0]))
        del old["config"]["pool_size"]
        self.assertEqual(config_differences(old, runs[1]), [])


@pytest.mark.parametrize(
    ("strict", "regression", "expected"), [(True, False, 1), (True, True, 1), (False, True, 3)]
)
def test_compare_json_matches_process_exit(tmp_path, capsys, strict, regression, expected):
    base, current = tmp_path / "a.json", tmp_path / "b.json"
    base.write_text('{"total_requests":10,"config":{"connections":1}}')
    current.write_text('{"total_requests":10,"config":{"connections":2}}')
    argv = [str(base), str(current), "--format", "json"]
    if strict:
        argv.append("--strict-config")
    if regression:
        argv.extend(["--fail-on", "total_requests > -1"])
    with pytest.raises(SystemExit) as exit_info:
        _run_compare(_build_compare_parser().parse_args(argv))
    payload = json.loads(capsys.readouterr().out)
    assert payload["config_warnings"]
    assert payload["regressed"] is regression
    assert payload["exit_code"] == exit_info.value.code == expected


def test_live_baseline_json_matches_strict_exit(tmp_path):
    base = tmp_path / "a.json"
    base.write_text('{"total_requests":10,"config":{"connections":1}}')
    config = BenchmarkConfig(
        url="http://example.org", baseline=str(base), strict_config=True, compare_format="json"
    )
    out = io.StringIO()
    code = _compare_with_baseline({"total_requests": 10, "config": {"connections": 2}}, config, out)
    assert json.loads(out.getvalue())["exit_code"] == code == 1


@pytest.mark.parametrize("regression", [False, True])
def test_strict_endpoint_json_matches_multi_gate(regression):
    endpoint = {"method": "GET", "url": "http://h/a", "total_requests": 10}
    base = {"endpoints": [dict(endpoint, config={"connections": 1})]}
    current = {"endpoints": [dict(endpoint, config={"connections": 2})]}
    rules = [parse_fail_on("total_requests > -1")] if regression else []
    comparison = compare_multi_results(base, current, ["GET http://h/a"], rules, strict=True)
    out = io.StringIO()
    render_multi_report(comparison, "json", out)
    payload = json.loads(out.getvalue())
    reported = payload["endpoints"][0]
    assert reported["regressed"] is regression
    assert reported["exit_code"] == payload["exit_code"] == comparison.exit_code == 1
