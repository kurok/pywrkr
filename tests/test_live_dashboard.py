"""Render the progress totals a benchmark will actually run against."""

import asyncio
import io
from types import SimpleNamespace

import pytest

from pywrkr import workers
from pywrkr.config import BenchmarkConfig, WorkerStats


@pytest.fixture
def dashboard_console(monkeypatch):
    pytest.importorskip("rich")
    from rich.console import Console

    monkeypatch.setattr(workers, "time", SimpleNamespace(monotonic=lambda: 15.0))
    output = io.StringIO()
    console = Console(file=output, width=100)
    monkeypatch.setattr("rich.live.get_console", lambda: console)
    return console, output


@pytest.mark.parametrize(
    ("configured", "target", "percent"), [(None, "60.0", "25.0%"), (30.0, "30.0", "50.0%")]
)
def test_live_dashboard_uses_effective_duration_in_user_mode(
    dashboard_console, configured, target, percent
):
    console, output = dashboard_console
    config = BenchmarkConfig(url="http://h.test/", users=10, duration=configured)

    dashboard = workers.LiveDashboard([WorkerStats()], config, start_time=0.0)
    console.print(dashboard._build_display())

    shown = output.getvalue()
    assert f"10 users, {target}s duration" in shown
    assert f"Elapsed: 15.0s / {target}s" in shown
    assert "[█" in shown
    assert percent in shown
    assert config.duration == configured


def test_live_dashboard_progress_task_uses_supplied_duration(dashboard_console):
    _, output = dashboard_console
    config = BenchmarkConfig(url="http://h.test/", users=10, duration=120.0, live_dashboard=True)

    async def run():
        stop = asyncio.Event()
        stop.set()
        await workers._create_progress_task(config, [WorkerStats()], 0.0, stop, duration=60.0)

    asyncio.run(run())

    shown = output.getvalue()
    assert "10 users, 60.0s duration" in shown
    assert "Elapsed: 15.0s / 60.0s" in shown
    assert "25.0%" in shown
    assert config.duration == 120.0


def test_live_dashboard_preserves_request_count_progress(dashboard_console):
    console, output = dashboard_console
    config = BenchmarkConfig(url="http://h.test/", num_requests=100, duration=None)
    stats = WorkerStats(total_requests=25)

    dashboard = workers.LiveDashboard([stats], config, start_time=0.0)
    console.print(dashboard._build_display())

    shown = output.getvalue()
    assert "100 requests" in shown
    assert "Progress: 25/100" in shown
    assert "25.0%" in shown
