#!/usr/bin/env python3
"""Tests for the public Python API (pywrkr.run / pywrkr.arun)."""

import asyncio
import contextlib
import copy
import dataclasses
import io
import json
import os
import re
import signal
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import pywrkr
from pywrkr.api import (
    EXIT_THRESHOLD_BREACH,
    Latency,
    Percentiles,
    Result,
    ThresholdVerdict,
    build_result,
)
from pywrkr.backends import CABundleError
from pywrkr.config import Scenario, ScenarioStep, SSLConfig


class TestPublicSurface(unittest.TestCase):
    def test_documented_names_are_exported(self):
        for name in (
            "run",
            "arun",
            "Config",
            "Result",
            "Latency",
            "Percentiles",
            "ThresholdVerdict",
            "LiveStats",
            "load_scenario",
            "__version__",
        ):
            self.assertIn(name, pywrkr.__all__, name)
            self.assertTrue(hasattr(pywrkr, name), name)

    def test_every_exported_name_resolves(self):
        self.assertEqual(len(pywrkr.__all__), len(set(pywrkr.__all__)))
        missing = [name for name in pywrkr.__all__ if not hasattr(pywrkr, name)]
        self.assertEqual(missing, [])

    def test_config_is_the_benchmark_config(self):
        # One config type, so the library and the CLI cannot drift apart.
        self.assertIs(pywrkr.Config, pywrkr.BenchmarkConfig)

    def test_worker_internals_are_no_longer_public(self):
        for name in ("worker", "user_worker", "scenario_worker", "make_url", "LiveDashboard"):
            self.assertNotIn(name, pywrkr.__all__, name)

    def test_removed_worker_internals_no_longer_import(self):
        # The 2.0 deprecation shims are gone; the real homes still work.
        for name in (
            "worker",
            "user_worker",
            "scenario_worker",
            "show_progress",
            "create_trace_config",
            "make_url",
            "LiveDashboard",
        ):
            with self.assertRaises(AttributeError, msg=name):
                getattr(pywrkr, name)
        from pywrkr.backends import create_trace_config  # noqa: F401
        from pywrkr.workers import make_url, worker  # noqa: F401

    def test_unknown_attribute_still_raises(self):
        with self.assertRaises(AttributeError):
            pywrkr.definitely_not_a_thing

    def test_py_typed_marker_is_shipped(self):
        marker = os.path.join(os.path.dirname(pywrkr.__file__), "py.typed")
        self.assertTrue(os.path.isfile(marker))


