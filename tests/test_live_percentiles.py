"""The live dashboard looks at a bounded number of latencies per refresh (#712)."""

import asyncio
import random
from unittest.mock import patch

import pytest

from pywrkr import workers
from pywrkr.config import BenchmarkConfig, WorkerStats


def _dashboard(*latencies):
    stats = [WorkerStats() for _ in latencies]
    for ws, values in zip(stats, latencies):
        ws.latencies.extend(values)
    return workers.LiveDashboard(stats, BenchmarkConfig(url="http://h/"), 0.0)


def _sampled(dashboard):
    """The latencies that one refresh works on."""
    with patch.object(workers, "compute_percentiles", side_effect=list) as compute:
        dashboard._sample_percentiles()
    return compute.call_args.args[0]


def test_a_short_run_uses_every_latency():
    assert sorted(_sampled(_dashboard([0.3, 0.1], [], [0.2]))) == [0.1, 0.2, 0.3]
    assert _dashboard([], [])._sample_percentiles() is None


@pytest.mark.parametrize("count", [3_000, 30_000])
def test_the_sample_does_not_grow_with_the_run(count):
    sample = _sampled(_dashboard(*[[0.1] * count] * 4))
    assert len(sample) == pytest.approx(workers._LIVE_SAMPLES, abs=4)


def test_many_connections_with_few_requests_are_all_represented():
    sample = _sampled(_dashboard(*[[0.1]] * 20_000))
    assert len(sample) == pytest.approx(workers._LIVE_SAMPLES, rel=0.1)


def test_each_connection_counts_by_its_requests():
    """A reservoir that is full holds fewer latencies than the connection had."""
    dashboard = _dashboard([0.001] * 9_000, [1.0] * 9_000)
    dashboard.all_stats[0].latencies.total_seen = 81_000
    slow = sum(value == 1.0 for value in _sampled(dashboard))
    assert slow == pytest.approx(workers._LIVE_SAMPLES / 10, abs=1)


def test_the_percentiles_are_close_to_the_exact_ones():
    values = [random.random() for _ in range(40_000)]
    shown = dict(_dashboard(values[:10_000], values[10_000:])._sample_percentiles())
    for percent in (50, 95, 99):
        assert shown[percent] == pytest.approx(percent / 100, abs=0.05)


@pytest.mark.skipif(not workers.RICH_AVAILABLE, reason="rich not installed")
def test_a_refresh_starts_no_thread():
    async def main():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.7, stop.set)
        with patch("asyncio.to_thread", side_effect=AssertionError("a thread was used")):
            await _dashboard([0.1]).run(stop)

    asyncio.run(main())


@pytest.mark.skipif(not workers.RICH_AVAILABLE, reason="rich not installed")
def test_the_first_panel_is_drawn_before_the_clock_starts():
    build = workers.LiveDashboard._build_display
    with patch.object(workers.LiveDashboard, "_build_display", autospec=True) as spy:
        spy.side_effect = build
        workers.LiveDashboard.warm_up(BenchmarkConfig(url="http://h/", live_dashboard=True))
        assert spy.call_count == 1
        workers.LiveDashboard.warm_up(BenchmarkConfig(url="http://h/"))
        assert spy.call_count == 1

    async def runs():
        for run, users in ((workers.run_benchmark, None), (workers.run_user_simulation, 1)):
            config = BenchmarkConfig(url="http://h/", live_dashboard=True, users=users)
            with (
                patch.object(workers.LiveDashboard, "warm_up", side_effect=InterruptedError),
                patch.object(workers, "started_at_now", side_effect=AssertionError("too late")),
                pytest.raises(InterruptedError),
            ):
                await run(config, install_signal_handlers=False)

    asyncio.run(runs())
