"""Tests for distributed.py: serialization, protocol, and stats merging."""

import asyncio
import contextlib
import io
import json
import os
import socket
import struct
import tempfile
import unittest
from io import StringIO
from unittest.mock import patch

from pywrkr import distributed as _dist
from pywrkr.config import (
    LATENCY_PHASES,
    BenchmarkConfig,
    Interrupt,
    LatencyBreakdown,
    Scenario,
    ScenarioStep,
    SSLConfig,
    Threshold,
    WorkerStats,
    merge_stats,
)
from pywrkr.distributed import (
    _auth_mac,
    _deserialize_config,
    _deserialize_stats,
    _recv_msg,
    _send_flushed,
    _send_msg,
    _serialize_config,
    _serialize_stats,
    merge_worker_stats,
    run_master,
    run_worker_node,
)
from pywrkr.reporting import build_results_dict, print_results
from tests.helpers import _result_msg, free_port


class TestConfigSerialization(unittest.TestCase):
    """Test config serialization roundtrip with various field combinations."""

    def test_minimal_config_roundtrip(self):
        config = BenchmarkConfig(url="http://localhost:8080/api")
        data = _serialize_config(config)
        restored = _deserialize_config(data)
        self.assertEqual(restored.url, config.url)
        self.assertEqual(restored.connections, config.connections)
        self.assertEqual(restored.method, config.method)

    def test_deserialize_config_rejects_bad_types_and_unbounded_run(self):
        base = {"url": "http://localhost/", "duration": 1}
        for bad in (
            {"duration": None, "num_requests": None},
            {"duration": None, "scenario": {"steps": [{"path": "/"}]}},
            {"duration": 0},
            {"duration": -1},
            {"duration": True},
            {"duration": float("inf")},
            {"duration": "1"},
            {"num_requests": False},
            {"num_requests": -1},
            {"num_requests": 0.5},
            {"connections": 0},
            {"threads": 1.5},
            {"users": "5"},
            {"users": 0},
            {"timeout_sec": None},
            {"rate": False},
            {"rate": 0},
            {"body": "!!!!"},
            {"rate_ramp": []},
            {"rate_shard": [0, 10**400]},
            {"fail_on_rate": 101},
            {"ramp_up": -1},
            {"think_time": float("nan")},
            {"think_time_jitter": 1.5},
            {"export_interval": "5"},
            {"keepalive": 1},
            {"read_body": "false"},
            {"verbosity": 5},
            {"max_response_bytes": True},
            {"url": 123},
            {"method": ["GET"]},
            {"method": "two words"},
            {"basic_auth": 1},
            {"headers": "not-a-dict"},
            {"headers": {"Authorization": ["private-value"]}},
            {"headers": {1: "private-value"}},
            {"cookies": {"session": "private-value"}},
            {"cookies": ["session=abc", 1]},
            {"tags": {"env": 42}},
            {"thresholds": {}},
            {"thresholds": [1]},
            {"thresholds": [{"metric": "rps", "operator": "?", "value": 1, "raw_expr": "?"}]},
            {"thresholds": [{"metric": "???", "operator": ">", "value": 1, "raw_expr": "?"}]},
            {"fail_on": "private-value"},
            {"compare_format": "private-value"},
            {"html_report": False},
            {"ssl_config": []},
            {"traffic_profile": {"kind": "unknown", "spec": "sine"}},
            {"scenario": []},
            {"scenario": {"session": "unknown"}},
            {"scenario": {"on_template_error": "unknown"}},
            {"scenario": {"on_extract_failure": "unknown"}},
            {"scenario": {"steps": [{"path": "/", "headers": []}]}},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises((ValueError, TypeError)) as caught:
                    _deserialize_config({**base, **bad})
                self.assertNotIn("private-value", str(caught.exception))

    def test_wire_feeder_strategy_is_checked_and_defaults_to_loop(self):
        feeder = {"rows": [{"id": "1"}]}
        scenario = {"steps": [{"path": "/"}], "data": {"accounts": feeder}}
        wire = {"url": "http://localhost/", "duration": 1, "scenario": scenario}
        self.assertEqual(_deserialize_config(wire).scenario.data["accounts"].strategy, "loop")
        for strategy in ("private-value", None, []):
            with self.subTest(strategy=strategy):
                feeder["strategy"] = strategy
                with self.assertRaisesRegex(ValueError, "strategy") as error:
                    _deserialize_config(wire)
                self.assertNotIn("private-value", str(error.exception))

    def test_wire_feeder_rows_must_be_string_maps_but_a_shard_can_be_empty(self):
        feeder = {"strategy": "unique", "rows": [{"id": "1"}]}
        scenario = {"steps": [{"path": "/${accounts.id}"}], "data": {"accounts": feeder}}
        wire = {"url": "http://localhost/", "duration": 1, "scenario": scenario}
        empty = _deserialize_config(_dist._shard_config_feeders(wire, 1, 2))
        self.assertEqual(empty.scenario.data["accounts"].rows, ())
        _dist.check_worker_target(empty)
        for rows in (None, {}, [42], [{"id": "1"}, {"id": 2}], [{"id": ["private-value"]}]):
            with self.subTest(rows=rows):
                feeder["rows"] = rows
                with self.assertRaisesRegex(ValueError, "rows") as error:
                    _deserialize_config(wire)
                self.assertNotIn("private-value", str(error.exception))

    def test_wire_users_cannot_override_a_request_count(self):
        for count, duration in ((0, None), (1, None), (5, 10)):
            with (
                self.subTest(count=count, duration=duration),
                self.assertRaisesRegex(ValueError, "users.*num_requests"),
            ):
                _deserialize_config(
                    {
                        "url": "http://localhost/",
                        "users": 1,
                        "num_requests": count,
                        "duration": duration,
                    }
                )

    def test_wire_hold_requires_a_nonnegative_number_or_null(self):
        url = "ws://localhost/chat"
        step = {"path": url, "ws": url}
        wire = {"url": "http://localhost/", "duration": 1, "scenario": {"steps": [step]}}
        for hold, expected in ((None, 0.0), (0, 0.0), (0.5, 0.5)):
            step["hold"] = hold
            self.assertEqual(_deserialize_config(wire).scenario.steps[0].hold, expected)
        for hold in ("bad", False, [], -1, float("inf")):
            with self.subTest(hold=hold), self.assertRaisesRegex(ValueError, "hold"):
                step["hold"] = hold
                _deserialize_config(wire)

    def test_wire_defaults_count_only_and_zero_work_shards(self):
        url = "http://localhost/"
        with self.assertRaises((ValueError, TypeError)):
            _deserialize_config({"url": url})
        users = _deserialize_config({"url": url, "users": 2})
        self.assertIsNone(users.duration)  # run_user_simulation supplies its default.
        self.assertEqual(users.cookies, [])
        self.assertEqual(users.compare_format, "table")
        config = BenchmarkConfig(
            url=url,
            duration=None,
            num_requests=1,
            method="PROPFIND",
            headers={"X-Env": "dev"},
            cookies=["session=abc", "a=b; c=d"],
            compare_format="markdown",
            scenario=Scenario(steps=[ScenarioStep(path="/")]),
        )
        wire = json.loads(json.dumps(_serialize_config(config)))
        for index, count in enumerate((1, 0)):
            restored = _deserialize_config(_dist._shard_config_load(wire, index, 2))
            self.assertEqual(restored.num_requests, count)
            self.assertEqual(restored.cookies, ["session=abc", "a=b; c=d"])
            self.assertEqual(restored.method, "PROPFIND")
            self.assertEqual(restored.compare_format, "markdown")

    def test_serialize_config_omits_exporter_endpoints(self):
        otel = "https://user:otel-password@otel.example.invalid/v1/metrics"
        prom = "https://user:prom-password@prom.example.invalid/api/v1/write"
        config = BenchmarkConfig(
            url="http://localhost/",
            otel_endpoint=otel,
            prom_remote_write=prom,
            export_interval=2.5,
        )

        data = _serialize_config(config)

        self.assertNotIn("otel_endpoint", data)
        self.assertNotIn("prom_remote_write", data)
        self.assertEqual(data["export_interval"], 2.5)
        self.assertEqual(config.otel_endpoint, otel)
        self.assertEqual(config.prom_remote_write, prom)

    def test_response_limit_roundtrip_and_older_master(self):
        config = BenchmarkConfig(url="http://localhost/", max_response_bytes=1234)
        data = _serialize_config(config)
        self.assertEqual(_deserialize_config(data).max_response_bytes, 1234)
        del data["max_response_bytes"]
        self.assertEqual(_deserialize_config(data).max_response_bytes, 16 * 1024 * 1024)

    def test_config_with_body(self):
        config = BenchmarkConfig(url="http://localhost/", body=b'{"key": "value"}', method="POST")
        data = _serialize_config(config)
        restored = _deserialize_config(data)
        self.assertEqual(restored.body, config.body)
        self.assertEqual(restored.method, "POST")

    def test_config_with_ssl(self):
        ssl_cfg = SSLConfig(verify=True, ca_bundle="/path/to/ca.pem")
        config = BenchmarkConfig(url="https://example.com/", ssl_config=ssl_cfg)
        data = _serialize_config(config)
        restored = _deserialize_config(data)
        self.assertTrue(restored.ssl_config.verify)
        self.assertEqual(restored.ssl_config.ca_bundle, "/path/to/ca.pem")

    def test_config_with_thresholds(self):
        thresholds = [
            Threshold(metric="p95", operator="<", value=0.3, raw_expr="p95 < 300ms"),
            Threshold(metric="error_rate", operator="<", value=5.0, raw_expr="error_rate < 5%"),
        ]
        config = BenchmarkConfig(url="http://localhost/", thresholds=thresholds)
        data = _serialize_config(config)
        restored = _deserialize_config(data)
        self.assertEqual(len(restored.thresholds), 2)
        self.assertEqual(restored.thresholds[0].metric, "p95")
        self.assertAlmostEqual(restored.thresholds[0].value, 0.3)

    def test_config_with_scenario(self):
        scenario = Scenario(
            name="Login Flow",
            think_time=1.0,
            steps=[
                ScenarioStep(path="/login", method="POST", body={"user": "test"}),
                ScenarioStep(path="/dashboard", method="GET"),
            ],
        )
        config = BenchmarkConfig(url="http://localhost/", scenario=scenario)
        data = _serialize_config(config)
        restored = _deserialize_config(data)
        self.assertIsNotNone(restored.scenario)
        self.assertEqual(restored.scenario.name, "Login Flow")
        self.assertEqual(len(restored.scenario.steps), 2)
        self.assertEqual(restored.scenario.steps[0].path, "/login")

    def test_config_with_tags(self):
        config = BenchmarkConfig(
            url="http://localhost/",
            tags={"env": "staging", "region": "us-east"},
        )
        data = _serialize_config(config)
        restored = _deserialize_config(data)
        self.assertEqual(restored.tags["env"], "staging")

    def test_config_with_rate_limiting(self):
        config = BenchmarkConfig(
            url="http://localhost/",
            rate=1000.0,
            rate_ramp=5000.0,
            duration=60.0,
        )
        data = _serialize_config(config)
        restored = _deserialize_config(data)
        self.assertAlmostEqual(restored.rate, 1000.0)
        self.assertAlmostEqual(restored.rate_ramp, 5000.0)

    def test_config_with_user_simulation(self):
        config = BenchmarkConfig(
            url="http://localhost/",
            users=50,
            ramp_up=10.0,
            think_time=2.0,
            think_time_jitter=0.3,
        )
        data = _serialize_config(config)
        restored = _deserialize_config(data)
        self.assertEqual(restored.users, 50)
        self.assertAlmostEqual(restored.ramp_up, 10.0)
        self.assertAlmostEqual(restored.think_time, 2.0)

    def test_config_output_fields(self):
        config = BenchmarkConfig(
            url="http://localhost/",
            csv_output="results.csv",
            json_output="results.json",
            html_output=True,
            html_report="report.html",
            live_dashboard=True,
        )
        data = _serialize_config(config)
        restored = _deserialize_config(data)
        self.assertEqual(restored.csv_output, "results.csv")
        self.assertEqual(restored.json_output, "results.json")
        self.assertTrue(restored.html_output)
        self.assertEqual(restored.html_report, "report.html")
        self.assertTrue(restored.live_dashboard)


class TestLoadSharding(unittest.TestCase):
    """The arithmetic behind splitting -n and --rate across nodes."""

    def _base(self):
        return {
            "num_requests": 1000,
            "rate": 100.0,
            "rate_ramp": 200.0,
            "connections": 10,
            "duration": 30,
        }

    def test_num_requests_shards_sum_to_the_cluster_total(self):
        from pywrkr.distributed import _shard_config_load

        for count in (2, 3, 4, 7):
            with self.subTest(workers=count):
                shards = [_shard_config_load(self._base(), i, count) for i in range(count)]
                self.assertEqual(sum(s["num_requests"] for s in shards), 1000)
                # No node does more than one request more than any other.
                counts = [s["num_requests"] for s in shards]
                self.assertLessEqual(max(counts) - min(counts), 1)

    def test_rate_is_divided_so_the_cluster_hits_the_target(self):
        from pywrkr.distributed import _shard_config_load

        shards = [_shard_config_load(self._base(), i, 4) for i in range(4)]
        self.assertAlmostEqual(sum(s["rate"] for s in shards), 100.0, places=6)
        self.assertAlmostEqual(sum(s["rate_ramp"] for s in shards), 200.0, places=6)

    def test_connections_and_duration_are_per_node(self):
        from pywrkr.distributed import _shard_config_load

        shard = _shard_config_load(self._base(), 0, 4)
        self.assertEqual(shard["connections"], 10)
        self.assertEqual(shard["duration"], 30)

    def test_more_workers_than_requests_gives_the_surplus_nothing(self):
        from pywrkr.distributed import _shard_config_load

        shards = [_shard_config_load({"num_requests": 2}, i, 3)["num_requests"] for i in range(3)]
        self.assertEqual(sorted(shards), [0, 1, 1])

    def test_a_single_worker_is_left_alone(self):
        from pywrkr.distributed import _shard_config_load

        base = self._base()
        self.assertIs(_shard_config_load(base, 0, 1), base)

    def test_a_duration_run_has_nothing_to_shard(self):
        from pywrkr.distributed import _shard_config_load

        shard = _shard_config_load({"duration": 30, "num_requests": None, "rate": None}, 0, 3)
        self.assertIsNone(shard["num_requests"])
        self.assertIsNone(shard["rate"])


class TestMalformedStats(unittest.TestCase):
    """Every rejection names the field, because it is logged per worker."""

    def test_each_malformed_shape_is_a_named_value_error(self):
        cases = {
            "status_codes key": {"status_codes": {"abc": 1}},
            "status_codes must be an object": {"status_codes": [1, 2]},
            "latencies must be an array": {"latencies": "nope"},
            "total_requests must be a number": {"total_requests": "lots"},
            "rps_timeline entry must be an array": {"rps_timeline": [5]},
            "breakdowns entry must be an object": {"breakdowns": ["x"]},
            "expected an object": ["not", "a", "dict"],
        }
        for expected, payload in cases.items():
            with self.subTest(expected=expected):
                with self.assertRaises(ValueError) as ctx:
                    _deserialize_stats(payload)
                self.assertIn(expected, str(ctx.exception))

    def test_a_valid_payload_still_round_trips(self):
        stats = WorkerStats()
        stats.total_requests = 42
        stats.status_codes[200] = 42
        stats.latencies.extend([0.01, 0.02])
        stats.rps_timeline = [(0.0, 20), (1.0, 22)]
        restored = _deserialize_stats(_serialize_stats(stats))
        self.assertEqual(restored.total_requests, 42)
        self.assertEqual(restored.status_codes[200], 42)
        self.assertEqual(list(restored.latencies), [0.01, 0.02])
        self.assertEqual(restored.rps_timeline, [(0.0, 20), (1.0, 22)])


class TestWorkerStatsBounds(unittest.TestCase):
    """Check collection sizes before copying or converting worker-supplied entries."""

    def test_timeline_and_breakdowns_accept_the_limit_and_reject_one_more(self):
        with (
            patch.object(_dist, "MAX_TIMELINE_ENTRIES", 2),
            patch.object(_dist, "DEFAULT_RESERVOIR_SIZE", 2),
        ):
            stats = WorkerStats(rps_timeline=[(0.0, 1), (1.0, 2)])
            stats.breakdowns.extend([LatencyBreakdown(), LatencyBreakdown()])
            data = json.loads(json.dumps(_serialize_stats(stats)))
            back = _deserialize_stats(data)
            self.assertEqual(back.rps_timeline, stats.rps_timeline)
            self.assertEqual(len(back.breakdowns), 2)
            for field in ("rps_timeline", "breakdowns"):
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                    _deserialize_stats({field: [*data[field], data[field][0]]})

    def test_oversized_arrays_are_rejected_before_iteration_or_copying(self):
        class Unreadable(list):
            def __len__(self):
                return 100_001

            def __iter__(self):
                raise AssertionError("read entries before checking the size")

        for field in ("rps_timeline", "breakdowns", "declared_lengths"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                _deserialize_stats({field: Unreadable()})

    def test_versions_and_breakdown_phases_are_bounded(self):
        versions = dict.fromkeys(("1.1", "2", "3", "unknown"), 1)
        self.assertEqual(_deserialize_stats({"http_versions": versions}).http_versions, versions)
        with self.assertRaisesRegex(ValueError, "http_versions"):
            _deserialize_stats({"http_versions": {**versions, "extra": 1}})
        with self.assertRaisesRegex(ValueError, "breakdowns.available"):
            _deserialize_stats({"breakdowns": [{"available": [*LATENCY_PHASES, "dns"]}]})
        with self.assertRaisesRegex(ValueError, "breakdowns_running.min has"):
            _deserialize_stats(
                {
                    "breakdowns_running": {
                        "min": dict.fromkeys((*LATENCY_PHASES, "extra"), 1),
                        "new_connections": 0,
                    }
                }
            )

    def test_all_step_maps_are_bounded_even_without_matching_samples(self):
        for field in (
            "step_latencies",
            "step_latencies_running",
            "step_latencies_total_seen",
            "step_errors",
            "step_requests",
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field + " has"):
                _deserialize_stats({field: dict.fromkeys(map(str, range(502)), 1)})

    def test_step_maps_share_the_name_limit_including_the_overflow_row(self):
        stats = WorkerStats()
        for i in range(501):
            stats.step_requests[stats.step_key(str(i))] += 1
        data = _serialize_stats(stats)
        self.assertEqual(_deserialize_stats(data).step_requests["[other steps]"], 1)
        with self.assertRaisesRegex(ValueError, "step_"):
            _deserialize_stats({**data, "step_errors": {"another": 1}})

    def test_merged_steps_share_capacity_but_older_workers_sent_every_sample(self):
        with (
            patch("pywrkr.config.STEP_SAMPLE_BUDGET", 8),
            patch("pywrkr.config.STEP_RESERVOIR_SIZE", 2),
        ):
            stats = WorkerStats()
            stats.step_latencies["a"].extend([0.1] * 2)
            stats.step_latencies["b"].extend([0.2] * 2)
            data = _serialize_stats(merge_stats([stats, stats]))
            self.assertEqual(len(_deserialize_stats(data).step_latencies["a"]), 4)
            data["step_latencies"]["a"] = [0.1] * 5
            data["step_latencies_total_seen"]["a"] = 5
            with self.assertRaisesRegex(ValueError, "step_latencies"):
                _deserialize_stats(data)
            old = _deserialize_stats({"step_latencies": data["step_latencies"]})
            self.assertEqual(old.step_requests, {"a": 5, "b": 4})

    def test_legacy_step_totals_include_extremes_outside_the_reservoir(self):
        # Keep the first two values under either sampling algorithm.
        with (
            patch.object(_dist, "DEFAULT_RESERVOIR_SIZE", 2),
            patch("random.sample", side_effect=lambda values, n: values[:n]),
            patch("random.random", return_value=0.99),
        ):
            stats = _deserialize_stats({"step_latencies": {"home": [2.0, 2.0, 1.0, 5.0]}})
        samples = stats.step_latencies["home"]
        self.assertEqual(list(samples), [2.0, 2.0])
        self.assertEqual(samples.total_seen, 4)
        self.assertEqual(samples.totals(), (1.0, 5.0, 10.0, 34.0))

    def test_legacy_step_samples_are_bounded_in_total_before_conversion(self):
        with patch.object(_dist, "_MAX_STEP_SAMPLES", 5):
            samples = {"a": [0.1] * 3, "b": [0.2] * 2}
            self.assertEqual(_deserialize_stats({"step_latencies": samples}).step_requests["a"], 3)
            samples["a"][0] = "bad"
            with self.assertRaisesRegex(ValueError, "step_latencies.*number"):
                _deserialize_stats({"step_latencies": samples})
            samples["b"].append(0.2)
            with self.assertRaisesRegex(ValueError, "step_latencies has"):
                _deserialize_stats({"step_latencies": samples})

    def test_declared_lengths_cannot_exceed_the_configured_target_count(self):
        data = {"declared_lengths": [["GET", "/a", []], ["GET", "/b", [[5, 1]]]]}
        back = _deserialize_stats(data, max_length_targets=2)
        self.assertEqual(back.declared_lengths["GET", "/b"].counts, {5: 1})
        with self.assertRaisesRegex(ValueError, "declared_lengths has"):
            _deserialize_stats(data, max_length_targets=1)


class TestTrafficProfileSerialization(unittest.TestCase):
    """A shaped run must stay shaped on the workers.

    _serialize_config had no traffic_profile key at all, so every worker
    deserialized None and ran a flat --rate while the master's report was
    labelled as a sine/step/spike run that never happened.
    """

    def test_traffic_profile_round_trips_to_worker(self):
        from pywrkr.traffic_profiles import parse_traffic_profile

        for spec in ("sine", "sine:cycles=4,min=0.2", "step:100,500,1000", "spike"):
            with self.subTest(spec=spec):
                profile = parse_traffic_profile(spec)
                config = BenchmarkConfig(
                    url="http://h/", rate=10, duration=5, traffic_profile=profile
                )
                data = _serialize_config(config)
                self.assertIn("traffic_profile", data)
                restored = _deserialize_config(data).traffic_profile
                self.assertIsNotNone(restored)
                self.assertEqual(restored.describe(), profile.describe())
                # The shape itself, not just the label.
                for elapsed in (0.0, 1.0, 2.5, 5.0):
                    self.assertAlmostEqual(
                        restored.rate_at(elapsed, 5.0, 10.0),
                        profile.rate_at(elapsed, 5.0, 10.0),
                        places=6,
                    )

    def test_csv_profile_travels_without_the_file(self):
        """The worker has the master's path but not the master's filesystem."""
        import os
        import tempfile

        from pywrkr.traffic_profiles import parse_traffic_profile

        handle = tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="")
        handle.write("time,multiplier\n0,0.5\n10,2.0\n")
        handle.close()
        try:
            profile = parse_traffic_profile(f"csv:{handle.name}")
            config = BenchmarkConfig(url="http://h/", rate=10, duration=10, traffic_profile=profile)
            data = _serialize_config(config)
        finally:
            os.unlink(handle.name)

        restored = _deserialize_config(data).traffic_profile
        self.assertIsNotNone(restored)
        self.assertAlmostEqual(restored.rate_at(5.0, 10.0, 100.0), 125.0, places=6)

    def test_a_profile_with_no_spec_is_refused_rather_than_dropped(self):
        """A library-built profile cannot be reconstructed; say so on the master."""
        from pywrkr.traffic_profiles import SineProfile

        config = BenchmarkConfig(
            url="http://h/", rate=10, duration=5, traffic_profile=SineProfile()
        )
        with self.assertRaises(ValueError) as ctx:
            _serialize_config(config)
        self.assertIn("built programmatically", str(ctx.exception))

    def test_no_profile_stays_none(self):
        config = BenchmarkConfig(url="http://h/", rate=10, duration=5)
        self.assertIsNone(_deserialize_config(_serialize_config(config)).traffic_profile)


class TestStatsSerialization(unittest.TestCase):
    """Test WorkerStats serialization roundtrip."""

    def test_deserialize_stats_rejects_or_bounds_huge_rate_span(self):
        for span, limit in ((1e12, None), (4.01, 4.0)):
            with self.subTest(span=span), self.assertRaisesRegex(ValueError, "rate_span"):
                _deserialize_stats({"total_requests": 10, "rate_span": span}, max_span=limit)
        self.assertEqual(_deserialize_stats({"rate_span": 4.0}, max_span=4.0).rate_span, 4.0)

    def test_rate_span_allows_bounded_clock_drift(self):
        config = BenchmarkConfig(
            url="http://localhost/", duration=None, num_requests=10002, rate=10
        )
        # A worker clock running 100 ppm fast adds 0.1s over 1000s, on top of the 0.1s slot.
        limit = _dist._rate_span_limit(config, elapsed=1000)
        stats = _deserialize_stats({"rate_span": 1000.2}, max_rate_span=limit)
        self.assertEqual(stats.rate_span, 1000.2)
        config.rate = 0.1
        for elapsed, span in ((0.01, 15.0), (100000, 100012.0)):
            with self.subTest(elapsed=elapsed), self.assertRaisesRegex(ValueError, "rate_span"):
                _deserialize_stats(
                    {"rate_span": span}, max_rate_span=_dist._rate_span_limit(config, elapsed)
                )

    def test_empty_stats_roundtrip(self):
        stats = WorkerStats()
        data = _serialize_stats(stats)
        restored = _deserialize_stats(data)
        self.assertEqual(restored.total_requests, 0)
        self.assertEqual(restored.errors, 0)

    def test_stats_with_latencies(self):
        stats = WorkerStats()
        stats.total_requests = 1000
        stats.total_bytes = 50000
        stats.errors = 5
        stats.latencies.extend([0.05, 0.1, 0.15, 0.2])
        data = _serialize_stats(stats)
        restored = _deserialize_stats(data)
        self.assertEqual(restored.total_requests, 1000)
        self.assertEqual(restored.total_bytes, 50000)
        self.assertEqual(restored.errors, 5)
        self.assertEqual(list(restored.latencies), [0.05, 0.1, 0.15, 0.2])

    def test_stats_with_breakdowns(self):
        stats = WorkerStats()
        bd = LatencyBreakdown(dns=0.01, connect=0.02, tls=0.03, ttfb=0.04, transfer=0.05)
        stats.breakdowns.append(bd)
        data = _serialize_stats(stats)
        restored = _deserialize_stats(data)
        self.assertEqual(len(restored.breakdowns), 1)
        self.assertAlmostEqual(restored.breakdowns[0].dns, 0.01)
        self.assertAlmostEqual(restored.breakdowns[0].tls, 0.03)

    def test_stats_with_error_types(self):
        stats = WorkerStats()
        stats.error_types["timeout"] += 5
        stats.error_types["connection_reset"] += 3
        data = _serialize_stats(stats)
        restored = _deserialize_stats(data)
        self.assertEqual(restored.error_types["timeout"], 5)
        self.assertEqual(restored.error_types["connection_reset"], 3)

    def test_stats_with_status_codes(self):
        stats = WorkerStats()
        stats.status_codes[200] = 900
        stats.status_codes[404] = 50
        stats.status_codes[500] = 50
        data = _serialize_stats(stats)
        restored = _deserialize_stats(data)
        self.assertEqual(restored.status_codes[200], 900)
        self.assertEqual(restored.status_codes[404], 50)

    def test_stats_with_step_latencies(self):
        stats = WorkerStats()
        stats.step_latencies["login"].extend([0.1, 0.2])
        stats.step_latencies["dashboard"].extend([0.05])
        data = _serialize_stats(stats)
        restored = _deserialize_stats(data)
        self.assertEqual(len(restored.step_latencies["login"]), 2)


class TestMergeWorkerStats(unittest.TestCase):
    """Tests for merge_worker_stats."""

    def test_merge_empty(self):
        merged = merge_worker_stats([])
        self.assertEqual(merged.total_requests, 0)

    def test_merge_single(self):
        ws = WorkerStats()
        ws.total_requests = 100
        ws.errors = 5
        merged = merge_worker_stats([ws])
        self.assertEqual(merged.total_requests, 100)
        self.assertEqual(merged.errors, 5)

    def test_merge_multiple_sums_correctly(self):
        ws1 = WorkerStats()
        ws1.total_requests = 100
        ws1.total_bytes = 5000
        ws1.errors = 2
        ws1.latencies.extend([0.1, 0.2])

        ws2 = WorkerStats()
        ws2.total_requests = 200
        ws2.total_bytes = 10000
        ws2.errors = 3
        ws2.latencies.extend([0.3, 0.4])

        merged = merge_worker_stats([ws1, ws2])
        self.assertEqual(merged.total_requests, 300)
        self.assertEqual(merged.total_bytes, 15000)
        self.assertEqual(merged.errors, 5)
        self.assertEqual(len(merged.latencies), 4)

    def test_merge_error_types(self):
        ws1 = WorkerStats()
        ws1.error_types["timeout"] += 3
        ws1.error_types["dns"] += 1

        ws2 = WorkerStats()
        ws2.error_types["timeout"] += 2
        ws2.error_types["ssl"] += 1

        merged = merge_worker_stats([ws1, ws2])
        self.assertEqual(merged.error_types["timeout"], 5)
        self.assertEqual(merged.error_types["dns"], 1)
        self.assertEqual(merged.error_types["ssl"], 1)

    def test_merge_status_codes(self):
        ws1 = WorkerStats()
        ws1.status_codes[200] = 100
        ws2 = WorkerStats()
        ws2.status_codes[200] = 200
        ws2.status_codes[500] = 5

        merged = merge_worker_stats([ws1, ws2])
        self.assertEqual(merged.status_codes[200], 300)
        self.assertEqual(merged.status_codes[500], 5)

    def test_merge_breakdowns(self):
        ws1 = WorkerStats()
        ws1.breakdowns.append(LatencyBreakdown(dns=0.01))
        ws2 = WorkerStats()
        ws2.breakdowns.append(LatencyBreakdown(dns=0.02))
        ws2.breakdowns.append(LatencyBreakdown(dns=0.03))

        merged = merge_worker_stats([ws1, ws2])
        self.assertEqual(len(merged.breakdowns), 3)


class TestBreakdownAvailableRoundTrip(unittest.TestCase):
    """The master must know which phases a worker actually measured.

    `available` was not serialized, so the master rebuilt every LatencyBreakdown
    with the default full phase set. aggregate_breakdowns intersects `available`
    to omit unmeasured phases -- so a --http2 --latency-breakdown distributed
    run reported DNS/TCP/TLS as 0ms *as if measured*, which reads as an
    impossibly fast connection rather than an unknown one.
    """

    def test_breakdown_available_round_trips(self):
        stats = WorkerStats()
        stats.breakdowns.append(
            LatencyBreakdown(ttfb=0.1, transfer=0.05, available=("ttfb", "transfer", "total"))
        )
        restored = _deserialize_stats(_serialize_stats(stats))
        self.assertEqual(restored.breakdowns[0].available, ("ttfb", "transfer", "total"))

    def test_an_httpx_worker_does_not_contribute_phantom_connection_phases(self):
        """The behaviour the round-trip exists for."""
        from pywrkr.reporting import aggregate_breakdowns

        stats = WorkerStats()
        for _ in range(5):
            stats.breakdowns.append(
                LatencyBreakdown(ttfb=0.1, transfer=0.05, available=("ttfb", "transfer", "total"))
            )
        restored = _deserialize_stats(_serialize_stats(stats))
        aggregate = aggregate_breakdowns(list(restored.breakdowns))
        # Pre-fix dns/connect/tls came back as measured 0.0ms averages.
        for phase in ("dns", "connect", "tls"):
            self.assertNotIn(phase, aggregate, aggregate)
        self.assertIn("ttfb", aggregate)
        self.assertIn("transfer", aggregate)

    def test_a_worker_that_does_not_send_available_means_the_full_set(self):
        """An older worker predates the field; the full set is what it meant."""
        from pywrkr.config import LATENCY_PHASES

        stats = WorkerStats()
        stats.breakdowns.append(LatencyBreakdown(dns=0.01, ttfb=0.1))
        data = _serialize_stats(stats)
        del data["breakdowns"][0]["available"]
        self.assertEqual(_deserialize_stats(data).breakdowns[0].available, LATENCY_PHASES)

    def test_a_malformed_available_is_named(self):
        stats = WorkerStats()
        stats.breakdowns.append(LatencyBreakdown(ttfb=0.1))
        data = _serialize_stats(stats)
        data["breakdowns"][0]["available"] = "ttfb"
        with self.assertRaises(ValueError) as ctx:
            _deserialize_stats(data)
        self.assertIn("breakdowns.available must be an array", str(ctx.exception))


class TestWorkerExitCode(unittest.IsolatedAsyncioTestCase):
    """Every give-up path must be distinguishable from a completed run.

    run_worker_node returned None on auth timeout, wrong message type, config
    timeout, HTTP/2 refusal and a closed master alike, and the CLI did
    `asyncio.run(...); sys.exit(0)` -- so systemd, a k8s Job or a Jenkins agent
    saw a five-minute give-up and a finished benchmark as the same success.
    """

    async def _serve_once(self, handler):
        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close, server)
        return server.sockets[0].getsockname()[1]

    @staticmethod
    async def _close(server):
        server.close()
        with contextlib.suppress(Exception):
            await server.wait_closed()

    async def test_worker_cli_exits_nonzero_when_master_sends_wrong_message(self):
        async def _wrong_type(reader, writer):
            payload = json.dumps({"type": "nope"}).encode()
            writer.write(len(payload).to_bytes(4, "big") + payload)
            await writer.drain()
            writer.close()

        port = await self._serve_once(_wrong_type)
        self.assertEqual(await run_worker_node("127.0.0.1", port), 1)

    async def test_worker_exits_nonzero_when_the_master_is_not_listening(self):
        # Pre-fix ConnectionRefusedError escaped as a raw traceback.
        self.assertEqual(await run_worker_node("127.0.0.1", 1), 1)

    async def test_worker_exits_nonzero_when_the_master_hangs_up(self):
        async def _hangup(reader, writer):
            writer.close()

        port = await self._serve_once(_hangup)
        self.assertEqual(await run_worker_node("127.0.0.1", port), 1)

    async def test_worker_exits_zero_after_a_completed_run(self):
        """The success path still says success."""
        config = BenchmarkConfig(url="http://127.0.0.1:1/", num_requests=1, timeout_sec=0.2)
        results: list = []
        got_result = asyncio.Event()

        async def _master(reader, writer):
            payload = json.dumps({"type": "config", "config": _serialize_config(config)}).encode()
            writer.write(len(payload).to_bytes(4, "big") + payload)
            await writer.drain()
            length = int.from_bytes(await reader.readexactly(4), "big")
            results.append(json.loads(await reader.readexactly(length)))
            got_result.set()
            writer.close()

        port = await self._serve_once(_master)
        with patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(await run_worker_node("127.0.0.1", port), 0)
        # The handler runs as its own task, so wait for it rather than racing it.
        await asyncio.wait_for(got_result.wait(), timeout=5)
        # The run happened -- against a dead port, so every request errors, but
        # the worker completed it and reported.
        self.assertEqual(results[0]["type"], "result")


