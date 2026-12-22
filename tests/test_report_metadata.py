"""Target URL, start time, version and load-shape fields in the reports (#359)."""

from __future__ import annotations

import io
import json
import socket
import sys
from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

import pytest

import pywrkr
from pywrkr.compare import config_differences
from pywrkr.config import BenchmarkConfig, WorkerStats
from pywrkr.reporting import _print_console_results, build_results_dict
from tests.collector_fixture import CollectorReceiver

SECRET_URL = "http://u:p@h.example/x?token=SECRET"


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _stats(total: int = 10, errors: int = 2, versions: dict | None = None) -> WorkerStats:
    stats = WorkerStats()
    stats.total_requests = total
    stats.errors = errors
    for version, count in (versions or {}).items():
        stats.http_versions[version] = count
    return stats


class TestTerminal:
    def _render(self, stats: WorkerStats, url: str = SECRET_URL) -> str:
        config = BenchmarkConfig(url=url, connections=2, duration=1.0)
        out = io.StringIO()
        _print_console_results(stats, 1.0, 2, 0.0, config, file=out)
        return out.getvalue()

    def test_target_line_is_redacted(self):
        text = self._render(_stats())
        assert "Target:            http://h.example/x?token=<redacted>" in text
        assert "SECRET" not in text
        assert "u:p" not in text

    def test_http_versions_line(self):
        text = self._render(_stats(versions={"1.1": 6, "2": 2}))
        assert "HTTP Versions:     1.1: 6, 2: 2" in text

    def test_http_versions_line_absent_without_data(self):
        assert "HTTP Versions" not in self._render(_stats())


class TestJson:
    CONFIG = BenchmarkConfig(
        url=SECRET_URL, connections=3, duration=1.0, keepalive=False, threads=2, timeout_sec=7.5
    )

    def test_new_fields(self):
        started = "2026-12-13T10:00:00+02:00"
        data = build_results_dict(_stats(), 2.0, 3, self.CONFIG, started_at=started)
        assert data["schema_version"] == 1
        assert data["pywrkr_version"] == pywrkr.__version__
        parsed = datetime.fromisoformat(data["started_at"])
        assert parsed.tzinfo is not None
        assert data["successful_requests"] == data["total_requests"] - data["total_errors"] == 8
        assert data["successful_requests_per_sec"] == 4.0
        assert data["requests_per_sec"] == 5.0
        cfg = data["config"]
        assert cfg["url"] == "http://h.example/x?token=<redacted>"
        assert cfg["url_host"] == "h.example"
        assert (cfg["keep_alive"], cfg["threads"], cfg["timeout_sec"]) == (False, 2, 7.5)
        assert "SECRET" not in json.dumps(data)

    def test_started_at_omitted_when_unknown(self):
        assert "started_at" not in build_results_dict(_stats(), 1.0, 1, self.CONFIG)

    def test_successful_requests_clamped(self):
        data = build_results_dict(_stats(total=3, errors=5), 1.0, 1, self.CONFIG)
        assert data["successful_requests"] == 0
        assert data["successful_requests_per_sec"] == 0

    def test_url_file_endpoints_carry_started_at(self):
        from pywrkr.multi_url import MultiUrlResult
        from pywrkr.reporting import build_multi_url_json

        result = MultiUrlResult(
            url=SECRET_URL,
            method="GET",
            stats=_stats(),
            duration=1.0,
            exit_code=0,
            started_at="2026-12-13T10:00:00+02:00",
        )
        endpoint = build_multi_url_json([result])["endpoints"][0]
        assert endpoint["started_at"] == "2026-12-13T10:00:00+02:00"
        assert "SECRET" not in json.dumps(endpoint)

    def test_url_file_endpoints_record_connections_and_config(self):
        from pywrkr.multi_url import MultiUrlResult
        from pywrkr.reporting import _config_snapshot, build_multi_url_json

        base = BenchmarkConfig(url="", connections=7, duration=5.0, threads=3, timeout_sec=9.0)
        ep = replace(base, url=SECRET_URL, method="GET")
        result = MultiUrlResult(
            url=SECRET_URL,
            method="GET",
            stats=_stats(),
            duration=1.0,
            exit_code=0,
            config=ep,
        )
        data = build_multi_url_json([result], config=base)
        endpoint = data["endpoints"][0]
        assert endpoint["connections"] == 7
        assert endpoint["config"] == _config_snapshot(ep, 7)
        assert endpoint["config"]["threads"] == 3
        assert "SECRET" not in json.dumps(data)
        assert "url" not in data["config"]
        assert "url_host" not in data["config"]
        assert data["config"]["connections"] == 7
        assert data["config"]["timeout_sec"] == 9.0

    def test_url_file_endpoints_in_users_mode_record_users(self):
        from pywrkr.multi_url import MultiUrlResult
        from pywrkr.reporting import build_multi_url_json

        base = BenchmarkConfig(url="", connections=7, users=4, duration=5.0)
        result = MultiUrlResult(
            url="http://h/a",
            method="GET",
            stats=_stats(),
            duration=1.0,
            exit_code=0,
            config=replace(base, url="http://h/a"),
        )
        data = build_multi_url_json([result], config=base)
        assert data["endpoints"][0]["connections"] == 4
        assert data["endpoints"][0]["config"]["users"] == 4
        assert data["endpoints"][0]["config"]["pool_size"] == 7
        assert data["config"]["users"] == 4
        assert data["config"]["connections"] == 4
        assert data["config"]["pool_size"] == 7

    def test_url_file_result_without_config_still_builds(self):
        from pywrkr.multi_url import MultiUrlResult
        from pywrkr.reporting import build_multi_url_json

        result = MultiUrlResult(
            url="http://h/a", method="GET", stats=_stats(), duration=1.0, exit_code=0
        )
        data = build_multi_url_json([result])
        assert data["endpoints"][0]["connections"] == 0
        assert "config" not in data["endpoints"][0]
        assert "config" not in data