class TestResultShape(unittest.TestCase):
    def _result(self, **overrides):
        data = {
            "duration_sec": 2.0,
            "total_requests": 100,
            "total_errors": 5,
            "requests_per_sec": 50.0,
            "total_bytes": 2048,
            "status_codes": {"200": 95, "500": 5},
            "error_types": {"HTTP 500": 5},
            "http_versions": {"1.1": 100},
            "rps_timeline": [[0.0, 50], [1.0, 50]],
            "latency": {"min": 0.001, "max": 0.5, "mean": 0.02, "median": 0.018, "stdev": 0.01},
            "percentiles": {"p50": 0.018, "p95": 0.05, "p99": 0.12, "p99.9": 0.4},
            "step_stats": {"login": {"count": 50, "errors": 0}},
        }
        data.update(overrides)
        return Result(_data=data, stats=pywrkr.WorkerStats())

    def test_headline_numbers(self):
        r = self._result()
        self.assertEqual(r.total_requests, 100)
        self.assertEqual(r.total_errors, 5)
        self.assertEqual(r.requests_per_sec, 50.0)
        self.assertEqual(r.duration, 2.0)
        self.assertEqual(r.total_bytes, 2048)
        self.assertAlmostEqual(r.error_rate, 5.0)

    def test_error_rate_with_no_requests(self):
        self.assertEqual(self._result(total_requests=0, total_errors=0).error_rate, 0.0)

    def test_latency_is_typed(self):
        latency = self._result().latency
        self.assertIsInstance(latency, Latency)
        self.assertEqual(latency.mean, 0.02)

    def test_percentiles_by_attribute_and_key(self):
        pct = self._result().percentiles
        self.assertIsInstance(pct, Percentiles)
        self.assertEqual(pct.p95, 0.05)
        self.assertEqual(pct["p99.9"], 0.4)
        self.assertIn("p99.9", pct)
        self.assertEqual(pct.get("p99.99", 1.0), 1.0)
        self.assertEqual(pct.as_dict()["p50"], 0.018)

    def test_missing_percentile_reads_as_zero_by_attribute(self):
        self.assertEqual(self._result(percentiles={}).percentiles.p95, 0.0)

    def test_status_codes_are_ints(self):
        self.assertEqual(self._result().status_codes, {200: 95, 500: 5})

    def test_timeline_and_steps(self):
        r = self._result()
        self.assertEqual(r.rps_timeline, [(0.0, 50), (1.0, 50)])
        self.assertEqual(r.steps["login"]["count"], 50)
        self.assertEqual(r.http_versions, {"1.1": 100})

    def test_to_dict_is_a_copy(self):
        r = self._result()
        first = r.to_dict()
        first["total_requests"] = 999
        first["latency"]["mean"] = 999
        self.assertEqual(r.to_dict()["total_requests"], 100)
        self.assertEqual(r.to_dict()["latency"]["mean"], 0.02)

    def test_steps_is_a_copy(self):
        r = self._result()
        r.steps["login"]["count"] = 0
        self.assertEqual(r.steps["login"]["count"], 50)

    def test_to_json_round_trips(self):
        r = self._result()
        self.assertEqual(json.loads(r.to_json()), r.to_dict())

    def test_verdicts(self):
        passing = Result(_data={}, stats=pywrkr.WorkerStats(), thresholds=())
        self.assertTrue(passing.passed)
        self.assertEqual(passing.exit_code, 0)

        failing = Result(
            _data={},
            stats=pywrkr.WorkerStats(),
            thresholds=(ThresholdVerdict("p95 < 1ms", "p95", 0.5, False),),
        )
        self.assertFalse(failing.passed)
        self.assertEqual(failing.exit_code, EXIT_THRESHOLD_BREACH)


class TestVerdictMatrix(unittest.TestCase):
    """`passed` is thresholds-only; `exit_code` is the CLI's overall verdict."""

    def test_rate_floor_and_threshold_precedence(self):
        from pywrkr.reporting import parse_threshold

        for floor, breach, code in (
            (None, False, 0),
            (40, False, 0),
            (90, False, 1),
            (90, True, 2),
        ):
            with self.subTest(floor=floor, breach=breach):
                config = pywrkr.Config(
                    url="http://127.0.0.1/",
                    duration=1,
                    rate=100,
                    fail_on_rate=floor,
                    thresholds=[parse_threshold("rps >= 60")] if breach else [],
                )
                result = build_result(pywrkr.WorkerStats(total_requests=50), config, 1)
                self.assertEqual(result.to_dict()["rate_verdict"]["floor_failed"], floor == 90)
                self.assertEqual(result.passed, not breach)
                self.assertEqual(result.exit_code, code)

    def test_verdicts_across_outcomes(self):
        breach = (ThresholdVerdict("p95 < 1ms", "p95", 0.5, False),)
        cases = [
            # name, requests, errors, thresholds, passed, all_failed, exit_code
            ("clean", 100, 0, (), True, False, 0),
            ("partial", 100, 40, (), True, False, 0),
            ("all-failed", 100, 100, (), True, True, 1),
            ("breach", 100, 0, breach, False, False, 2),
            ("breach+all-failed", 100, 100, breach, False, True, 2),
        ]
        for name, requests, errors, thresholds, passed, all_failed, code in cases:
            with self.subTest(name):
                r = Result(
                    _data={"total_requests": requests, "total_errors": errors},
                    stats=pywrkr.WorkerStats(),
                    thresholds=thresholds,
                )
                self.assertEqual(r.passed, passed)
                self.assertEqual(r.all_failed, all_failed)
                self.assertEqual(r.exit_code, code)


