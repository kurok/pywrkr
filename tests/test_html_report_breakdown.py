"""Latency breakdown table in the ``--html-report`` file (#445)."""

from __future__ import annotations

import io
import json
import re

from pywrkr.config import BenchmarkConfig, LatencyBreakdown, WorkerStats
from pywrkr.reporting import (
    _print_console_results,
    aggregate_breakdowns,
    build_results_dict,
    format_duration,
    generate_gatling_html_report,
)

PHASES = ("DNS Lookup", "TCP Connect", "TLS Handshake", "TTFB", "Transfer", "Total")
HTTPX = ("ttfb", "transfer", "total")


def _bd(dns=0.0, connect=0.0, tls=0.0, ttfb=0.01, transfer=0.02, reused=False, available=None):
    kw = {} if available is None else {"available": available}
    return LatencyBreakdown(
        dns=dns, connect=connect, tls=tls, ttfb=ttfb, transfer=transfer, is_reused=reused, **kw
    )


def _stats(breakdowns) -> WorkerStats:
    stats = WorkerStats()
    stats.total_requests = len(breakdowns)
    stats.latencies.extend(0.03 + i * 0.001 for i in range(len(breakdowns)))
    stats.status_codes[200] = len(breakdowns)
    stats.breakdowns.extend(breakdowns)
    return stats


def _mixed(n: int = 40) -> list[LatencyBreakdown]:
    """First request opens a connection, the rest reuse it."""
    out = [_bd(dns=0.0042, connect=0.0051, ttfb=0.0013, transfer=0.0421)]
    out += [_bd(ttfb=0.0006 + i * 1e-5, transfer=0.04 + i * 1e-4, reused=True) for i in range(n)]
    return out


def _config(url: str = "http://localhost:8080/") -> BenchmarkConfig:
    return BenchmarkConfig(url=url)


def _html(stats, url="http://localhost:8080/") -> str:
    return generate_gatling_html_report(stats, 10.0, 4, _config(url))


def _terminal(stats, url="http://localhost:8080/") -> str:
    out = io.StringIO()
    _print_console_results(stats, 10.0, 4, 0.0, _config(url), file=out)
    return out.getvalue()


def _card(html: str) -> str:
    m = re.search(r'<div class="chart-card full" id="bdCard".*?\n</div>', html, re.S)
    return m.group(0) if m else ""


def _table(html: str) -> dict[str, list[str]]:
    rows = re.findall(r"<tr><td>([^<]*)</td>((?:<td>[^<]*</td>)+)</tr>", _card(html))
    return {name: re.findall(r"<td>([^<]*)</td>", cells) for name, cells in rows}


def _terminal_rows(text: str) -> dict[str, list[str]]:
    """label -> [avg, min, p50, p95, max] as printed, where the line has detail."""
    out = {}
    for label in PHASES:
        m = re.search(
            rf"^\s+{label}:\s+(\S+)\s+\(min=(\S+), max=(\S+), p50=(\S+), p95=(\S+)\)$",
            text,
            re.M,
        )
        if m:
            avg, mn, mx, p50, p95 = m.groups()
            out[label] = [avg, mn, p50, p95, mx]
    return out


class TestTable:
    def test_table_equals_terminal(self):
        stats = _stats(_mixed())
        html_rows = _table(_html(stats))
        term = _terminal_rows(_terminal(stats))
        assert set(html_rows) == set(PHASES)
        assert set(term) == set(PHASES) - {"TLS Handshake"}
        for label, cells in term.items():
            if html_rows[label][0] != "n/a":
                assert html_rows[label] == cells, label

    def test_each_column_shows_its_own_statistic(self):
        stats = _stats([_bd(connect=0.001, ttfb=i / 1000, transfer=0.0) for i in range(1, 41)])
        expected = ["20.50ms", "1.00ms", "20.00ms", "38.00ms", "40.00ms"]  # avg min p50 p95 max
        assert _table(_html(stats))["TTFB"] == expected
        assert _terminal_rows(_terminal(stats))["TTFB"] == expected

    def test_columns_and_order(self):
        html = _html(_stats(_mixed()))
        assert "<th>Phase</th><th>Avg</th><th>Min</th><th>p50</th><th>p95</th><th>Max</th>" in html
        assert list(_table(html)) == list(PHASES)

    def test_html_uses_unrounded_values_like_the_terminal(self):
        # JSON rounds to 6 places: 0.000999999 -> 0.001 -> "1.00ms", while the
        # terminal prints the unrounded "1000.00us". HTML must say what the
        # terminal says.
        stats = _stats([_bd(ttfb=0.000999999, transfer=0.0005)] * 5)
        row = _table(_html(stats))["TTFB"]
        assert row[0] == "1000.00us"
        assert "1000.00us" in _terminal(stats)
        json_ttfb = build_results_dict(stats, 10.0, 4, _config())["latency_breakdown"]["ttfb"]
        assert format_duration(json_ttfb["avg"]) == "1.00ms"  # why the JSON is not the source

    def test_connection_counts_as_terminal(self):
        stats = _stats(_mixed(40))
        html = _html(stats)
        text = _terminal(stats)
        assert "New Connections:    1" in text and "Reused Connections: 40" in text
        card = re.sub(r"<[^>]+>", " ", _card(html))
        assert re.search(r"New connections:\s*1\b", card)
        assert re.search(r"Reused connections:\s*40\b", card)

    def test_json_values_unchanged(self):
        stats = _stats(_mixed())
        bd = build_results_dict(stats, 10.0, 4, _config())["latency_breakdown"]
        agg = aggregate_breakdowns(stats.breakdowns)
        assert bd["ttfb"]["avg"] == round(agg["ttfb"]["avg"], 6)
        assert bd["tls"]["max"] == 0.0 and "tls" in bd
        json.dumps(bd)