class TestProtocol(unittest.TestCase):
    """Tests for the length-prefixed message protocol."""

    def test_send_recv_roundtrip(self):
        """Test that _send_msg and _recv_msg round-trip correctly."""

        async def _test():
            # Create connected reader/writer pair via TCP loopback
            received = asyncio.Future()

            async def handle(reader, writer):
                msg = await _recv_msg(reader)
                received.set_result(msg)
                writer.close()

            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]

            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            test_data = {"type": "config", "url": "http://test.com", "value": 42}
            await _send_msg(writer, test_data)
            writer.close()

            result = await asyncio.wait_for(received, timeout=5.0)
            server.close()
            return result

        result = asyncio.run(_test())
        self.assertEqual(result["type"], "config")
        self.assertEqual(result["url"], "http://test.com")
        self.assertEqual(result["value"], 42)

    def test_large_message(self):
        """Test protocol with a large payload."""

        async def _test():
            received = asyncio.Future()

            async def handle(reader, writer):
                msg = await _recv_msg(reader)
                received.set_result(msg)
                writer.close()

            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]

            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            # ~100KB payload
            big_data = {"data": "x" * 100_000}
            await _send_msg(writer, big_data)
            writer.close()

            result = await asyncio.wait_for(received, timeout=5.0)
            server.close()
            return result

        result = asyncio.run(_test())
        self.assertEqual(len(result["data"]), 100_000)