class TestArgumentHandling(unittest.IsolatedAsyncioTestCase):
    async def test_user_mode_rejects_a_request_count_before_dispatch(self):
        url = "http://127.0.0.1:1/"
        for duration in (None, 0.2):
            options = dict(users=1, num_requests=1, duration=duration)
            for target, kwargs in ((url, options), (pywrkr.Config(url=url, **options), {})):
                with self.subTest(duration=duration, prebuilt=not kwargs):
                    with patch("pywrkr.api.run_user_simulation", new_callable=AsyncMock) as runner:
                        runner.side_effect = AssertionError("started an unbounded user run")
                        with self.assertRaisesRegex(ValueError, "users.*num_requests"):
                            await pywrkr.arun(target, **kwargs)
                        runner.assert_not_awaited()

    async def test_rejects_a_non_url_target(self):
        for bad in (None, 42):
            with self.assertRaises(TypeError, msg=repr(bad)):
                await pywrkr.arun(bad)
        for blank in ("", "   "):
            with self.assertRaises(ValueError, msg=repr(blank)):
                await pywrkr.arun(blank)

    async def test_rejects_unknown_options(self):
        with self.assertRaises(TypeError) as ctx:
            await pywrkr.arun("http://example.com", nonsense=1)
        self.assertIn("nonsense", str(ctx.exception))

    async def test_run_accepts_headers_and_cookies_kwargs(self):
        """Every Config field must be reachable, including default_factory ones.

        _build_config validated kwargs with hasattr(BenchmarkConfig, k), and a
        field declared with field(default_factory=...) is not a class
        attribute -- so the public API rejected headers, cookies, tags,
        thresholds, ssl_config and fail_on, all of which the docstring promises.
        """
        from pywrkr.api import _build_config

        config = _build_config(
            "http://example.com",
            {"headers": {"X-A": "1"}, "cookies": ["a=b"], "tags": {"env": "t"}},
        )
        self.assertEqual(config.headers, {"X-A": "1"})
        self.assertEqual(config.cookies, ["a=b"])
        self.assertEqual(config.tags, {"env": "t"})

    async def test_every_config_field_is_accepted(self):
        """The guard against this drifting again as fields are added."""
        from pywrkr.api import _build_config

        rejected = []
        for field in dataclasses.fields(pywrkr.Config):
            if field.name == "url":
                continue
            try:
                _build_config(
                    "http://example.com", {field.name: getattr(pywrkr.Config(url="x"), field.name)}
                )
            except TypeError as exc:
                if "Unknown option" in str(exc):
                    rejected.append(field.name)
        self.assertEqual(rejected, [], f"public API rejects Config fields: {rejected}")

    def test_api_ssl_config_none_handled_cleanly(self):
        from pywrkr.api import _build_config

        url = "https://example.com"
        source = pywrkr.Config(url=url, ssl_config=None)
        with patch.dict(os.environ, {"PYWRKR_SSL_VERIFY": "1"}, clear=True):
            self.assertTrue(_build_config(url, {"ssl_config": None}).ssl_config.verify)
            self.assertTrue(_build_config(source, {}).ssl_config.verify)
        self.assertIsNone(source.ssl_config)

    def test_api_explicit_ssl_config_verify_false_overrides_env(self):
        from pywrkr.api import _build_config

        url = "https://example.com"
        source = pywrkr.Config(url=url, ssl_config=SSLConfig(verify=False))
        assigned = pywrkr.Config(url=url)
        assigned.ssl_config = SSLConfig()
        edited = pywrkr.Config(url=url)
        edited.ssl_config.verify = False
        cases = {
            "constructor": source,
            "assignment": assigned,
            "in-place edit": edited,
            "replace": dataclasses.replace(source),
            "deepcopy": copy.deepcopy(source),
        }
        with patch.dict(os.environ, {"PYWRKR_SSL_VERIFY": "1"}, clear=True):
            for name, config in cases.items():
                with self.subTest(case=name):
                    self.assertFalse(_build_config(config, {}).ssl_config.verify)
            self.assertFalse(source.ssl_config.verify)

    def test_api_reused_ssl_default_reads_env_only_on_prebuilt_config(self):
        from pywrkr.api import _build_config

        url = "https://example.com"
        untouched = pywrkr.Config(url=url).ssl_config
        prebuilt = pywrkr.Config(url=url, ssl_config=untouched)
        env = {"PYWRKR_SSL_VERIFY": "1", "PYWRKR_ALLOW_INSECURE_CREDENTIALS": "1"}
        with patch.dict(os.environ, env, clear=True):
            inherited = _build_config(prebuilt, {}).ssl_config
            literal = _build_config(url, {"ssl_config": untouched}).ssl_config

        self.assertTrue(inherited.verify)
        self.assertTrue(inherited.allow_insecure_credentials)
        self.assertFalse(literal.verify)
        self.assertFalse(literal.allow_insecure_credentials)

    def test_api_default_ssl_reads_env_at_run_time_unless_modified(self):
        from pywrkr.api import _build_config

        source = pywrkr.Config(url="https://example.com")
        with patch.dict(os.environ, {"PYWRKR_SSL_VERIFY": "1"}, clear=True):
            for config in (source, dataclasses.replace(source), copy.deepcopy(source)):
                self.assertTrue(_build_config(config, {}).ssl_config.verify)
            self.assertFalse(source.ssl_config.verify)
            source.ssl_config.allow_insecure_credentials = True
            self.assertTrue(_build_config(source, {}).ssl_config.allow_insecure_credentials)

    async def test_api_num_requests_without_duration_sets_duration_none(self):
        from pywrkr.api import _build_config

        config = _build_config("http://example.com", {"num_requests": 100})
        self.assertEqual(config.num_requests, 100)
        self.assertIsNone(config.duration)

    async def test_api_num_requests_with_explicit_duration_keeps_both(self):
        from pywrkr.api import _build_config

        config = _build_config("http://example.com", {"num_requests": 100, "duration": 30})
        self.assertEqual(config.num_requests, 100)
        self.assertEqual(config.duration, 30)

    async def test_api_none_num_requests_keeps_default_duration(self):
        from pywrkr.api import _build_config

        config = _build_config("http://example.com", {"num_requests": None})
        self.assertIsNone(config.num_requests)
        self.assertEqual(config.duration, 10.0)

    async def test_api_prebuilt_config_keeps_duration_default(self):
        from pywrkr.api import _build_config

        source = pywrkr.Config(url="http://example.com", num_requests=100)
        config = _build_config(source, {})
        self.assertEqual(config.num_requests, 100)
        self.assertEqual(config.duration, 10.0)
        self.assertEqual(source.duration, 10.0)

    async def test_api_explicit_none_duration_is_preserved(self):
        from pywrkr.api import _build_config

        config = _build_config("http://example.com", {"num_requests": 100, "duration": None})
        self.assertEqual(config.num_requests, 100)
        self.assertIsNone(config.duration)

    async def test_url_keyword_says_where_the_url_goes(self):
        """It used to reach the dataclass and raise 'multiple values for url'."""
        with self.assertRaises(TypeError) as ctx:
            await pywrkr.arun("http://example.com", url="http://elsewhere/")
        self.assertIn("first argument", str(ctx.exception))

    async def test_rejects_keywords_alongside_a_config(self):
        config = pywrkr.Config(url="http://example.com")
        with self.assertRaises(TypeError) as ctx:
            await pywrkr.arun(config, connections=5)
        self.assertIn("takes no other keyword arguments", str(ctx.exception))

    async def test_threshold_strings_are_parsed(self):
        from pywrkr.api import _build_config

        config = _build_config("http://example.com", {"thresholds": ["p95 < 300ms"]})
        self.assertEqual(len(config.thresholds), 1)
        self.assertEqual(config.thresholds[0].metric, "p95")

    async def test_threshold_objects_pass_through(self):
        from pywrkr.api import _build_config

        parsed = pywrkr.parse_threshold("rps > 10")
        config = _build_config("http://example.com", {"thresholds": [parsed]})
        self.assertIs(config.thresholds[0], parsed)

    async def test_a_bad_threshold_expression_raises(self):
        with self.assertRaises(ValueError):
            await pywrkr.arun("http://example.com", thresholds=["nonsense"])

    async def test_library_mode_is_quiet_by_construction(self):
        from pywrkr.api import _build_config

        self.assertTrue(_build_config("http://example.com", {})._quiet)

    async def test_the_caller_s_config_is_not_mutated(self):
        from pywrkr.api import _build_config

        config = pywrkr.Config(url="http://example.com")
        _build_config(config, {})
        self.assertFalse(getattr(config, "_quiet", False))


