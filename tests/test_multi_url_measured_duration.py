"""A --url-file endpoint's rates use the benchmark's measured duration (#413)."""

import asyncio
import io
import time
from unittest.mock import patch

import pytest
from aiohttp import web

from pywrkr.config import BenchmarkConfig, Threshold
from pywrkr.multi_url import MultiUrlResult, UrlEntry, run_multi_url
from pywrkr.reporting import build_multi_url_json, print_multi_url_summary
from pywrkr.workers import WorkerStats

SLOW_EXPORT = 0.5
DURATION = 1.0


async def _run_with_slow_export():
    async def ok(_request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/a", ok)
    app.router.add_get("/b", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"

    def slow_exports(*args, **kwargs):
        time.sleep(SLOW_EXPORT)
        return []

    config = BenchmarkConfig(
        url="placeholder",
        duration=DURATION,
        connections=2,
        threads=1,
        thresholds=[Threshold("rps", ">", 1.0, "rps > 1")],
        _quiet=True,
    )
    entries = [UrlEntry(url=f"{base}/a", method="GET"), UrlEntry(url=f"{base}/b", method="GET")]
    try:
        with patch("pywrkr.run_lifecycle.run_observability_exports", slow_exports):
            results = await run_multi_url(entries, config)
    finally:
        await runner.cleanup()
    return results, config


class TestMeasuredDuration:
    def test_endpoint_rates_use_measured_duration_not_wall_time(self):
        results, config = asyncio.run(_run_with_slow_export())
        data = build_multi_url_json(results, config=config)
        assert len(data["endpoints"]) == 2
        for r, ep in zip(results, data["endpoints"]):
            assert r.measured_duration is not None
            # The slow export is in the wall time but not in the measured one.
            assert r.duration >= r.measured_duration + SLOW_EXPORT * 0.9
            assert ep["duration_sec"] == pytest.approx(r.measured_duration, abs=0.001)
            assert abs(ep["duration_sec"] - DURATION) < SLOW_EXPORT * 0.5
            (verdict,) = ep["thresholds"]
            assert ep["requests_per_sec"] == pytest.approx(verdict["actual"], abs=0.01)

    def test_summary_table_rps_matches_json(self):
        results, config = asyncio.run(_run_with_slow_export())
        data = build_multi_url_json(results, config=config)
        out = io.StringIO()
        print_multi_url_summary(results, file=out)
        rows = [ln for ln in out.getvalue().splitlines() if "127.0.0.1" in ln]
        assert len(rows) == 2
        for row, r, ep in zip(rows, results, data["endpoints"]):
            shown = float(row.split()[-6].replace(",", ""))
            assert abs(shown - ep["requests_per_sec"]) <= 0.06
            # Against the measured duration, so wall time (slow export) fails.
            expected = r.stats.total_requests / r.measured_duration
            assert shown == pytest.approx(expected, abs=0.06)

    def test_hand_built_result_falls_back_to_duration(self):
        stats = WorkerStats()
        stats.total_requests = 100
        r = MultiUrlResult(url="http://h/x", method="GET", stats=stats, duration=4.0, exit_code=0)
        assert r.measured_duration is None
        ep = build_multi_url_json([r])["endpoints"][0]
        assert ep["duration_sec"] == 4.0
        assert ep["requests_per_sec"] == 25.0

    def test_measured_duration_wins_over_wall_time(self):
        stats = WorkerStats()
        stats.total_requests = 100
        r = MultiUrlResult(
            url="http://h/x",
            method="GET",
            stats=stats,
            duration=5.0,
            exit_code=0,
            measured_duration=4.0,
        )
        ep = build_multi_url_json([r])["endpoints"][0]
        assert ep["duration_sec"] == 4.0
        assert ep["requests_per_sec"] == 25.0