class TestUnmeasured:
    def test_all_reused_connection_phases_are_na(self):
        stats = _stats([_bd(reused=True) for _ in range(5)])
        rows = _table(_html(stats))
        for label in ("DNS Lookup", "TCP Connect", "TLS Handshake"):
            assert rows[label] == ["n/a"] * 5, label
        assert rows["TTFB"][0] != "n/a"
        text = _terminal(stats)
        for label in ("DNS Lookup", "TCP Connect", "TLS Handshake"):
            assert re.search(rf"{label}:\s+n/a\s*$", text, re.M), label

    def test_na_phases_are_left_out_of_the_chart(self):
        stats = _stats([_bd(reused=True) for _ in range(5)])
        card = _card(_html(stats))
        svg = card[card.index("<svg") : card.index("</svg>")]
        assert "TTFB" in svg and "Transfer" in svg
        for label in ("DNS", "Connect", "TLS"):
            assert label not in svg

    def test_measured_zero_is_not_na_for_ttfb(self):
        stats = _stats([_bd(ttfb=0.0, transfer=0.0, reused=True) for _ in range(3)])
        assert _table(_html(stats))["TTFB"][0] == "0.00us"

    def test_http2_phases_missing(self):
        stats = _stats([_bd(available=HTTPX, reused=False) for _ in range(5)])
        rows = _table(_html(stats))
        assert rows["DNS Lookup"] == ["n/a"] * 5
        assert rows["TCP Connect"] == ["n/a"] * 5
        assert rows["TTFB"][0] != "n/a" and rows["Total"][0] != "n/a"
        text = _terminal(stats)
        for label in ("DNS Lookup", "TCP Connect", "TLS Handshake"):
            assert f"{label}:" not in text  # still omitted in the terminal
        assert "Connection reuse:   not observable on this backend" in text
        assert "not observable" in _card(_html(stats))
        assert "includes the TLS" not in _card(_html(stats))
        assert "includes the TLS" not in text

    def test_transfer_unavailable_is_na(self):
        avail = ("dns", "connect", "tls", "ttfb", "total")
        stats = _stats([_bd(available=avail) for _ in range(4)])
        assert _table(_html(stats))["Transfer"] == ["n/a"] * 5


class TestTlsNote:
    NOTE = "TCP Connect includes the TLS handshake."

    def test_https_run_says_connect_includes_tls(self):
        stats = _stats(_mixed())
        url = "https://localhost:8443/"
        html = _html(stats, url)
        assert _table(html)["TLS Handshake"] == ["n/a"] * 5
        assert self.NOTE in _card(html)
        assert self.NOTE in _terminal(stats, url)

    def test_wss_counts_as_tls(self):
        assert self.NOTE in _card(_html(_stats(_mixed()), "wss://localhost/"))

    def test_http_run_has_no_note(self):
        stats = _stats(_mixed())
        assert self.NOTE not in _card(_html(stats))
        assert self.NOTE not in _terminal(stats)

    def test_https_with_nothing_connected_has_no_note(self):
        stats = _stats([_bd(reused=True) for _ in range(3)])
        url = "https://localhost:8443/"
        assert self.NOTE not in _card(_html(stats, url))
        assert self.NOTE not in _terminal(stats, url)

    def test_measured_tls_has_no_note(self):
        stats = _stats([_bd(dns=0.001, connect=0.01, tls=0.03) for _ in range(3)])
        url = "https://localhost:8443/"
        assert _table(_html(stats, url))["TLS Handshake"][0] != "n/a"
        assert self.NOTE not in _card(_html(stats, url))


class TestCard:
    def test_no_breakdown_no_card(self):
        html = _html(_stats([]))
        assert "bdCard" not in html and "<h3>Latency Breakdown" not in html

    def test_card_shows_when_all_averages_are_zero(self):
        stats = _stats([_bd(ttfb=0.0, transfer=0.0, reused=True)])
        html = _html(stats)
        assert _table(html)  # table present even though there is nothing to chart
        assert "display:none" not in _card(html)

    def test_a_wide_table_does_not_widen_the_page(self):
        """Without min-width: 0 the grid item grows to the table's width on a phone."""
        assert re.search(r"\.chart-card \{[^}]*min-width: 0", _html(_stats(_mixed())))

    def test_card_spans_the_grid_and_scrolls_on_narrow_screens(self):
        html = _html(_stats(_mixed()))
        assert 'class="chart-card full" id="bdCard"' in html
        assert "table-scroll" in _card(html)
        assert re.search(r"\.table-scroll\s*\{[^}]*overflow-x:\s*auto", html)