class TestRunFromEventLoop(unittest.TestCase):
    def test_run_refuses_a_running_loop(self):
        async def inner():
            with self.assertRaises(RuntimeError) as ctx:
                pywrkr.run("http://example.com", duration=1)
            return str(ctx.exception)

        message = asyncio.run(inner())
        self.assertIn("running event loop", message)
        self.assertIn("arun", message)


# ---------------------------------------------------------------------------
# Against a real server
# ---------------------------------------------------------------------------


class TestApiIntegration(AioHTTPTestCase):
    async def get_application(self):
        app = web.Application()
        app.router.add_get("/", self._ok)
        app.router.add_get("/next", self._ok)
        return app

    async def _ok(self, request):
        return web.json_response({"ok": True})

    def _url(self):
        return f"http://127.0.0.1:{self.server.port}/"

    async def test_arun_returns_a_populated_result(self):
        result = await pywrkr.arun(self._url(), connections=4, duration=1, threads=1)
        self.assertIsInstance(result, Result)
        self.assertGreater(result.total_requests, 0)
        self.assertEqual(result.total_errors, 0)
        self.assertGreater(result.requests_per_sec, 0)
        self.assertGreater(result.percentiles.p95, 0)
        self.assertEqual(result.status_codes, {200: result.total_requests})
        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)

    async def test_arun_writes_nothing_to_stdout(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            await pywrkr.arun(self._url(), connections=2, duration=1, threads=1)
        self.assertEqual(buf.getvalue(), "")

    async def test_arun_leaves_signal_handlers_alone(self):
        watched = (signal.SIGINT, signal.SIGTERM)
        before = {s: signal.getsignal(s) for s in watched}
        await pywrkr.arun(self._url(), connections=2, duration=1, threads=1)
        self.assertEqual({s: signal.getsignal(s) for s in watched}, before)

    async def test_arun_never_exits(self):
        # A breached threshold is a verdict on the result, not sys.exit.
        result = await pywrkr.arun(
            self._url(), connections=2, duration=1, threads=1, thresholds=["p95 < 1us"]
        )
        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, EXIT_THRESHOLD_BREACH)
        self.assertEqual(len(result.thresholds), 1)
        verdict = result.thresholds[0]
        self.assertEqual(verdict.expression, "p95 < 1us")
        self.assertEqual(verdict.metric, "p95")
        self.assertGreater(verdict.actual, 0)

    async def test_thresholds_that_pass(self):
        result = await pywrkr.arun(
            self._url(),
            connections=2,
            duration=1,
            threads=1,
            thresholds=["p95 < 10s", "error_rate < 1%"],
        )
        self.assertTrue(result.passed)
        self.assertEqual([v.passed for v in result.thresholds], [True, True])

    async def test_on_tick_receives_live_stats(self):
        ticks = []
        await pywrkr.arun(self._url(), connections=2, duration=2, threads=1, on_tick=ticks.append)
        self.assertGreater(len(ticks), 0)
        first = ticks[0]
        self.assertIsInstance(first, pywrkr.LiveStats)
        self.assertGreater(first.total_requests, 0)
        self.assertGreater(first.requests_per_sec, 0)
        self.assertGreater(first.elapsed, 0)

    async def test_a_raising_on_tick_does_not_kill_the_run(self):
        def boom(_stats):
            raise ValueError("callback exploded")

        with self.assertLogs("pywrkr.workers", level="ERROR"):
            result = await pywrkr.arun(
                self._url(), connections=2, duration=2, threads=1, on_tick=boom
            )
        self.assertGreater(result.total_requests, 0)

    async def test_accepts_a_prebuilt_config(self):
        config = pywrkr.Config(url=self._url(), connections=3, duration=1, threads=1)
        result = await pywrkr.arun(config)
        self.assertGreater(result.total_requests, 0)

    async def test_user_simulation_mode(self):
        result = await pywrkr.arun(self._url(), users=3, duration=1, think_time=0.0, ramp_up=0.0)
        self.assertGreater(result.total_requests, 3)

    async def test_scenario_mode_reports_steps(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "flow.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "name": "flow",
                    "steps": [
                        {"name": "one", "path": "/", "assert_status": 200},
                        {"name": "two", "path": "/next", "assert_status": 200},
                    ],
                },
                handle,
            )
        config = pywrkr.Config(
            url=self._url(),
            users=2,
            duration=1,
            think_time=0.0,
            ramp_up=0.0,
            scenario=pywrkr.load_scenario(path),
        )
        result = await pywrkr.arun(config)
        self.assertEqual(set(result.steps), {"one", "two"})
        self.assertEqual(result.total_errors, 0)

    async def test_result_dict_matches_the_cli_json_schema(self):
        """The golden check: one schema, two front-ends.

        The API result and the CLI's --json file must have the same shape for
        the same kind of run, or consumers cannot move between them.
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        json_path = os.path.join(tmp.name, "cli.json")

        cli_config = pywrkr.Config(
            url=self._url(), connections=3, duration=1, threads=1, json_output=json_path
        )
        with patch("sys.stdout", new_callable=io.StringIO):
            await pywrkr.run_benchmark(cli_config)
        with open(json_path, encoding="utf-8") as handle:
            cli_data = json.load(handle)

        api_data = (await pywrkr.arun(self._url(), connections=3, duration=1, threads=1)).to_dict()

        self.assertEqual(sorted(cli_data), sorted(api_data))
        # Fixed-shape blocks must match exactly.
        for key in ("latency", "config"):
            self.assertEqual(sorted(cli_data[key]), sorted(api_data[key]), key)
        self.assertEqual(cli_data["schema_version"], api_data["schema_version"])
        self.assertEqual(cli_data["config"], api_data["config"])

        # Percentiles are compared by vocabulary, not by key set: the tail
        # percentiles only appear once a run has enough samples to resolve them
        # (p99.9 needs 1000), so two independently measured runs can honestly
        # differ there. Asserting equality made this test flaky.
        for data in (cli_data, api_data):
            self.assertTrue(all(re.fullmatch(r"p\d+(\.\d+)?", k) for k in data["percentiles"]))
            for core in ("p50", "p95", "p99"):
                self.assertIn(core, data["percentiles"])

    async def test_result_json_is_loadable_by_the_compare_machinery(self):
        # A Result written to disk must work as a `pywrkr compare` baseline.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "baseline.json")
        result = await pywrkr.arun(self._url(), connections=2, duration=1, threads=1)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(result.to_json())

        loaded = pywrkr.load_results(path)
        report = pywrkr.compare_results(
            loaded, result.to_dict(), [pywrkr.parse_fail_on("p95 > +1%")]
        )
        self.assertEqual(report.config_warnings, [])
        self.assertFalse(report.regressed)


def _crash_first_request():
    """Patch the worker's request function so the first call raises, the rest work."""
    from pywrkr.workers import _execute_request as real

    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return await real(*args, **kwargs)

    return patch("pywrkr.workers._execute_request", flaky)


