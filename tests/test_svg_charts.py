"""Tests for the inline SVG charts and the self-contained HTML report."""

import math
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from html.parser import HTMLParser

import pytest

import pywrkr
from pywrkr.svg_charts import (
    _CHAR_W,
    _fmt,
    _pick_labels,
    bar_chart,
    donut_chart,
    line_chart,
    nice_ticks,
)

NS = "{http://www.w3.org/2000/svg}"
FOOTER = "https://github.com/kurok/pywrkr"


def parse(svg: str) -> ET.Element:
    return ET.fromstring(svg)


def titles(root: ET.Element) -> list[str]:
    return [t.text or "" for t in root.iter(f"{NS}title")]


class TestNiceTicks:
    @pytest.mark.parametrize("v", [0, -1, math.inf, math.nan])
    def test_degenerate(self, v):
        assert nice_ticks(v) == [0.0, 1.0]

    def test_covers_max(self):
        for m in (0.3, 7, 99, 1234.5, 1e6):
            ticks = nice_ticks(m)
            assert ticks[0] == 0 and ticks[-1] >= m and len(ticks) <= 12


EXTREMES = [1e-13, 5e-324, 1.7e308, math.nan, math.inf, -math.inf]


class TestExtremeValues:
    @pytest.mark.parametrize("v", EXTREMES)
    def test_nice_ticks_terminates(self, v):
        ticks = nice_ticks(v)
        assert 2 <= len(ticks) <= 26 and all(math.isfinite(t) for t in ticks)

    @pytest.mark.parametrize("v", EXTREMES)
    def test_fmt_finite(self, v):
        assert _fmt(v)

    @pytest.mark.parametrize("v", EXTREMES)
    @pytest.mark.parametrize("horizontal", [False, True])
    def test_bar(self, v, horizontal):
        svg = bar_chart(["a", "b"], [v, 1], horizontal=horizontal)
        parse(svg)
        assert "nan" not in svg.lower() and "inf" not in svg.lower()

    @pytest.mark.parametrize("v", EXTREMES)
    def test_line(self, v):
        svg = line_chart(["a", "b"], [v, 1])
        parse(svg)
        assert "nan" not in svg.lower() and "inf" not in svg.lower()

    @pytest.mark.parametrize("v", EXTREMES)
    def test_donut(self, v):
        svg = donut_chart(["a", "b"], [v, 1], ["#0f0", "#f00"])
        parse(svg)
        assert "nan" not in svg.lower() and "inf" not in svg.lower()


def _title_x_and_label_start(svg: str) -> tuple[float, float]:
    root = parse(svg)
    rot = [t for t in root.iter(f"{NS}text") if t.get("transform")][0]
    title_x = float(rot.get("transform").split("(")[1].split()[0])
    ends = [
        (float(t.get("x")), len(t.text or ""))
        for t in root.iter(f"{NS}text")
        if t.get("text-anchor") == "end" and not t.get("transform")
    ]
    return title_x, min(x - n * _CHAR_W for x, n in ends)


class TestYAxisMargin:
    def test_bar_title_clear_of_wide_ticks(self):
        svg = bar_chart(["a", "b"], [10000, 9000], y_title="Count")
        title_x, label_start = _title_x_and_label_start(svg)
        assert title_x + 6 < label_start

    def test_line_title_clear_of_wide_ticks(self):
        svg = line_chart(["a", "b"], [4000, 3000], y_title="Requests/sec")
        title_x, label_start = _title_x_and_label_start(svg)
        assert title_x + 6 < label_start

    def test_huge_ticks_still_clear(self):
        svg = line_chart(["a", "b"], [9.9e9, 1], y_title="Y")
        title_x, label_start = _title_x_and_label_start(svg)
        assert title_x + 6 < label_start

    @pytest.mark.parametrize("chart", [bar_chart, line_chart])
    @pytest.mark.parametrize(
        ("maximum", "expected"),
        [
            (4e-9, [0, 1e-9, 2e-9, 3e-9, 4e-9]),
            (0.004, [0, 0.001, 0.002, 0.003, 0.004]),
            (0.012, [0, 0.0025, 0.005, 0.0075, 0.01, 0.0125]),
            (0.02, [0, 0.005, 0.01, 0.015, 0.02]),
            (0.025, [0, 0.005, 0.01, 0.015, 0.02, 0.025]),
        ],
    )
    def test_fmt_small_tick_values_distinct(self, chart, maximum, expected):
        root = parse(chart(["a"], [maximum]))
        ticks = [float(t.text) for t in root.iter(f"{NS}text") if t.get("text-anchor") == "end"]
        assert ticks == expected


