"""A worker's duration and timeline timestamps must not size master allocations.

One admitted (or on-path) worker sends a ``result`` frame; whatever it says must
not set the length of ``rps_per_second``, the number of console timeline lines,
or crash the report. The honest worker's results are always kept.
"""

import asyncio
import contextlib
import io
import json
import logging
import math
import socket

import pytest

import pywrkr.config as config_mod
import pywrkr.distributed as dist
import pywrkr.reporting as reporting

BUDGET = 600.0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _worker(port: int, rogue: tuple | None) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        await dist._recv_msg(reader)
        stats = config_mod.WorkerStats()
        stats.total_requests = 5
        data = dist._serialize_stats(stats)
        duration = 1.0
        if rogue is not None:
            kind, value = rogue
            if kind == "duration":
                data["rps_per_second"] = []
                duration = value
            elif kind == "counts":
                data["rps_per_second"] = value
            else:
                data["rps_timeline"] = value
                data.pop("rps_per_second", None)
        await dist._send_msg(writer, {"type": "result", "stats": data, "duration": duration})
    finally:
        writer.close()


def _run_master(cfg, rogue):
    """Run a master with one honest and one rogue worker; return (result, console)."""

    async def go():
        port = _free_port()
        ready = asyncio.Event()
        master = asyncio.create_task(dist.run_master(cfg, "127.0.0.1", port, 2, ready=ready))
        await asyncio.wait_for(ready.wait(), 10)
        workers = [
            asyncio.create_task(_worker(port, None)),
            asyncio.create_task(_worker(port, rogue)),
        ]
        try:
            return await asyncio.wait_for(master, 30)
        finally:
            await asyncio.gather(*workers, return_exceptions=True)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = asyncio.run(go())
    return result, buf.getvalue()


def _cfg(mode: str, tmp_path):
    out = str(tmp_path / "out.json")
    if mode == "n":
        return config_mod.BenchmarkConfig(
            url="http://127.0.0.1:9/",
            connections=2,
            num_requests=5,
            duration=None,
            json_output=out,
        )
    return config_mod.BenchmarkConfig(
        url="http://127.0.0.1:9/", connections=2, duration=1, json_output=out
    )


def test_huge_duration_does_not_size_the_series(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    (stats, code), _ = _run_master(_cfg("n", tmp_path), ("duration", 1e6))
    assert len(stats.rps_per_second) <= 600
    assert stats.total_requests == 10
    assert "ignoring an invalid duration" in caplog.text


@pytest.mark.parametrize("mode", ["n", "d"])
def test_non_finite_duration_keeps_the_run(mode, tmp_path):
    result, _ = _run_master(_cfg(mode, tmp_path), ("duration", math.inf))
    assert result is not None
    assert result[0].total_requests == 10
    assert (tmp_path / "out.json").exists()
    json.loads((tmp_path / "out.json").read_text())


def test_reported_duration_rules():
    f = dist._reported_duration
    for bad in (None, True, "5", math.nan, math.inf, -math.inf, 0, -1, 601, 10**400):
        assert f(bad, BUDGET) is None, bad
    assert f(1.5, BUDGET) == 1.5
    assert f(600, BUDGET) == 600.0
    assert isinstance(f(600, BUDGET), float)


def test_timeline_span_is_bounded(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    (stats, _code), out = _run_master(_cfg("d", tmp_path), ("timeline", [[0, 1], [1e5, 1]]))
    assert "malformed result discarded" in caplog.text
    assert len(out.splitlines()) < 200
    assert stats.total_requests == 5


@pytest.mark.parametrize(
    "entry",
    [
        [1],
        [1, 2, 3],
        ["a", 1],
        [math.inf, 1],
        [10**400, 1],
        [0, 10**400],
        [0, -1],
        [True, 1],
        [0, 2**53 + 1],
    ],
)
def test_timeline_entries_are_validated(entry):
    with pytest.raises(ValueError):
        dist._deserialize_stats({"rps_timeline": [entry]})


def test_huge_int_timeline_time_keeps_the_run(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    (stats, _code), _ = _run_master(_cfg("d", tmp_path), ("timeline", [[0, 1], [10**400, 1]]))
    assert "malformed result discarded" in caplog.text
    assert stats.total_requests == 5


def test_timeline_accepts_large_monotonic_origin():
    ws = dist._deserialize_stats({"rps_timeline": [[9e6, 5], [9e6 + 1, 5]]}, max_span=600)
    assert len(ws.rps_timeline) == 2


def test_timeline_negative_origin_accepted():
    ws = dist._deserialize_stats({"rps_timeline": [[-5, 1], [-4, 1]]}, max_span=600)
    assert len(ws.rps_timeline) == 2


def test_timeline_span_over_budget_rejected():
    with pytest.raises(ValueError, match="spans"):
        dist._deserialize_stats({"rps_timeline": [[0, 1], [601, 1]]}, max_span=600)


def test_rps_per_second_length_bounded():
    with pytest.raises(ValueError):
        dist._deserialize_stats({"rps_per_second": [1] * 700}, max_span=600)
    ws = dist._deserialize_stats({"rps_per_second": [1] * 601}, max_span=600)
    assert len(ws.rps_per_second) == 601


def test_rps_per_second_count_bounded(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    with pytest.raises(ValueError):
        dist._deserialize_stats({"rps_per_second": [2**53 + 1]})

    # integration: the rogue result is discarded, the honest one is kept
    (stats, _code), _ = _run_master(_cfg("n", tmp_path), ("counts", [2**53 + 1]))
    assert "malformed result discarded" in caplog.text
    assert stats.total_requests == 5


def test_print_rps_timeline_rows_are_bounded():
    buf = io.StringIO()
    reporting.print_rps_timeline([(0, 1), (1e5, 7)], 0.0, 10.0, file=buf)
    lines = buf.getvalue().splitlines()
    assert len(lines) <= 12
    assert lines[-1].endswith("7.0 req/s")


@pytest.mark.parametrize("bad", [math.inf, -math.inf, math.nan, 0.0, -3.0])
def test_print_rps_timeline_nonfinite_duration(bad):
    buf = io.StringIO()
    reporting.print_rps_timeline([(0, 1), (5000, 7)], 0.0, bad, file=buf)
    lines = buf.getvalue().splitlines()
    assert len(lines) <= 42


@pytest.mark.parametrize("bad", [math.inf, math.nan])
def test_fit_rps_per_second_rejects_non_finite(bad):
    with pytest.raises(ValueError):
        config_mod.fit_rps_per_second([1], bad)