async def _ok_response(request):
    return web.Response(text="ok")


class TestCrashedWorkers(AioHTTPTestCase):
    """A crashed connection or virtual user is reported, not silently dropped (#433)."""

    async def get_application(self):
        app = web.Application()
        app.router.add_get("/", _ok_response)
        return app

    def _url(self):
        return f"http://127.0.0.1:{self.server.port}/"

    async def test_a_crashed_connection_fails_the_run(self):
        with _crash_first_request():
            result = await pywrkr.arun(self._url(), connections=4, num_requests=200, threads=1)
        self.assertEqual(result.crashed_workers, 1)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.total_errors, 0)
        self.assertTrue(result.passed)
        self.assertEqual(result.to_dict()["crashed_workers"], 1)

    async def test_a_crashed_virtual_user_fails_the_run(self):
        with _crash_first_request():
            result = await pywrkr.arun(self._url(), users=4, duration=1, threads=1)
        self.assertEqual(result.crashed_workers, 1)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.total_errors, 0)

    async def test_a_breached_threshold_still_wins(self):
        with _crash_first_request():
            result = await pywrkr.arun(
                self._url(),
                connections=4,
                num_requests=200,
                threads=1,
                thresholds=["p95 < 0.001ms"],
            )
        self.assertEqual(result.exit_code, EXIT_THRESHOLD_BREACH)
        # The code alone passes without the fix; the count must still be there.
        self.assertEqual(result.crashed_workers, 1)

    async def test_a_clean_run_reports_zero(self):
        result = await pywrkr.arun(self._url(), connections=2, num_requests=20, threads=1)
        self.assertEqual(result.to_dict()["crashed_workers"], 0)
        self.assertEqual(result.crashed_workers, 0)
        self.assertEqual(result.exit_code, 0)