class TestPickLabels:
    def test_all_when_few(self):
        assert _pick_labels(5, 15) == set(range(5))

    def test_stride_when_many(self):
        picked = _pick_labels(40, 15)
        assert picked == set(range(0, 40, 3)) and len(picked) <= 15

    def test_bar_axis_thinned(self):
        root = parse(bar_chart([str(i) for i in range(40)], [1] * 40))
        axis = [t for t in root.iter(f"{NS}text") if t.get("text-anchor") == "middle"]
        assert len(axis) <= 15


class TestBarChart:
    def test_basic(self):
        root = parse(bar_chart(["a", "b", "c"], [1, 2, 3], x_title="X", y_title="Y"))
        assert root.get("viewBox") and "width:100%" in root.get("style")
        assert len(list(root.iter(f"{NS}rect"))) == 3
        assert "b: 2" in titles(root)

    @pytest.mark.parametrize("vals", [[0, 0, 0], [5, 5, 5], [7], [math.inf, math.nan, 2]])
    def test_edge_values_parse_and_have_no_nan(self, vals):
        svg = bar_chart([str(i) for i in range(len(vals))], vals)
        parse(svg)
        assert "nan" not in svg.lower() and "inf" not in svg.lower()

    def test_horizontal(self):
        root = parse(bar_chart(["a", "b"], [1, 2], horizontal=True, unit=" ms"))
        assert titles(root) == ["a: 1 ms", "b: 2 ms"]

    @pytest.mark.parametrize("maximum", [0.000125, 1.25e-9])
    def test_horizontal_small_ticks_fit_in_viewbox(self, maximum):
        root = parse(bar_chart(["a"], [maximum], horizontal=True))
        _, _, width, _ = map(float, root.get("viewBox").split())
        ticks = [t for t in root.iter(f"{NS}text") if t.get("text-anchor") == "middle"]
        last = ticks[-1]
        assert float(last.text) == maximum
        assert float(last.get("x")) + len(last.text) * _CHAR_W / 2 <= width

    @pytest.mark.parametrize("horizontal", [False, True])
    @pytest.mark.parametrize(
        ("options", "fills", "first_label"),
        [
            ({"colors": []}, ["#4caf50", "#4caf50"], "<a>"),
            ({"colors": ["#0f0"], "tooltip_labels": ["<custom>"]}, ["#0f0", "#0f0"], "<custom>"),
        ],
    )
    def test_bar_chart_empty_colors_and_short_tooltips(
        self, horizontal, options, fills, first_label
    ):
        root = parse(bar_chart(["<a>", "b & c"], [1, 2], horizontal=horizontal, **options))
        assert [rect.get("fill") for rect in root.iter(f"{NS}rect")] == fills
        assert titles(root) == [f"{first_label}: 1", "b & c: 2"]

    def test_empty(self):
        assert "No data" in bar_chart([], [])
        parse(bar_chart([], []))

    def test_escaping(self):
        svg = bar_chart(["<script>alert(1)</script>"], [1], ['red" onload="x'])
        assert "<script>" not in svg
        parse(svg)


class TestLineChart:
    @pytest.mark.parametrize("last", ["p99.99", "123456s"])
    def test_final_tick_fits_in_viewbox(self, last):
        root = parse(line_chart(["start", last], [1, 2]))
        width = float(root.attrib["viewBox"].split()[2])
        tick = next(t for t in root.iter(f"{NS}text") if t.text == last)
        assert tick.attrib["text-anchor"] == "middle"
        assert float(tick.attrib["x"]) + len(last) * _CHAR_W / 2 <= width

    def test_points(self):
        root = parse(line_chart(["1s", "2s", "3s"], [1, 5, 2]))
        assert len(titles(root)) == 3

    def test_single_point_and_zero(self):
        parse(line_chart(["1s"], [4]))
        parse(line_chart(["1s", "2s"], [0, 0]))

    def test_empty(self):
        assert "No data" in line_chart([], [])