class TestWorkerAuth(unittest.IsolatedAsyncioTestCase):
    """Tests for HMAC-SHA256 challenge-response authentication."""

    async def _open_raw_connection(self, port: int, timeout: float = 10.0):
        """Return a raw (reader, writer) pair, retrying until the master accepts.

        ``_start_master`` launches ``run_master`` as a task; on a busy CI runner
        the server may not have finished binding when the test connects, which
        previously surfaced as a flaky ``ConnectionRefusedError``. Retry the
        connect until it succeeds (the first successful connection is the real
        one the test uses, so there is no spurious extra connection) rather than
        relying on a fixed sleep.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                return await asyncio.open_connection("127.0.0.1", port)
            except (ConnectionRefusedError, OSError):
                if loop.time() >= deadline:
                    raise
                await asyncio.sleep(0.02)

    def _worker_auth(self, secret: str, challenge: dict) -> dict:
        """A version 2 ``auth`` message answering *challenge*."""
        worker_nonce = os.urandom(32)
        return {
            "type": "auth",
            "v": 2,
            "nonce": worker_nonce.hex(),
            "hmac": _auth_mac(secret, b"worker", bytes.fromhex(challenge["nonce"]), worker_nonce),
        }

    async def _start_master(self, secret: str | None = None):
        """Start a master with a small real-config and return (task, port)."""
        config = BenchmarkConfig(url="http://127.0.0.1:1", duration=0.01, connections=1)
        port = free_port()

        ready = asyncio.Event()
        task = asyncio.create_task(
            run_master(
                config,
                "127.0.0.1",
                port,
                expect_workers=1,
                worker_secret=secret,
                ready=ready,
            ),
            name="master",
        )
        # Wait until the server is actually accepting connections before any
        # worker/raw client connects — deterministic, unlike a fixed sleep.
        await asyncio.wait_for(ready.wait(), timeout=10)
        return task, port

    async def test_correct_secret_admitted(self):
        """A worker with the correct secret is admitted and receives config."""
        secret = "test-secret-correct"
        master_task, port = await self._start_master(secret=secret)

        worker_task = asyncio.create_task(
            run_worker_node("127.0.0.1", port, worker_secret=secret),
            name="worker",
        )
        # Give the run a short window; we only care that auth succeeded (no crash)
        done, pending = await asyncio.wait({master_task, worker_task}, timeout=8)
        for t in pending:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = await t
        # Neither task should raise an exception (auth-rejected path raises nothing,
        # but the task itself would return None rather than stats)
        for t in done:
            exc = t.exception()
            self.assertIsNone(exc, f"Unexpected exception: {exc}")

    async def test_wrong_secret_rejected(self):
        """A worker with the wrong secret is disconnected by the master."""
        master_task, port = await self._start_master(secret="correct-secret")

        reader, writer = await self._open_raw_connection(port)
        try:
            # Receive challenge
            challenge = await asyncio.wait_for(_recv_msg(reader), timeout=3)
            self.assertEqual(challenge["type"], "challenge")

            # Send wrong HMAC
            await _send_msg(writer, self._worker_auth("wrong-secret", challenge))

            # Master should close the connection — next read returns empty
            data = await asyncio.wait_for(reader.read(1), timeout=3)
            self.assertEqual(data, b"", "Connection should have been closed by master")
        finally:
            writer.close()
            master_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = await master_task

    async def test_no_auth_when_no_secret(self):
        """Master with no secret accepts a worker without any auth exchange."""
        master_task, port = await self._start_master(secret=None)

        reader, writer = await self._open_raw_connection(port)
        try:
            # No challenge should be sent; master should wait for a worker connection
            # We connect raw and then just close — master should not crash.
            await asyncio.sleep(0.1)
        finally:
            writer.close()
            master_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = await master_task

    async def _fake_master(self, on_auth):
        """A listener that plays master far enough to exercise the worker side."""

        async def handle(reader, writer):
            nonce = os.urandom(32)
            self._master_nonce = nonce
            await _send_msg(writer, {"type": "challenge", "v": 2, "nonce": nonce.hex()})
            auth = await _recv_msg(reader)
            await on_auth(auth, writer)
            with contextlib.suppress(Exception):
                writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        return server, server.sockets[0].getsockname()[1]

    async def test_worker_rejects_master_that_cannot_prove_secret(self):
        """Only the worker used to prove anything.

        Whatever answered on the master's host:port could collect the worker's
        HMAC and then hand it a config, so any listener could make the worker
        generate load against any URL with any credentials it chose.
        """
        secret = "shared-secret"

        async def answer_with_the_wrong_secret(auth, writer):
            # A master that does not know the secret can only guess.
            forged = _auth_mac(
                "not-the-secret", b"master", self._master_nonce, bytes.fromhex(auth["nonce"])
            )
            await _send_msg(writer, {"type": "auth_ok", "hmac": forged})

        server, port = await self._fake_master(answer_with_the_wrong_secret)
        try:
            with self.assertLogs("pywrkr.distributed", level="ERROR") as logs:
                await asyncio.wait_for(
                    run_worker_node("127.0.0.1", port, worker_secret=secret), timeout=15
                )
            self.assertIn("shared-secret check", "\n".join(logs.output))
        finally:
            server.close()
            await server.wait_closed()

    async def test_worker_rejects_master_that_skips_the_proof(self):
        """A master that never proves the secret is refused, not merely slow."""
        secret = "shared-secret"

        async def go_straight_to_config(auth, writer):
            await _send_msg(writer, {"type": "config", "config": {}})

        server, port = await self._fake_master(go_straight_to_config)
        try:
            with self.assertLogs("pywrkr.distributed", level="ERROR") as logs:
                await asyncio.wait_for(
                    run_worker_node("127.0.0.1", port, worker_secret=secret), timeout=15
                )
            self.assertIn("did not prove the shared secret", "\n".join(logs.output))
        finally:
            server.close()
            await server.wait_closed()

    async def test_master_survives_disconnect_during_auth(self):
        """A peer closing mid-handshake used to escape handle_worker.

        _authenticate_worker caught only TimeoutError, so the ConnectionError
        raised by _recv_msg on EOF became an unhandled task exception and left
        the writer open. Port scanners do this routinely.
        """
        master_task, port = await self._start_master(secret="needs-auth")
        try:
            reader, writer = await self._open_raw_connection(port)
            challenge = await asyncio.wait_for(_recv_msg(reader), timeout=3)
            self.assertEqual(challenge["type"], "challenge")
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

            await asyncio.sleep(0.2)
            self.assertFalse(master_task.done(), "master should still be serving")

            # And a genuine worker is still admitted afterwards.
            reader2, writer2 = await self._open_raw_connection(port)
            try:
                challenge2 = await asyncio.wait_for(_recv_msg(reader2), timeout=3)
                self.assertEqual(challenge2["type"], "challenge")
                auth = self._worker_auth("needs-auth", challenge2)
                await _send_msg(writer2, auth)
                proof = await asyncio.wait_for(_recv_msg(reader2), timeout=3)
                self.assertEqual(proof["type"], "auth_ok")
                self.assertEqual(
                    proof["hmac"],
                    _auth_mac(
                        "needs-auth",
                        b"master",
                        bytes.fromhex(challenge2["nonce"]),
                        bytes.fromhex(auth["nonce"]),
                    ),
                    "the master must prove the secret back to the worker",
                )
            finally:
                writer2.close()
        finally:
            master_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = await master_task

    async def test_master_rejects_non_string_hmac(self):
        """compare_digest raises TypeError on a non-str, crashing the handshake."""
        master_task, port = await self._start_master(secret="needs-auth")
        try:
            reader, writer = await self._open_raw_connection(port)
            challenge = await asyncio.wait_for(_recv_msg(reader), timeout=3)
            self.assertEqual(challenge["type"], "challenge")
            # The log matters as much as the close: without the isinstance
            # guard the connection also ends, but because compare_digest threw
            # TypeError, not because the master rejected anything. Asserting
            # only on the closed socket would pass either way.
            with self.assertLogs("pywrkr.distributed", level="WARNING") as logs:
                auth = self._worker_auth("needs-auth", challenge)
                auth["hmac"] = 1
                await _send_msg(writer, auth)
                data = await asyncio.wait_for(reader.read(1), timeout=5)
            self.assertEqual(data, b"", "master should close on a malformed hmac")
            self.assertIn("auth failed", "\n".join(logs.output))
            self.assertFalse(master_task.done(), "and stay up")
        finally:
            writer.close()
            master_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = await master_task

    async def test_auth_timeout_on_no_response(self):
        """A worker that connects but sends no auth response is dropped."""
        master_task, port = await self._start_master(secret="needs-auth")

        reader, writer = await self._open_raw_connection(port)
        try:
            # Receive challenge but don't respond — master should time out and close
            challenge = await asyncio.wait_for(_recv_msg(reader), timeout=3)
            self.assertEqual(challenge["type"], "challenge")
            # Do not send anything; wait for master to close the connection
            data = await asyncio.wait_for(reader.read(1), timeout=8)
            self.assertEqual(data, b"", "Master should have closed connection on auth timeout")
        finally:
            writer.close()
            master_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = await master_task

    async def test_open_raw_connection_retries_until_listening(self):
        """_open_raw_connection retries past ConnectionRefusedError until the
        server is accepting (the fix for the flaky readiness race)."""
        port = free_port()

        # Nothing is listening yet, so the first connects are refused; start the
        # server after a delay that spans several retry intervals.
        async def handle(reader, writer):
            writer.close()

        async def start_late():
            await asyncio.sleep(0.15)
            return await asyncio.start_server(handle, "127.0.0.1", port)

        server_task = asyncio.create_task(start_late())
        try:
            reader, writer = await self._open_raw_connection(port, timeout=5.0)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        finally:
            server = await server_task
            server.close()
            await server.wait_closed()

    async def test_open_raw_connection_gives_up_after_deadline(self):
        """If nothing ever listens, the retry loop re-raises once the deadline
        passes rather than spinning forever."""
        port = free_port()
        # Port is free and no server is started, so every connect is refused.
        with self.assertRaises((ConnectionRefusedError, OSError)):
            await self._open_raw_connection(port, timeout=0.1)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# #423: an interrupt stops the workers; an interrupted worker marks the run
# ---------------------------------------------------------------------------


def _reset(writer: asyncio.StreamWriter) -> None:
    """Close *writer* with an RST rather than a FIN."""
    sock = writer.get_extra_info("socket")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.transport.abort()


class TestInterruptProtocol(unittest.IsolatedAsyncioTestCase):
    """Master and worker halves of the stop protocol, against fake peers."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out_json = os.path.join(self.tmp.name, "m.json")
        # Read when the master starts collecting, so it is patched for the whole test.
        grace = patch("pywrkr.distributed.WORKER_STOP_GRACE_SECONDS", 0.5)
        grace.start()
        self.addCleanup(grace.stop)

    async def _master(self, expect: int = 1, interrupt: Interrupt | None = None, **config_kw):
        port = free_port()
        ready = asyncio.Event()
        config = BenchmarkConfig(
            url="http://127.0.0.1:9/", duration=30, json_output=self.out_json, **config_kw
        )
        task = asyncio.create_task(
            run_master(config, "127.0.0.1", port, expect, ready=ready, interrupt=interrupt)
        )
        self.addAsyncCleanup(self._reap, task)
        await asyncio.wait_for(ready.wait(), timeout=10)
        return task, port

    @staticmethod
    async def _reap(task):
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _finish(self, task, timeout: float = 15):
        with patch("sys.stdout", new_callable=StringIO):
            return await asyncio.wait_for(task, timeout=timeout)

    # --- master side: the flag in a result -------------------------------------

    async def test_result_without_interrupted_is_accepted(self):
        task, port = await self._master()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await _recv_msg(reader)
        await _send_msg(writer, _result_msg(5))
        stats, code = await self._finish(task)
        writer.close()
        self.assertEqual(stats.total_requests, 5)
        self.assertNotEqual(code, 130)
        with open(self.out_json) as f:
            self.assertFalse(json.load(f)["interrupted"])

    async def test_non_bool_interrupted_is_false(self):
        for value in ("yes", 1, "true", None, [True]):
            with self.subTest(value=value):
                task, port = await self._master()
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                await _recv_msg(reader)
                await _send_msg(writer, _result_msg(5, interrupted=value))
                _, code = await self._finish(task)
                writer.close()
                self.assertNotEqual(code, 130)
                with open(self.out_json) as f:
                    self.assertFalse(json.load(f)["interrupted"])

    async def test_an_interrupted_worker_marks_the_run_and_the_others_finish(self):
        task, port = await self._master(expect=2)
        conns = [await asyncio.open_connection("127.0.0.1", port) for _ in range(2)]
        for reader, _ in conns:
            await _recv_msg(reader)
        await _send_msg(conns[0][1], _result_msg(3, interrupted=True))
        await _send_msg(conns[1][1], _result_msg(4, interrupted=False))
        stats, code = await self._finish(task)
        for _, w in conns:
            w.close()
        self.assertEqual(code, 130)
        self.assertEqual(stats.total_requests, 7)
        with open(self.out_json) as f:
            data = json.load(f)
        self.assertTrue(data["interrupted"])
        self.assertEqual(data["tags"]["workers_reported"], "2")

    # --- master side: the stop --------------------------------------------------

    async def test_stop_is_sent_and_late_partial_result_is_merged(self):
        interrupt = Interrupt()
        task, port = await self._master(interrupt=interrupt)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await _recv_msg(reader)
        interrupt.interrupted.set()
        # The worker answers only after it has read the stop.
        stop = await asyncio.wait_for(_recv_msg(reader), timeout=5)
        self.assertEqual(stop, {"type": "stop"})
        await _send_msg(writer, _result_msg(42, interrupted=True))
        stats, code = await self._finish(task)
        writer.close()
        self.assertEqual(code, 130)
        self.assertEqual(stats.total_requests, 42)
        with open(self.out_json) as f:
            self.assertTrue(json.load(f)["interrupted"])

    async def test_silent_worker_is_dropped_after_the_grace(self):
        interrupt = Interrupt()
        task, port = await self._master(interrupt=interrupt)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await _recv_msg(reader)
        interrupt.interrupted.set()
        with self.assertLogs("pywrkr.distributed", level="WARNING") as logs:
            _, code = await self._finish(task)
        writer.close()
        self.assertEqual(code, 130)
        self.assertTrue(any("did not stop" in line for line in logs.output), logs.output)

    async def test_interrupt_before_config_sends_no_stop(self):
        interrupt = Interrupt()
        task, port = await self._master(expect=2, interrupt=interrupt)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.sleep(0)  # let the master admit it
        interrupt.interrupted.set()
        _, code = await self._finish(task)
        self.assertEqual(code, 130)
        # Nothing was sent: the connection just ends.
        self.assertEqual(await asyncio.wait_for(reader.read(), timeout=5), b"")
        writer.close()

    async def test_interrupt_during_config_distribution(self):
        interrupt = Interrupt()
        real = _dist._shard_config_load

        def _interrupting(*args, **kwargs):
            interrupt.interrupted.set()  # lands as the first config is built and sent
            return real(*args, **kwargs)

        # Patched before the workers connect, so the master cannot start sooner.
        shard = patch("pywrkr.distributed._shard_config_load", _interrupting)
        shard.start()
        self.addCleanup(shard.stop)
        task, port = await self._master(expect=2, interrupt=interrupt)
        readers = []
        for _ in range(2):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            # Cleanups run in reverse order, including when the test fails.
            self.addAsyncCleanup(writer.wait_closed)
            self.addCleanup(writer.close)
            readers.append(reader)
        first, second = readers
        _, code = await self._finish(task)
        # Only the worker that was sent a config gets the stop; the other just sees EOF.
        self.assertEqual((await _recv_msg(first))["type"], "config")
        self.assertEqual(await _recv_msg(first), {"type": "stop"})
        self.assertEqual(await asyncio.wait_for(second.read(), timeout=5), b"")
        self.assertEqual(code, 130)

    async def test_worker_lost_before_config_does_not_crash_the_master(self):
        task, port = await self._master()
        with self.assertLogs("pywrkr.distributed", level="WARNING") as logs:
            sock = socket.create_connection(("127.0.0.1", port))
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.close()  # RST
            async with asyncio.timeout(5):
                while "disconnected before the run started" not in "".join(logs.output):
                    await asyncio.sleep(0.01)
        # The master goes on waiting, and the next worker gets the whole run.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        self.assertEqual((await _recv_msg(reader))["type"], "config")
        await _send_msg(writer, _result_msg(5))
        stats, _ = await self._finish(task)
        writer.close()
        self.assertEqual(stats.total_requests, 5)

    async def _interrupt_mid_result(self, **extra):
        """Signal the master while a worker's result is half delivered."""
        interrupt = Interrupt()
        task, port = await self._master(interrupt=interrupt)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await _recv_msg(reader)
        payload = json.dumps(_result_msg(5, **extra)).encode()
        frame = len(payload).to_bytes(4, "big") + payload
        writer.write(frame[: len(frame) // 2])
        await writer.drain()
        interrupt.interrupted.set()
        self.assertEqual((await _recv_msg(reader))["type"], "stop")
        writer.write(frame[len(frame) // 2 :])
        await writer.drain()
        stats, code = await self._finish(task)
        writer.close()
        self.assertEqual(stats.total_requests, 5)
        with open(self.out_json) as f:
            return code, json.load(f)["interrupted"]

    async def test_signal_after_every_run_completed_is_not_an_interrupted_run(self):
        code, interrupted = await self._interrupt_mid_result(interrupted=False)
        self.assertNotEqual(code, 130)
        self.assertFalse(interrupted)

    async def test_signal_with_an_old_worker_still_counts_as_interrupted(self):
        """An old worker's result does not say whether it was cut, so assume it was."""
        self.assertEqual(await self._interrupt_mid_result(), (130, True))

    # --- worker side ------------------------------------------------------------

    async def test_send_flushed_waits_for_the_last_byte(self):
        """A tail under drain()'s 64 KB mark must not be left to the bounded close."""
        start_reading = asyncio.Event()

        async def _peer(reader, writer):
            writer.transport.pause_reading()
            await start_reading.wait()
            writer.transport.resume_reading()
            while await reader.read(65536):
                pass
            writer.close()

        port = await self._fake_master(_peer)
        self.addCleanup(start_reading.set)  # a failure must not leave the peer waiting
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        self.addCleanup(writer.transport.abort)
        settled = 0
        while settled < 10:  # until the kernel takes no more; Linux may after a moment
            if writer.transport.get_write_buffer_size():
                settled += 1
                await asyncio.sleep(0.02)
            else:
                settled = 0
                writer.write(b"x" * 4096)
                await asyncio.sleep(0)
        self.assertLess(writer.transport.get_write_buffer_size(), 64 * 1024)
        await asyncio.wait_for(writer.drain(), timeout=5)  # returns with a tail left

        async def _unsent_after_send():
            await _send_flushed(writer, {"type": "result"})
            return writer.transport.get_write_buffer_size()

        # Not "still waiting after a while": Linux may take the tail late, with no reader.
        send = asyncio.create_task(_unsent_after_send())
        await asyncio.wait({send}, timeout=0.3)
        start_reading.set()
        self.assertEqual(await asyncio.wait_for(send, timeout=10), 0)
        writer.close()

    async def test_interrupted_worker_does_not_hang_on_a_master_that_stops_reading(self):
        config = self._worker_config()
        release = asyncio.Event()

        async def _master(reader, writer):
            await _send_msg(writer, {"type": "config", "config": _serialize_config(config)})
            await _send_msg(writer, {"type": "stop"})
            writer.transport.pause_reading()
            await release.wait()
            writer.transport.abort()

        port = await self._fake_master(_master)
        self.addCleanup(release.set)  # a failure must not leave the peer waiting
        with (
            patch("sys.stdout", new_callable=StringIO),
            patch("pywrkr.distributed._INTERRUPTED_SEND_TIMEOUT_SECONDS", 0.5),
            patch("pywrkr.distributed._serialize_stats", return_value={"pad": "x" * 30_000_000}),
            self.assertLogs("pywrkr.distributed", level="ERROR") as logs,
        ):
            code = await asyncio.wait_for(run_worker_node("127.0.0.1", port), timeout=15)
        self.assertEqual(code, 130)
        self.assertIn("could not send results to the master: it stopped reading", logs.output[-1])

    async def _fake_master(self, handler):
        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close_server, server)
        return server.sockets[0].getsockname()[1]

    @staticmethod
    async def _close_server(server):
        server.close()
        with contextlib.suppress(Exception):
            await server.wait_closed()

    @staticmethod
    def _worker_config(**kw) -> BenchmarkConfig:
        return BenchmarkConfig(url="http://127.0.0.1:9/", duration=30, timeout_sec=1, **kw)

    async def test_worker_reset_mid_run_returns_1(self):
        config = self._worker_config()

        async def _master(reader, writer):
            await _send_msg(writer, {"type": "config", "config": _serialize_config(config)})
            _reset(writer)

        port = await self._fake_master(_master)
        with patch("sys.stdout", new_callable=StringIO):
            code = await asyncio.wait_for(run_worker_node("127.0.0.1", port), timeout=15)
        self.assertEqual(code, 1)

    async def test_worker_ignores_unknown_messages(self):
        config = self._worker_config()
        config.duration = 1
        received: list[dict] = []
        got = asyncio.Event()

        async def _master(reader, writer):
            await _send_msg(writer, {"type": "config", "config": _serialize_config(config)})
            await _send_msg(writer, {"type": "from-the-future", "x": 1})
            await _send_msg(writer, [1, 2, 3])  # valid JSON, not an object
            received.append(await _recv_msg(reader))
            got.set()
            writer.close()

        port = await self._fake_master(_master)
        with patch("sys.stdout", new_callable=StringIO):
            code = await asyncio.wait_for(run_worker_node("127.0.0.1", port), timeout=15)
        await asyncio.wait_for(got.wait(), timeout=5)
        self.assertEqual(code, 0)
        self.assertEqual(received[0]["type"], "result")
        self.assertIs(received[0]["interrupted"], False)

    async def test_worker_stops_on_stop_and_reports_interrupted(self):
        config = self._worker_config()
        received: list[dict] = []
        got = asyncio.Event()

        async def _master(reader, writer):
            await _send_msg(writer, {"type": "config", "config": _serialize_config(config)})
            await _send_msg(writer, {"type": "stop"})
            received.append(await _recv_msg(reader))
            got.set()
            writer.close()

        port = await self._fake_master(_master)
        with patch("sys.stdout", new_callable=StringIO):
            code = await asyncio.wait_for(run_worker_node("127.0.0.1", port), timeout=15)
        await asyncio.wait_for(got.wait(), timeout=5)
        self.assertEqual(code, 130)
        self.assertIs(received[0]["interrupted"], True)
        # The measured run, not the wall clock including teardown.
        self.assertLess(received[0]["duration"], 10)

    async def test_stop_with_progress_keeps_frames_intact(self):
        config = self._worker_config()
        frames: list[dict] = []
        got = asyncio.Event()

        async def _master(reader, writer):
            await _send_msg(
                writer,
                {"type": "config", "config": _serialize_config(config), "progress_interval": 0.05},
            )
            stop_sent = False
            while True:
                msg = await _recv_msg(reader)  # raises on a corrupt frame
                frames.append(msg)
                if msg["type"] == "progress" and not stop_sent:
                    await _send_msg(writer, {"type": "stop"})
                    stop_sent = True
                if msg["type"] == "result":
                    break
            got.set()
            writer.close()

        port = await self._fake_master(_master)
        with patch("sys.stdout", new_callable=StringIO):
            code = await asyncio.wait_for(run_worker_node("127.0.0.1", port), timeout=20)
        await asyncio.wait_for(got.wait(), timeout=5)
        self.assertEqual(code, 130)
        self.assertEqual(frames[-1]["type"], "result")
        self.assertTrue(all(f["type"] in ("progress", "result") for f in frames))

    async def test_local_interrupt_marks_the_result_and_exits_130(self):
        config = self._worker_config()
        interrupt = Interrupt()
        received: list[dict] = []
        got = asyncio.Event()

        async def _master(reader, writer):
            await _send_msg(writer, {"type": "config", "config": _serialize_config(config)})
            interrupt.interrupted.set()  # as a SIGINT on the worker would
            received.append(await _recv_msg(reader))
            got.set()
            writer.close()

        port = await self._fake_master(_master)
        with patch("sys.stdout", new_callable=StringIO):
            code = await asyncio.wait_for(
                run_worker_node("127.0.0.1", port, interrupt=interrupt), timeout=15
            )
        await asyncio.wait_for(got.wait(), timeout=5)
        self.assertEqual(code, 130)
        self.assertIs(received[0]["interrupted"], True)


class TestCrashedWorkersAcrossNodes(unittest.IsolatedAsyncioTestCase):
    """A crash inside a worker node reaches the master's exit code and JSON (#433)."""

    def test_the_count_survives_the_wire_and_adds_up(self):
        one, two = WorkerStats(), WorkerStats()
        one.crashed_workers = 1
        two.crashed_workers = 2
        back = _deserialize_stats(_serialize_stats(one))
        self.assertEqual(back.crashed_workers, 1)
        self.assertEqual(merge_worker_stats([one, two]).crashed_workers, 3)

    def test_a_non_numeric_count_names_the_field(self):
        payload = _serialize_stats(WorkerStats())
        payload["crashed_workers"] = "x"
        with self.assertRaisesRegex(ValueError, "crashed_workers"):
            _deserialize_stats(payload)

    def test_negative_crash_count_is_rejected(self):
        payload = _serialize_stats(WorkerStats())
        payload["crashed_workers"] = -1
        with self.assertRaisesRegex(ValueError, "crashed_workers must not be negative"):
            _deserialize_stats(payload)

    def test_non_finite_number_is_rejected_by_name(self):
        for key in ("crashed_workers", "total_requests", "latencies_total_seen"):
            for value in (float("inf"), float("-inf"), float("nan")):
                with self.subTest(key=key, value=value):
                    payload = _serialize_stats(WorkerStats())
                    payload[key] = value
                    with self.assertRaisesRegex(ValueError, f"{key} must be a finite number"):
                        _deserialize_stats(payload)

    def test_a_worker_that_does_not_report_a_count_reads_as_zero(self):
        payload = _serialize_stats(WorkerStats())
        payload.pop("crashed_workers", None)
        self.assertEqual(_deserialize_stats(payload).crashed_workers, 0)

    async def test_a_master_without_the_key_in_the_result_exits_zero(self):
        # Guard, not a fix check: an older worker's result must still be accepted.
        port = free_port()
        ready = asyncio.Event()
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "m.json")
            config = BenchmarkConfig(url="http://127.0.0.1:9/", duration=30, json_output=out)
            task = asyncio.create_task(run_master(config, "127.0.0.1", port, 1, ready=ready))
            await asyncio.wait_for(ready.wait(), timeout=10)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            await _recv_msg(reader)
            msg = _result_msg(5)
            msg["stats"].pop("crashed_workers", None)
            await _send_msg(writer, msg)
            with patch("sys.stdout", new_callable=StringIO):
                _, code = await asyncio.wait_for(task, timeout=15)
            writer.close()
            with open(out) as f:
                self.assertEqual(json.load(f)["crashed_workers"], 0)
        self.assertEqual(code, 0)

    async def test_a_crash_on_one_node_fails_the_master(self):
        from aiohttp import web

        from pywrkr import workers

        real = workers._execute_request
        calls = {"n": 0}

        async def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return await real(*args, **kwargs)

        async def handle_ok(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handle_ok)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        target_port = site._server.sockets[0].getsockname()[1]
        self.addAsyncCleanup(runner.cleanup)

        port = free_port()
        ready = asyncio.Event()
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "m.json")
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{target_port}/",
                connections=2,
                num_requests=40,
                json_output=out,
            )
            with (
                patch("pywrkr.workers._execute_request", flaky),
                patch("sys.stdout", new_callable=StringIO),
            ):
                master = asyncio.create_task(run_master(config, "127.0.0.1", port, 2, ready=ready))
                await asyncio.wait_for(ready.wait(), timeout=10)
                nodes = [asyncio.create_task(run_worker_node("127.0.0.1", port)) for _ in range(2)]
                with self.assertLogs("pywrkr", level="ERROR"):
                    _, code = await asyncio.wait_for(master, timeout=30)
                await asyncio.wait_for(asyncio.gather(*nodes), timeout=30)
            with open(out) as f:
                data = json.load(f)
        self.assertEqual(code, 1)
        self.assertEqual(data["crashed_workers"], 1)