class TestCrashedWorkersBuildResult(unittest.TestCase):
    def test_a_crash_outranks_a_failed_export(self):
        stats = pywrkr.WorkerStats()
        stats.total_requests = 10
        stats.crashed_workers = 1
        config = pywrkr.BenchmarkConfig(url="http://127.0.0.1:9/")
        export_errors = [{"exporter": "otel", "endpoint": "http://x", "error": "refused"}]
        result = build_result(stats, config, 1.0, export_errors=export_errors)
        self.assertEqual(result.exit_code, 1)
        # Without the crash the same export failure is code 4.
        stats.crashed_workers = 0
        again = build_result(stats, config, 1.0, export_errors=export_errors)
        self.assertEqual(again.exit_code, 4)


class TestSyncRun(AioHTTPTestCase):
    async def get_application(self):
        app = web.Application()
        app.router.add_get("/", _ok_response)
        return app

    async def test_run_spins_its_own_loop(self):
        # run() refuses to be called from a running loop, so it goes to a worker
        # thread; the test's own loop stays free to serve the requests. (When the
        # loop was blocked on join() the server never answered, and the test only
        # passed on the timed-out requests that --duration now cancels instead.)
        url = f"http://127.0.0.1:{self.server.port}/"

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = await asyncio.to_thread(_run_in_thread, url)
        self.assertGreater(result.total_requests, 0)
        self.assertEqual(buf.getvalue(), "")