class TestRealRuns:
    def test_all_failed_run_has_zero_successful_rate(self):
        result = pywrkr.run(
            f"http://127.0.0.1:{_closed_port()}/", connections=1, num_requests=3, timeout_sec=1.0
        )
        data = result.to_dict()
        assert data["requests_per_sec"] > 0
        assert data["successful_requests"] == 0
        assert data["successful_requests_per_sec"] == 0
        assert data["schema_version"] == 1

    def test_cli_json_and_result_to_dict_agree(self, tmp_path):
        from pywrkr.main import main

        out = tmp_path / "run.json"
        with CollectorReceiver() as server:
            url = f"{server.url}/?token=SECRET"
            argv = ["pywrkr", "-c", "2", "-d", "1", "--json", str(out), url]
            stdout = io.StringIO()
            with (
                patch.object(sys, "argv", argv),
                patch("sys.stdout", stdout),
                patch("sys.stderr", new_callable=io.StringIO),
                pytest.raises(SystemExit) as exc,
            ):
                main()
            api_data = pywrkr.run(url, connections=2, duration=1).to_dict()
            base_url = server.url
        assert exc.value.code == 0
        cli_data = json.loads(out.read_text())

        assert set(api_data) == set(cli_data)
        assert set(api_data["config"]) == set(cli_data["config"])
        assert cli_data["config"]["url"] == f"{base_url}/?token=<redacted>"
        assert datetime.fromisoformat(cli_data["started_at"]).tzinfo is not None
        assert cli_data["successful_requests"] == cli_data["total_requests"]
        assert "SECRET" not in out.read_text()
        assert "Target:            " in stdout.getvalue()
        assert "HTTP Versions:     1.1:" in stdout.getvalue()


class TestCompareStrictConfig:
    BASE = {"config": {"mode": "duration", "connections": 2, "keep_alive": True, "threads": 1}}

    def test_old_baseline_without_new_fields_has_no_differences(self):
        old = {"config": {"mode": "duration", "connections": 2}}
        assert config_differences(old, self.BASE) == []
        assert config_differences(self.BASE, old) == []

    def test_keep_alive_mismatch_is_flagged(self):
        current = {"config": {**self.BASE["config"], "keep_alive": False}}
        diffs = config_differences(self.BASE, current)
        assert len(diffs) == 1 and diffs[0].startswith("keep_alive")

    def test_threads_and_timeout_mismatch_are_flagged(self):
        base = {"config": {"threads": 1, "timeout_sec": 5.0}}
        current = {"config": {"threads": 4, "timeout_sec": None}}
        names = [d.split(":")[0] for d in config_differences(base, current)]
        assert names == ["threads", "timeout_sec"]

    def test_url_is_not_compared(self):
        base = {"config": {"url": "http://a/x"}}
        assert config_differences(base, {"config": {"url": "http://b/y"}}) == []


class TestThreadsAndDistributedSnapshot:
    def test_threads_is_null_where_it_is_ignored(self):
        users = BenchmarkConfig(url="http://h/", connections=1, users=2, duration=1.0, threads=3)
        assert build_results_dict(_stats(), 1.0, 2, users)["config"]["threads"] is None
        plain = BenchmarkConfig(url="http://h/", connections=1, duration=1.0, threads=3)
        assert build_results_dict(_stats(), 1.0, 1, plain)["config"]["threads"] == 3

    def test_compare_skips_a_null_threads(self):
        assert config_differences({"config": {"threads": None}}, {"config": {"threads": 4}}) == []
        assert config_differences({"config": {"threads": 4}}, {"config": {"threads": None}}) == []

    def test_master_snapshot_records_the_run_threads_and_timeout(self, tmp_path):
        import asyncio

        from pywrkr.distributed import run_master, run_worker_node

        port = socket.socket()
        port.bind(("127.0.0.1", 0))
        master_port = port.getsockname()[1]
        port.close()
        out = tmp_path / "m.json"
        with CollectorReceiver() as server:
            config = BenchmarkConfig(
                url=f"{server.url}/",
                connections=1,
                duration=1.0,
                threads=1,
                timeout_sec=5.0,
                json_output=str(out),
            )

            async def go():
                ready = asyncio.Event()
                master = asyncio.create_task(
                    run_master(config, "127.0.0.1", master_port, 1, ready=ready)
                )
                await asyncio.wait_for(ready.wait(), timeout=10)
                await run_worker_node("127.0.0.1", master_port)
                await master

            asyncio.run(go())
        cfg = json.loads(out.read_text())["config"]
        assert cfg["threads"] == 1
        assert cfg["timeout_sec"] == 5.0


def test_autofind_json_carries_version_and_start(tmp_path):
    from pywrkr.config import AutofindConfig
    from pywrkr.workers import _write_autofind_json

    path = tmp_path / "a.json"
    _write_autofind_json(
        AutofindConfig(url="http://h/", json_output=str(path)),
        [],
        None,
        "2026-12-13T10:00:00+02:00",
    )
    data = json.loads(path.read_text())
    assert data["pywrkr_version"] == pywrkr.__version__
    assert data["started_at"] == "2026-12-13T10:00:00+02:00"
