"""What the charts of the HTML report say, compared with the terminal (#742, #743)."""

from __future__ import annotations

import asyncio
import io
import re

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr.config import BenchmarkConfig, WebSocketConfig, WorkerStats, WsStats
from pywrkr.reporting import (
    format_duration,
    generate_gatling_html_report,
    print_latency_histogram,
    print_results,
)
from pywrkr.svg_charts import bar_chart
from pywrkr.websockets import run_websocket_benchmark
from pywrkr.workers import run_benchmark

GREY = "rgba(158, 158, 158, 0.85)"
_STATUS_LINE = re.compile(r"^    (\w+): +([\d,]+) \( *([\d.]+)%\)$", re.M)
_SLICE = re.compile(r"<title>([\w ]+): ([\d,]+) \(([\d.]+)%\)</title>")


def _status_chart(html: str) -> dict[str, tuple[str, str]]:
    chart = next(svg for svg in re.findall(r"<svg.*?</svg>", html, re.S) if "Distribution" in svg)
    return {label: (count, share) for label, count, share in _SLICE.findall(chart)}


def _status_lines(text: str) -> dict[str, tuple[str, str]]:
    section = text.split("STATUS CODE DISTRIBUTION", 1)[1]
    return {label: (count, share) for label, count, share in _STATUS_LINE.findall(section)}


def _report(stats: WorkerStats) -> str:
    config = BenchmarkConfig(url="http://127.0.0.1/", duration=1.0)
    return generate_gatling_html_report(stats, 1.0, 1, config)


def _terminal(stats: WorkerStats) -> str:
    out = io.StringIO()
    config = BenchmarkConfig(url="http://127.0.0.1/", duration=1.0)
    print_results(stats, 1.0, 1, 0.0, config, file=out)
    return out.getvalue()


def test_requests_without_an_answer_are_in_the_status_chart(tmp_path, capsys):
    """The server drops every fifth connection. aiohttp does not send a POST again."""
    connections = 0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        drop = connections % 5 == 0
        await reader.readuntil(b"\r\n\r\n")
        if not drop:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        writer.close()

    async def go() -> None:
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            await run_benchmark(
                BenchmarkConfig(
                    url=f"http://127.0.0.1:{port}/",
                    method="POST",
                    connections=1,
                    duration=None,
                    num_requests=20,
                    html_report=str(tmp_path / "r.html"),
                )
            )

    asyncio.run(go())
    chart = _status_chart((tmp_path / "r.html").read_text())
    assert chart == {"200": ("16", "80.0"), "no response": ("4", "20.0")}
    assert _status_lines(capsys.readouterr().out) == {"200": chart["200"]}


def test_no_extra_slice_when_every_request_has_a_status():
    stats = WorkerStats(total_requests=10, errors=1, status_codes={200: 9, 0: 1})
    html = _report(stats)
    assert _status_chart(html) == {"other": ("1", "10.0"), "200": ("9", "90.0")}
    assert GREY not in html


def test_no_answer_at_all_is_a_grey_ring():
    stats = WorkerStats(total_requests=7, errors=7, error_types={"ClientOSError": 7})
    html = _report(stats)
    assert _status_chart(html) == {"no response": ("7", "100.0")}
    assert f'stroke="{GREY}"' in html