def _run_in_thread(url):
    """Call pywrkr.run() off the test's event loop and return its Result."""
    import threading

    box = {}

    def target():
        box["result"] = pywrkr.run(url, connections=2, duration=1, threads=1)

    thread = threading.Thread(target=target)
    thread.start()
    thread.join(timeout=30)
    return box["result"]


class TestCaBundlePreflight(AioHTTPTestCase):
    """A bad CA bundle is refused before the run, not found mid-run (#422)."""

    async def get_application(self):
        self.hits = 0

        async def count(request):
            self.hits += 1
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", count)
        return app

    def _url(self):
        return f"http://127.0.0.1:{self.server.port}/"

    def _bad(self, verify=True):
        cfg = SSLConfig(ca_bundle="/nope.pem")
        cfg.verify = verify  # a bundle implies verify (#491); set it back for the unused case
        return cfg

    def _runners(self):
        return (
            patch("pywrkr.api.run_benchmark", new_callable=AsyncMock),
            patch("pywrkr.api.run_user_simulation", new_callable=AsyncMock),
        )

    async def _assert_refused(self, target, **kwargs):
        bench, users = self._runners()
        with bench as mock_bench, users as mock_users:
            with self.assertRaisesRegex(CABundleError, r"ca_bundle /nope\.pem: no such file"):
                await pywrkr.arun(target, **kwargs)
        mock_bench.assert_not_awaited()
        mock_users.assert_not_awaited()

    async def test_https_target_raises_before_the_run(self):
        await self._assert_refused("https://127.0.0.1:1/", ssl_config=self._bad(), duration=1)

    async def test_https_target_with_http2_raises_cabundle_error(self):
        await self._assert_refused(
            "https://127.0.0.1:1/", ssl_config=self._bad(), http2=True, duration=1
        )

    async def test_wss_step_under_http_target_raises_and_sends_nothing(self):
        steps = [
            ScenarioStep(path="/"),
            ScenarioStep(path="wss://127.0.0.1:1/", ws="wss://127.0.0.1:1/"),
        ]
        await self._assert_refused(
            self._url(), ssl_config=self._bad(), scenario=Scenario(steps=steps), users=1
        )
        config = pywrkr.Config(
            url=self._url(), ssl_config=self._bad(), scenario=Scenario(steps=steps)
        )
        await self._assert_refused(config)
        self.assertEqual(self.hits, 0)

    async def test_bad_bundle_is_ignored_when_unused(self):
        result = await pywrkr.arun(
            self._url(), ssl_config=self._bad(), connections=1, duration=1, threads=1
        )
        self.assertGreater(result.total_requests, 0)
        self.assertEqual(result.total_errors, 0)
        bench, users = self._runners()
        with bench as mock_bench, users:
            mock_bench.return_value = None
            with contextlib.suppress(Exception):
                await pywrkr.arun(
                    "https://127.0.0.1:1/", ssl_config=self._bad(verify=False), duration=1
                )
        mock_bench.assert_awaited()


if __name__ == "__main__":
    unittest.main()