class TestDonut:
    def test_slices(self):
        root = parse(donut_chart(["200", "500"], [90, 10], ["#0f0", "#f00"]))
        assert len(list(root.iter(f"{NS}path"))) == 2
        assert any("90.0%" in t for t in titles(root))

    def test_single_slice(self):
        root = parse(donut_chart(["200"], [5], ["#0f0"]))
        assert len(list(root.iter(f"{NS}circle"))) == 1

    @pytest.mark.parametrize("values", [[1_000_000, 1], [1, 1_000_000], [150_000, 1]])
    def test_donut_chart_dominant_slice_renders_visible_ring(self, values):
        root = parse(donut_chart(["<a>", "b & c"], values, ["#0f0", "#f00"]))
        assert len(list(root.iter(f"{NS}rect"))) == 2
        expected = [f"{value:,} (100.0%)" if value > 1 else "1 (0.0%)" for value in values]
        assert titles(root) == [f"<a>: {expected[0]}", f"b & c: {expected[1]}"]

        for shape in (element for element in root if element.find(f"{NS}title") is not None):
            dominant = "100.0%" in shape.findtext(f"{NS}title")
            if shape.tag == f"{NS}circle":
                assert dominant and shape.get("fill") == "none"
                assert float(shape.get("r")) > float(shape.get("stroke-width")) / 2 > 0
                continue

            outer, inner = shape.get("d").removesuffix(" Z").split(" L ")
            for edge, sweep in ((outer.removeprefix("M "), "1"), (inner, "0")):
                first_point, *arcs = edge.split(" A ")
                assert all(arc.split()[4] == sweep for arc in arcs)
                if dominant:
                    start = list(map(float, first_point.split()))
                    for arc in arcs:
                        end = list(map(float, arc.split()[-2:]))
                        assert start != end
                        start = end
                    assert len(arcs) > 1 or arcs[0].split()[3] == "1"
                else:
                    assert len(arcs) == 1 and arcs[0].split()[3] == "0"

    def test_legend_lists_every_slice(self):
        labels = [str(200 + i) for i in range(20)]
        root = parse(donut_chart(labels, [1] * 20, ["#0f0"]))
        text = " ".join(t.text or "" for t in root.iter(f"{NS}text"))
        for lab in labels:
            assert f"{lab} (1)" in text
        vb = root.get("viewBox").split()
        assert float(vb[3]) >= 20 * 22

    def test_all_zero(self):
        assert "No data" in donut_chart(["200"], [0], ["#0f0"])


class _Refs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs: list[str] = []
        self.bad_tags: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "link":
            self.bad_tags.append(tag)
        for k, v in attrs:
            if k == "src":
                self.bad_tags.append("src")
            if k in ("src", "href") and v:
                self.refs.append(v)


def _stats(n=100, breakdown=False):
    stats = pywrkr.WorkerStats()
    stats.total_requests = n
    stats.total_bytes = n * 500
    stats.latencies = [0.01 + 0.005 * i for i in range(n)]
    stats.status_codes = defaultdict(int, {200: n - 3, 404: 1, 503: 2})
    stats.rps_timeline = [(1000.0 + i, 10 + i) for i in range(10)]
    if breakdown:
        stats.breakdowns = [
            pywrkr.LatencyBreakdown(dns=0.002, connect=0.01, tls=0.03, ttfb=0.05, transfer=0.02)
        ]
    return stats


def _report(stats, url="http://localhost/"):
    return pywrkr.generate_gatling_html_report(stats, 10.0, 5, pywrkr.BenchmarkConfig(url=url))