class TestContentEncodingOnTheWire(unittest.TestCase):
    """content_encodings and the wire bytes cross the master/worker boundary (#450)."""

    def _stats(self):
        stats = WorkerStats()
        stats.total_requests = 6
        stats.content_encodings["gzip"] += 4
        stats.total_wire_bytes, stats.wire_bytes_responses = 216, 4
        return stats

    def test_round_trip(self):
        restored = _deserialize_stats(json.loads(json.dumps(_serialize_stats(self._stats()))))
        self.assertEqual(dict(restored.content_encodings), {"gzip": 4})
        self.assertEqual(restored.total_wire_bytes, 216)
        self.assertEqual(restored.wire_bytes_responses, 4)
        self.assertEqual(restored.encoding_unknown_responses, 0)

    def test_older_worker_is_unknown_not_uncompressed(self):
        payload = _serialize_stats(self._stats())
        for key in (
            "content_encodings",
            "total_wire_bytes",
            "wire_bytes_responses",
            "encoding_unknown_responses",
        ):
            del payload[key]
        restored = _deserialize_stats(payload)
        self.assertEqual(restored.encoding_unknown_responses, 6)
        results = build_results_dict(restored, 1.0, 1, None)
        self.assertEqual(results["encoding_unknown_responses"], 6)

    def test_unknown_is_said_in_the_console(self):
        payload = _serialize_stats(self._stats())
        del payload["content_encodings"]
        out = io.StringIO()
        config = BenchmarkConfig(url="http://127.0.0.1:1/", connections=1, duration=1.0)
        print_results(_deserialize_stats(payload), 1.0, 1, 0.0, config, file=out)
        self.assertIn("unknown: 6", out.getvalue())

    def test_merge_keeps_unknown_apart_from_known(self):
        old = self._stats()
        payload = _serialize_stats(old)
        del payload["content_encodings"]
        merged = merge_stats([_deserialize_stats(payload), self._stats()])
        self.assertEqual(dict(merged.content_encodings), {"gzip": 4})
        self.assertEqual(merged.encoding_unknown_responses, 6)
        self.assertEqual(merged.total_wire_bytes, 216)

    def test_invalid_values_are_rejected(self):
        for key, bad in (
            ("content_encodings", []),
            ("content_encodings", {"gzip": -1}),
            ("content_encodings", {"gzip": "x"}),
            ("total_wire_bytes", -5),
            ("wire_bytes_responses", "many"),
            ("encoding_unknown_responses", float("inf")),
        ):
            payload = _serialize_stats(self._stats())
            payload[key] = bad
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                _deserialize_stats(payload)