def test_websocket_messages_are_not_requests_without_an_answer(tmp_path, capsys):
    async def echo(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            await ws.send_str(msg.data)
        return ws

    async def go() -> WorkerStats:
        app = web.Application()
        app.router.add_get("/", echo)
        async with Server(app) as server:
            config = BenchmarkConfig(
                url=f"ws://127.0.0.1:{server.port}/",
                connections=2,
                duration=0.5,
                websocket=WebSocketConfig(
                    messages=["hi"], message_interval=0.01, expect_reply=True
                ),
                html_report=str(tmp_path / "r.html"),
            )
            return (await run_websocket_benchmark(config))[0]

    stats = asyncio.run(go())
    assert stats.total_requests > 2
    chart = _status_chart((tmp_path / "r.html").read_text())
    assert chart == {"101": ("2", "100.0")}
    assert _status_lines(capsys.readouterr().out) == chart


def test_websocket_handshakes_without_an_answer():
    ws = WsStats(connections_opened=6, connections_failed=4, primary_metric="messages")
    stats = WorkerStats(total_requests=900, errors=4, status_codes={101: 6, 403: 1}, ws=ws)
    chart = _status_chart(_report(stats))
    assert chart == {"101": ("6", "60.0"), "403": ("1", "10.0"), "no response": ("3", "30.0")}
    assert _status_lines(_terminal(stats)) == {"101": chart["101"], "403": chart["403"]}


def test_websocket_steps_of_a_scenario_count_as_requests():
    ws = WsStats(connections_opened=5, latency_metric="step", primary_metric="steps")
    stats = WorkerStats(total_requests=20, status_codes={101: 5, 200: 15}, ws=ws)
    assert _status_chart(_report(stats)) == {"101": ("5", "25.0"), "200": ("15", "75.0")}


_AXIS_LABEL = re.compile(r'<text x="([\d.]+)" y="262" text-anchor="middle"[^>]*>([^<]+)</text>')


@pytest.mark.parametrize(("count", "last"), [(9999, "p99.9"), (10000, "p99.99"), (10001, "p99.99")])
def test_final_percentile_fits_at_the_tail_sample_boundary(count, last):
    stats = WorkerStats(total_requests=count, latencies=[0.01] * count)
    chart = next(
        svg
        for svg in re.findall(r"<svg.*?</svg>", _report(stats), re.S)
        if 'aria-label="Response Time (ms)"' in svg
    )
    width = float(re.search(r'viewBox="0 0 (\d+)', chart).group(1))
    x, label = _AXIS_LABEL.findall(chart)[-1]
    assert label == last
    # Approximate tick widths measured in Chrome, in SVG viewBox units.
    label_width = {"p99.9": 31, "p99.99": 38}[label]
    assert float(x) + label_width / 2 <= width


def _latency_chart(latencies: list[float]) -> tuple[list[tuple[float, str]], list[str]]:
    """The axis labels with their position, and the tooltips."""
    stats = WorkerStats(total_requests=len(latencies), latencies=latencies)
    chart = re.findall(r"<svg.*?</svg>", _report(stats), re.S)[0]
    tooltips = re.findall(r"<title>([^<]*) requests</title>", chart)
    return [(float(x), text) for x, text in _AXIS_LABEL.findall(chart)], tooltips


def _spread(low: float, high: float) -> list[float]:
    return [low + (high - low) * i / 1999 for i in range(2000)]


@pytest.mark.parametrize(
    ("low", "high"),
    [
        (81e-6, 5.43e-3),
        (81e-6, 92e-6),
        (2.001e-3, 2.002e-3),
        (0.999, 1.004),
        (12.0, 12.03),
        (1.5, 60.0),
    ],
)
def test_every_latency_bar_can_be_told_from_the_others(low, high):
    labels, tooltips = _latency_chart(_spread(low, high))
    texts = [text for _, text in labels]
    assert len(tooltips) == 30
    assert len(set(texts)) == len(texts) >= 5
    ranges = [tooltip.rsplit(": ", 1)[0] for tooltip in tooltips]
    edges = [tuple(text.split(" - ")) for text in ranges]
    assert all(start != end for start, end in edges)
    # Each bar begins where the one before it ends.
    assert [end for _, end in edges[:-1]] == [start for start, _ in edges[1:]]
    # No label runs into the next one (6.6 units for a character).
    for (x, text), (following, _) in zip(labels, labels[1:]):
        assert following - x > len(text) * 6.6


def test_tooltip_ranges_are_those_of_the_terminal():
    latencies = _spread(1.0, 1.02)[:500]  # 10 bars
    _, tooltips = _latency_chart(latencies)
    out = io.StringIO()
    print_latency_histogram(latencies, buckets=10, file=out)
    rows = re.findall(r"^ +(\S+) - +(\S+) \|.*\| +(\d+) ", out.getvalue(), re.M)
    assert tooltips == [f"{start} - {end}: {count}" for start, end, count in rows]
    assert len({start for start, _, _ in rows}) == 10


@pytest.mark.parametrize(
    ("value", "label", "tooltip"),
    [(0.0001168, "0.117", "116.80us"), (0.005, "5.00", "5.00ms"), (2.5, "2500", "2.50s")],
)
def test_one_latency_value_has_a_precise_label(value, label, tooltip):
    labels, tooltips = _latency_chart([value] * 20)
    assert [text for _, text in labels] == [label]
    assert tooltips == [f"{tooltip}: 20"]


def test_latency_of_zero_or_a_rounding_error_apart():
    labels, tooltips = _latency_chart([0.0] * 5)
    assert ([text for _, text in labels], tooltips) == (["0"], ["0.00us: 5"])
    labels, _ = _latency_chart([0.005, 0.005 + 1e-17])
    assert all(len(text) <= 11 for _, text in labels)


def test_format_duration_keeps_two_decimals_by_default():
    assert format_duration(1.23456) == "1.23s"
    assert format_duration(1.23456, 5.0) == "1.23s"
    assert format_duration(1.23456, 0.002) == "1.2346s"


def test_bar_chart_with_one_very_long_label():
    assert "x" * 200 in bar_chart(["x" * 200, "y"], [1, 2])