@pytest.mark.parametrize("breakdown", [False, True])
def test_no_remote_references(breakdown):
    html = _report(_stats(breakdown=breakdown))
    p = _Refs()
    p.feed(html)
    assert p.bad_tags == []
    remote = [r for r in p.refs if r.startswith(("http:", "https:", "//"))]
    assert remote == [FOOTER]
    assert "<script" not in html


def test_each_chart_rendered():
    html = _report(_stats(breakdown=False))
    assert html.count("<svg") == 4
    html = _report(_stats(breakdown=True))
    assert html.count("<svg") == 5


def test_chart_scroll_preserves_label_scale():
    html = _report(_stats(breakdown=True))
    charts = re.findall(r'<div class="chart-scroll([^"]*)">\s*(<svg.*?</svg>)', html, re.S)
    assert len(charts) == 5

    base_css = html.split("<style>", 1)[1].split("@media", 1)[0]
    assert re.search(r"\.chart-scroll\s*\{[^}]*overflow-x:\s*auto", base_css)
    for modifiers, svg in charts:
        selector = ".chart-scroll" + "".join(f".{name}" for name in modifiers.split())
        css = re.search(rf"{re.escape(selector)}\s*>\s*svg\s*\{{([^}}]*)\}}", base_css)
        assert css is not None, selector
        min_width = re.search(r"min-width:\s*(\d+)px\b", css[1])
        assert min_width is not None, selector
        viewbox_width = int(parse(svg).get("viewBox").split()[2])
        # Bound SVG downscaling independently of the browser’s font metrics.
        assert int(min_width[1]) / viewbox_width >= 5 / 6


def test_per_step_table_scrolls_locally():
    stats = _stats()
    stats.step_latencies["checkout"].append(0.05)
    html = _report(stats)
    table = re.search(
        r'<h3>Per-Step Breakdown</h3>\s*<div class="table-scroll">\s*'
        r"(<table.*?</table>)\s*</div>",
        html,
        re.S,
    )
    assert table is not None
    assert "<td>checkout</td>" in table[1]
    assert "<th>Max</th>" in table[1]


def test_histogram_percentiles_rps_status():
    stats = _stats()
    html = _report(stats)
    svgs = [
        ET.fromstring("<r xmlns='http://www.w3.org/2000/svg'>" + chunk + "</r>")
        for chunk in _split_svgs(html)
    ]
    hist, pct, rps, sc = svgs
    n_buckets = min(30, max(10, len(stats.latencies) // 50))
    assert len(list(hist.iter(f"{NS}rect"))) == n_buckets
    assert sum(1 for t in titles(pct) if t.startswith("p")) == 5
    assert any(t.startswith("p99: ") for t in titles(pct))
    assert len(titles(rps)) == 10
    text = " ".join(titles(sc))
    for code in ("200", "404", "503"):
        assert code in text


def _split_svgs(html: str) -> list[str]:
    out = []
    pos = 0
    while (a := html.find("<svg", pos)) != -1:
        b = html.index("</svg>", a) + len("</svg>")
        out.append(html[a:b].replace(' xmlns="http://www.w3.org/2000/svg"', ""))
        pos = b
    return out


def test_breakdown_only_when_present():
    assert "bdCard" not in _report(_stats(breakdown=False))
    assert "Time (ms)" in _report(_stats(breakdown=True))


def test_empty_latencies():
    stats = pywrkr.WorkerStats()
    html = _report(stats)
    assert "<svg" in html and "chart.js" not in html.lower()


def test_single_value_histogram():
    stats = _stats()
    stats.latencies = [0.05] * 20
    html = _report(stats)
    hist = _split_svgs(html)[0]
    assert hist.count("<rect") == 1


def test_no_rps_timeline():
    stats = _stats()
    stats.rps_timeline = []
    assert "No data" in _split_svgs(_report(stats))[2]


def test_inf_latency():
    stats = _stats()
    stats.latencies.append(math.inf)
    html = _report(stats)
    assert "nan" not in html.lower().replace("nanosec", "")


def test_hostile_url_is_escaped():
    html = _report(_stats(), url="http://x/<script>alert(1)</script>")
    assert "<script>alert(1)</script>" not in html
    assert "<script" not in html
