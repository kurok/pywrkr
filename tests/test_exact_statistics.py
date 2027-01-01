"""Statistics of runs that outgrow their latency reservoir (#696, #697).

The reservoir keeps a random sample, which is enough for percentiles. The
extremes, the mean and the connection counts must cover every request, and the
size of a result must not depend on the length of the run.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import math
import statistics
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr import config as cfg
from pywrkr import distributed as dist
from pywrkr.config import (
    _MAX_STEP_NAMES,
    DEFAULT_RESERVOIR_SIZE,
    STEP_RESERVOIR_SIZE,
    STEP_SAMPLE_BUDGET,
    BenchmarkConfig,
    BreakdownSampler,
    LatencyBreakdown,
    LatencySampler,
    ReservoirSampler,
    Scenario,
    ScenarioStep,
    WorkerStats,
    WsStats,
    bound_timeline,
    merge_reservoirs,
    merge_stats,
    step_sample_capacity,
)
from pywrkr.reporting import (
    LatencySummary,
    aggregate_breakdowns,
    build_results_dict,
    build_step_stats,
    evaluate_thresholds,
    generate_gatling_html_report,
    generate_html_report,
    latency_histogram,
    parse_threshold,
    print_results,
    write_csv_output,
    ws_results_section,
)
from pywrkr.workers import _record_step_latency, _record_step_request, run_benchmark
from pywrkr.workers import run_user_simulation as run_users

SEEN = 5_000
KEPT = 500
SLOW = 1.5
FAST = 0.001
USUAL = 0.002


def overfill(sampler, kept: list, dropped: list):
    """Fill *sampler* with *kept*, then offer *dropped*, none of which it keeps by chance."""
    assert len(kept) == sampler.capacity
    sampler.extend(kept)
    with patch("pywrkr.config.random.random", return_value=1 - 1e-9):
        sampler.extend(dropped)
    assert list(sampler) == kept
    return sampler


def full_sampler() -> LatencySampler:
    """A full reservoir that saw one slow and one fast request but kept neither."""
    dropped = [SLOW, FAST] + [USUAL] * (SEEN - KEPT - 2)
    return overfill(LatencySampler(KEPT), [USUAL] * KEPT, dropped)


def full_stats() -> WorkerStats:
    stats = WorkerStats()
    stats.total_requests = SEEN
    stats.status_codes[200] = SEEN
    stats.latencies = full_sampler()
    stats.step_latencies["home"] = full_sampler()
    stats.step_requests["home"] = SEEN
    return stats


EXACT_MEAN = (SLOW + FAST + USUAL * (SEEN - 2)) / SEEN
EXACT_STDEV = statistics.stdev([SLOW, FAST] + [USUAL] * (SEEN - 2))


# ---------------------------------------------------------------------------
# The samplers and their merge
# ---------------------------------------------------------------------------


def test_running_values_cover_every_latency() -> None:
    values = [i / 1000 for i in range(1, 1001)]
    for capacity in (10, 1000, 2000):  # overfull, exactly full, not full
        sampler = LatencySampler(capacity, values)
        assert (len(sampler), sampler.total_seen) == (min(capacity, 1000), 1000)
        totals = sampler.totals()
        assert (totals.low, totals.high) == (0.001, 1.0)
        assert totals.total == pytest.approx(500.5)
        assert totals.squares == pytest.approx(sum(x * x for x in values))


def test_non_finite_latencies_are_not_extremes() -> None:
    values = [0.2, math.inf, -math.inf, math.nan, 0.1]
    for capacity in (1, 10):
        totals = LatencySampler(capacity, values).totals()
        assert (totals.low, totals.high) == (0.1, 0.2)


def test_equal_samples_with_other_totals_are_not_equal() -> None:
    def latencies(high: float) -> cfg.LatencySampler:
        sampler = cfg.LatencySampler.from_list([0.1, 0.2], 2, total_seen=9)
        sampler.set_totals([cfg.LatencyTotals(0.1, high, 2.0, 1.0)])
        return sampler

    def breakdowns(new: int) -> cfg.BreakdownSampler:
        kept = [cfg.LatencyBreakdown(ttfb=0.1, is_reused=True)] * 2
        sampler = cfg.BreakdownSampler.from_list(kept, 2, total_seen=9)
        sampler.set_totals([sampler.totals()._replace(new_connections=new)])
        return sampler

    assert latencies(0.5) == latencies(0.5)
    assert not latencies(0.5) == latencies(0.9)
    assert breakdowns(3) == breakdowns(3)
    assert not breakdowns(3) == breakdowns(4)
    # A plain list still compares by its values.
    assert latencies(0.5) == [0.1, 0.2]


def test_worker_stats_fields_are_still_reservoir_samplers() -> None:
    stats = WorkerStats()
    for samples in (stats.latencies, stats.breakdowns, stats.step_latencies["s"]):
        assert isinstance(samples, ReservoirSampler)


@pytest.mark.parametrize("connections", [3, 30])
def test_merging_full_reservoirs_gives_a_full_reservoir(connections: int) -> None:
    """Rounding every share left it short, and the master then refused the result."""
    sources = [ReservoirSampler.from_list([0.1] * 40_000) for _ in range(connections)]
    merged = merge_reservoirs(sources, DEFAULT_RESERVOIR_SIZE)
    assert len(merged) == DEFAULT_RESERVOIR_SIZE
    assert merged.total_seen == sum(s.total_seen for s in sources)


def test_merge_weights_sources_with_smaller_reservoirs() -> None:
    """A source that kept 1% of its latencies must not lose to one that kept all."""
    busy = LatencySampler.from_list([1.0] * 1_000, 1_000, total_seen=100_000)
    quiet = LatencySampler.from_list([2.0] * 1_000, 1_000)
    merged = merge_reservoirs([busy, quiet], 50_000, LatencySampler)
    assert merged.total_seen == 101_000
    assert len(merged) >= 1_000
    assert merged.count(2.0) / len(merged) == pytest.approx(1 / 101, abs=0.002)


def test_merge_adds_the_running_values() -> None:
    merged = merge_stats([full_stats(), WorkerStats(), full_stats()])
    for samples in (merged.latencies, merged.step_latencies["home"]):
        assert isinstance(samples, LatencySampler)
        totals = samples.totals()
        assert (totals.low, totals.high) == (FAST, SLOW)
        assert samples.total_seen == 2 * SEEN
        assert totals.total == pytest.approx(2 * SEEN * EXACT_MEAN)


def test_a_merge_that_drops_samples_keeps_their_totals() -> None:
    """Nothing was dropped before this merge: its own subsampling must count too."""
    first = LatencySampler(100, [SLOW] + [USUAL] * 99)
    second = LatencySampler(100, [FAST] * 100)
    merged = merge_reservoirs([first, second], 10, LatencySampler)
    assert (len(merged), merged.total_seen) == (10, 200)
    totals = merged.totals()
    assert (totals.low, totals.high) == (FAST, SLOW)
    assert totals.total == pytest.approx(sum(first) + sum(second))
    new = BreakdownSampler(100, [breakdown(reused=i > 6) for i in range(100)])
    merged = merge_reservoirs([new, new], 10, BreakdownSampler)
    assert merged.totals().new_connections == 14


def test_plain_lists_from_library_users_still_merge() -> None:
    stats = WorkerStats()
    stats.latencies = [0.1, 0.3]  # type: ignore[assignment]
    stats.step_latencies["s"] = [0.2, 0.4]
    merged = merge_stats([stats])
    assert merged.step_latencies["s"] == [0.2, 0.4]
    summary = LatencySummary(merged.latencies)
    assert (summary.min, summary.max, summary.mean) == (0.1, 0.3, 0.2)


# ---------------------------------------------------------------------------
# The size of a result
# ---------------------------------------------------------------------------


def step_run(steps: int, per_step: int, connections: int = 4) -> WorkerStats:
    """The merged statistics of a scenario run, recorded as the workers do."""
    all_stats = [WorkerStats() for _ in range(connections)]
    for stats in all_stats:
        for name in (f"step-{i}" for i in range(steps)):
            for k in range(per_step // connections):
                latency = 0.001 + (k * 7919 % 1000) / 999_983
                stats.total_requests += 1
                stats.latencies.append(latency)
                _record_step_request(stats, name)
                _record_step_latency(stats, name, latency)
    return merge_stats(all_stats)


def test_step_samples_do_not_grow_with_the_run() -> None:
    stats = WorkerStats()
    for i in range(3 * STEP_RESERVOIR_SIZE):
        _record_step_latency(stats, "home", i / 1e6)
    samples = stats.step_latencies["home"]
    assert len(samples) == STEP_RESERVOIR_SIZE
    assert samples.total_seen == 3 * STEP_RESERVOIR_SIZE  # type: ignore[attr-defined]


def test_result_message_of_a_long_scenario_fits_a_scaled_down_limit() -> None:
    """The limit scaled from 256 to 4 MiB: 400,000 steps were a 10 MB message."""
    stats = step_run(steps=2, per_step=200_000, connections=8)

    async def round_trip() -> dict:
        frame = json.dumps({"type": "result", "stats": dist._serialize_stats(stats)}).encode()
        reader = asyncio.StreamReader()
        reader.feed_data(len(frame).to_bytes(4, "big") + frame)
        return await dist._recv_msg(reader, max_bytes=4 * 1024 * 1024)

    back = merge_stats([dist._deserialize_stats(asyncio.run(round_trip())["stats"])])
    blocks = build_step_stats(back, 10.0)
    assert {name: b["count"] for name, b in blocks.items()} == {
        "step-0": 200_000,
        "step-1": 200_000,
    }
    assert blocks == build_step_stats(stats, 10.0)


def test_step_samples_are_bounded_for_any_number_of_steps() -> None:
    assert step_sample_capacity(1) == STEP_SAMPLE_BUDGET
    # Never below the 10,000 that p99.99 needs.
    assert step_sample_capacity(_MAX_STEP_NAMES + 1) == STEP_RESERVOIR_SIZE == 10_000
    # 26 bytes is more than a latency can take on the wire; the rest of a result
    # (whole-run samples, breakdowns, timeline) is under 64 MiB.
    worst = (_MAX_STEP_NAMES + 1) * step_sample_capacity(_MAX_STEP_NAMES + 1) * 26
    assert worst < dist._MAX_MESSAGE_BYTES - 64 * 1024 * 1024


def test_a_merge_shares_the_budget_between_many_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "STEP_RESERVOIR_SIZE", 10)
    monkeypatch.setattr(cfg, "STEP_SAMPLE_BUDGET", 80)
    few, many = step_run(2, 400), step_run(100, 400)
    assert [len(v) for v in few.step_latencies.values()] == [40, 40]
    assert [len(v) for v in many.step_latencies.values()] == [10] * 100
    assert all(block["count"] == 400 for block in build_step_stats(many, 1.0).values())


def test_timeline_is_summed_per_second_only_above_the_limit() -> None:
    timeline = [(second + conn / 100, 5) for conn in range(10) for second in range(20)]
    assert bound_timeline(timeline, limit=200) is timeline
    assert bound_timeline(timeline, limit=199) == [(float(s), 50) for s in range(20)]
    coarse = bound_timeline(timeline, limit=6)
    assert coarse == [(0.0, 200), (4.0, 200), (8.0, 200), (12.0, 200), (16.0, 200)]


def test_merge_bounds_the_timeline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg.bound_timeline, "__defaults__", (50,))
    all_stats = []
    for _ in range(10):
        stats = WorkerStats()
        stats.rps_timeline = [(100.0 + s, 3) for s in range(30)]
        all_stats.append(stats)
    merged = merge_stats(all_stats)
    assert len(merged.rps_timeline) == 30
    assert sum(count for _, count in merged.rps_timeline) == 900


# ---------------------------------------------------------------------------
# Every consumer reads the exact values
# ---------------------------------------------------------------------------


def threshold_actual(stats: WorkerStats, expression: str) -> tuple[float | None, bool]:
    _, actual, passed = evaluate_thresholds([parse_threshold(expression)], stats, 10.0)[0]
    return actual, passed


@pytest.mark.parametrize("prefix", ["", "step:home "])
def test_threshold_gates_see_the_slowest_request(prefix: str) -> None:
    stats = full_stats()
    assert threshold_actual(stats, f"{prefix}max_latency < 500ms") == (SLOW, False)
    assert threshold_actual(stats, f"{prefix}min_latency < 1500us") == (FAST, True)
    mean, _ = threshold_actual(stats, f"{prefix}avg_latency < 1s")
    assert mean == pytest.approx(EXACT_MEAN, rel=1e-9)
    if not prefix:  # not a metric of the step form
        stdev, _ = threshold_actual(stats, "stdev_latency < 1s")
        assert stdev == pytest.approx(EXACT_STDEV, rel=1e-6)


def test_results_dict_has_the_exact_values() -> None:
    result = build_results_dict(full_stats(), 10.0, 1)
    for block in (result["latency"], result["step_stats"]["home"]):
        assert (block["min"], block["max"], block["median"]) == (FAST, SLOW, USUAL)
        assert block["mean"] == pytest.approx(EXACT_MEAN, rel=1e-9)
        assert block["stdev"] == pytest.approx(EXACT_STDEV, rel=1e-6)
    assert result["step_stats"]["home"]["count"] == SEEN
    # A Latency of the Python API is built from exactly these keys.
    assert set(result["latency"]) == {"min", "max", "mean", "median", "stdev"}


def test_a_complete_sample_gives_the_same_numbers_as_before() -> None:
    values = [0.1, 0.2, 0.4, 0.8]
    summary = LatencySummary(LatencySampler(10, values))
    assert (summary.min, summary.max) == (0.1, 0.8)
    assert summary.mean == statistics.mean(values)
    assert summary.stdev == statistics.stdev(values)


def test_mean_of_equal_latencies_stays_between_min_and_max() -> None:
    summary = LatencySummary(LatencySampler(10, [0.1] * 1_000))
    assert summary.min <= summary.mean <= summary.max
    assert summary.stdev == pytest.approx(0.0, abs=1e-6)


def test_terminal_report_agrees_with_itself() -> None:
    out = io.StringIO()
    config = BenchmarkConfig(url="http://127.0.0.1/", num_requests=SEEN)
    print_results(full_stats(), 10.0, 1, 0.0, config, file=out)
    lines = [line.split() for line in out.getvalue().splitlines()]
    assert ["Max:", "1.50s"] in lines
    assert ["100%", "1.50s"] in lines
    assert next(line for line in lines if line[:1] == ["home"])[-1] == "1.50s"
    assert "estimated from 500 samples" in out.getvalue()


def test_histogram_counts_add_up_to_the_requests() -> None:
    low, width, counts = latency_histogram(LatencySummary(full_sampler()), 20) or (0, 0, [])
    assert (low, low + 20 * width) == (FAST, pytest.approx(SLOW))
    assert sum(counts) == SEEN
    assert counts[-1] == 1


def test_html_reports_show_the_exact_maximum_and_say_what_is_estimated() -> None:
    stats = full_stats()
    config = BenchmarkConfig(url="http://127.0.0.1/", num_requests=SEEN)
    html = generate_gatling_html_report(stats, 10.0, 1, config)
    assert "1.50s" in html
    assert "Count (estimated from 500 samples)" in html
    assert "<td>1.5</td>" in generate_html_report(stats, 10.0, 1)
    stats.latencies = LatencySampler(10, [0.1, 0.2])
    assert "estimated" not in generate_gatling_html_report(stats, 10.0, 1, config)


def test_csv_ends_with_the_slowest_request(tmp_path) -> None:
    path = tmp_path / "out.csv"
    write_csv_output(str(path), full_stats())
    rows = list(csv.reader(path.open()))
    assert rows[-1] == ["100", "1500.0"]


def test_websocket_section_counts_every_sample() -> None:
    ws = WsStats(rtt_latencies=full_sampler())
    rtt = ws_results_section(ws, 10.0)["rtt"]
    assert (rtt["count"], rtt["min"], rtt["max"]) == (SEEN, FAST, SLOW)


def breakdown(slow: bool = False, reused: bool = True) -> LatencyBreakdown:
    return LatencyBreakdown(
        connect=0.0 if reused else 0.004, ttfb=1.0 if slow else 0.002, is_reused=reused
    )


def full_breakdowns() -> BreakdownSampler:
    """100 connections of 10 requests, of which only reused ones stay in the sample."""
    dropped = [breakdown(slow=i == 500, reused=i >= 100) for i in range(950)]
    return overfill(BreakdownSampler(50), [breakdown()] * 50, dropped)


def test_breakdown_counts_and_extremes_cover_every_request() -> None:
    agg = aggregate_breakdowns(full_breakdowns())
    assert (agg["new_connections"], agg["reused_connections"]) == (100, 900)
    assert (agg["ttfb"]["max"], agg["total"]["max"]) == (1.0, 1.0)
    assert (agg["connect"]["min"], agg["connect"]["max"]) == (0.0, 0.004)
    assert agg["total"]["count"] == 1_000


def test_an_unmeasured_phase_does_not_become_a_minimum_of_zero() -> None:
    measured = LatencyBreakdown(ttfb=0.1, transfer=0.2)
    unmeasured = LatencyBreakdown(ttfb=0.1, available=("ttfb", "total"))
    sampler = overfill(BreakdownSampler(1), [measured], [unmeasured])
    assert aggregate_breakdowns(sampler)["transfer"]["min"] == 0.2


# ---------------------------------------------------------------------------
# Real runs with small reservoirs
# ---------------------------------------------------------------------------

SLEEP = 0.4


def run_with_small_reservoirs(monkeypatch, mode: str) -> tuple[WorkerStats, int, int]:
    """Run *mode* against a server whose tenth request is slow.

    Returns the merged statistics, the requests and the connections it served.
    """
    monkeypatch.setattr(cfg, "DEFAULT_RESERVOIR_SIZE", 20)
    monkeypatch.setattr(cfg, "STEP_RESERVOIR_SIZE", 20)
    monkeypatch.setattr(cfg, "STEP_SAMPLE_BUDGET", 20)
    served = 0
    # The transports themselves: the client can get the port of a closed connection again.
    connections = set()

    async def handler(request: web.Request) -> web.Response:
        nonlocal served
        served += 1
        assert request.transport is not None
        connections.add(request.transport)
        if served == 10:
            await asyncio.sleep(SLEEP)
        response = web.Response(text="ok")
        if served % 5 == 0:
            response.force_close()
        return response

    async def main() -> WorkerStats:
        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app, host="127.0.0.1") as server:
            config = BenchmarkConfig(
                url=str(server.make_url("/")),
                connections=2,
                duration=None,
                num_requests=300,
                latency_breakdown=True,
                _quiet=True,
            )
            if mode == "scenario":
                config.scenario = Scenario(steps=[ScenarioStep(path="/", name="home")])
            if mode == "users":
                config.users, config.duration, config.num_requests = 2, 3.0, None
                config.think_time = 0.002
                stats, _ = await run_users(config)
            else:
                stats, _ = await run_benchmark(config)
            return stats

    return asyncio.run(main()), served, len(connections)


@pytest.mark.parametrize("mode", ["requests", "scenario", "users"])
def test_a_real_run_reports_what_the_server_saw(monkeypatch, mode: str) -> None:
    stats, served, connections = run_with_small_reservoirs(monkeypatch, mode)
    assert len(stats.latencies) <= 20 < stats.total_requests
    result = build_results_dict(stats, 1.0, 2)
    assert result["latency"]["max"] >= SLEEP * 0.9
    assert result["latency_breakdown"]["total"]["max"] >= SLEEP * 0.9
    if mode != "users":  # a user run can cut requests off at its deadline
        breakdowns = result["latency_breakdown"]
        assert breakdowns["new_connections"] == connections
        assert breakdowns["new_connections"] + breakdowns["reused_connections"] == served
    if mode == "scenario":
        assert len(stats.step_latencies["home"]) <= 20
        assert result["step_stats"]["home"]["max"] == result["latency"]["max"]


# ---------------------------------------------------------------------------
# The distributed protocol
# ---------------------------------------------------------------------------


def big_stats() -> WorkerStats:
    """Real reservoir sizes, twice as many requests, and a slow one not kept."""
    stats = WorkerStats()
    stats.total_requests = 2 * DEFAULT_RESERVOIR_SIZE
    for samples in (stats.latencies, stats.step_latencies["home"]):
        size = samples.capacity  # type: ignore[attr-defined]
        overfill(samples, [USUAL] * size, [SLOW, FAST] + [0.003] * (size - 2))
    stats.step_requests["home"] = 2 * STEP_RESERVOIR_SIZE
    dropped = [breakdown(slow=i == 0, reused=i >= 2_000) for i in range(DEFAULT_RESERVOIR_SIZE)]
    overfill(stats.breakdowns, [breakdown()] * DEFAULT_RESERVOIR_SIZE, dropped)
    stats.ws = WsStats(rtt_latencies=stats.latencies)
    return stats


@pytest.fixture(scope="module")
def big_wire() -> str:
    return json.dumps(dist._serialize_stats(big_stats()))


def test_exact_values_survive_the_wire(big_wire: str) -> None:
    merged = merge_stats([dist._deserialize_stats(json.loads(big_wire))])
    result = build_results_dict(merged, 10.0, 1)
    assert result == build_results_dict(big_stats(), 10.0, 1)
    assert result["latency"]["max"] == result["step_stats"]["home"]["max"] == SLOW
    assert result["websocket"]["rtt"]["max"] == SLOW
    assert result["latency_breakdown"]["new_connections"] == 2_000


def test_an_older_worker_is_estimated_from_its_sample(big_wire: str) -> None:
    """A 6.0.0 worker sends neither running values nor the volume of a step."""
    wire = json.loads(big_wire)
    for key in [k for k in wire if k.endswith("_running")] + ["step_latencies_total_seen"]:
        del wire[key]
    wire["step_latencies"] = {"home": [SLOW] + [FAST] * 150_000 + [USUAL] * 150_000}
    del wire["step_requests"]
    merged = merge_stats([dist._deserialize_stats(wire), full_stats()])
    # Its own slowest request is lost, but nothing that anyone reported is.
    assert merged.latencies.total_seen == 2 * DEFAULT_RESERVOIR_SIZE + SEEN
    summary = LatencySummary(merged.latencies)
    assert (summary.min, summary.max) == (FAST, SLOW)
    home = merged.step_latencies["home"]
    assert merged.step_requests["home"] == 300_001 + SEEN
    assert len(home) <= STEP_SAMPLE_BUDGET
    # Sampled from the whole list: the first 100,000 are all FAST.
    assert home.count(USUAL) / len(home) == pytest.approx(0.5, abs=0.05)
    assert build_step_stats(merged, 1.0)["home"]["max"] == SLOW


def test_an_older_worker_with_a_reservoir_short_by_rounding_is_accepted() -> None:
    kept = DEFAULT_RESERVOIR_SIZE - 13
    stats = dist._deserialize_stats(
        {"latencies": [0.1] * kept, "latencies_total_seen": 300_000, "total_requests": 300_000}
    )
    assert (len(stats.latencies), stats.latencies.total_seen) == (kept, 300_000)


def test_an_older_master_can_read_a_new_result(big_wire: str) -> None:
    """What 6.0.0 checks: a full reservoir, and lists of numbers per step."""
    wire = json.loads(big_wire)
    assert len(wire["latencies"]) == DEFAULT_RESERVOIR_SIZE
    assert len(wire["breakdowns"]) == DEFAULT_RESERVOIR_SIZE
    assert all(isinstance(x, float) for x in wire["step_latencies"]["home"])


RUNNING = {"min": 0.1, "max": 0.3, "sum": 0.6, "sum_squares": 0.14}
SMALL = {"latencies": [0.1, 0.2, 0.3], "latencies_running": RUNNING}


def small(**changes: object) -> dict:
    return {**SMALL, "latencies_running": {**RUNNING, **changes}}


def test_small_payload_is_valid() -> None:
    assert dist._deserialize_stats(small()).latencies.totals().high == 0.3


@pytest.mark.parametrize(
    "payload",
    [
        {**SMALL, "latencies_running": [1]},
        small(max="x"),
        small(max=True),
        small(max=math.inf),
        small(max=math.nan),
        small(max=2**60),
        small(min=-0.1),
        small(min=None),
        small(min=None, max=None),
        small(min=0.4),  # above max
        small(max=0.25),  # a sample is outside
        small(min=0.15),
        small(max=9.0),  # nothing was dropped, so 9 s must be in the list
        small(sum="x"),
        small(sum_squares=-1),
        {"latencies": [], "latencies_running": RUNNING},
        {"step_latencies": {"s": [0.1]}, "step_latencies_running": {"s": RUNNING}},
        {"step_latencies": {"s": [0.1]}, "step_latencies_running": [1]},
        {"step_latencies": {"s": [0.1]}, "step_latencies_total_seen": {"s": 2**53}},
        {"step_latencies": {"s": [0.1]}, "step_latencies_total_seen": {"s": 0}},
        {"step_latencies": {"s": [0.1]}, "step_latencies_total_seen": {"s": "x"}},
        {"ws": {"rtt_latencies": [0.1], "rtt_latencies_running": RUNNING}},
        {"breakdowns": [{}], "breakdowns_running": [1]},
        {"breakdowns": [{}], "breakdowns_running": {"new_connections": 0}},
        {"breakdowns": [{}], "breakdowns_running": {"new_connections": 5}},
        {"breakdowns": [], "breakdowns_running": {"min": {"bogus": 0}, "max": {"bogus": 1}}},
        {"breakdowns": [], "breakdowns_running": {"min": {"dns": 1}, "max": {"dns": 0}}},
        {"breakdowns": [], "breakdowns_running": {"min": {"dns": 1}, "max": {}}},
        {"breakdowns": [{}], "breakdowns_running": {"new_connections": 1}},  # no phases
    ],
)
def test_running_values_that_do_not_fit_are_refused(payload: dict) -> None:
    with pytest.raises(ValueError, match="running|total_seen"):
        dist._deserialize_stats(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sum", 0.0),  # below the number of requests times min
        ("sum", 1e9),  # above the number of requests times max
        ("sum_squares", 0.0),  # below sum^2 / n
        ("sum_squares", 1e9),  # above sum * max
        ("max", USUAL / 2),
        ("min", USUAL * 2),
    ],
)
def test_impossible_sums_of_a_full_reservoir_are_refused(
    big_wire: str, field: str, value: float
) -> None:
    wire = json.loads(big_wire)
    wire["latencies_running"][field] = value
    with pytest.raises(ValueError, match="latencies_running"):
        dist._deserialize_stats(wire)


def test_connection_count_of_a_full_reservoir_must_fit_its_samples(big_wire: str) -> None:
    wire = json.loads(big_wire)
    # Every sample is a reused connection, so at most the unsent half is new.
    wire["breakdowns_running"]["new_connections"] = DEFAULT_RESERVOIR_SIZE + 1
    with pytest.raises(ValueError, match="new_connections"):
        dist._deserialize_stats(wire)
