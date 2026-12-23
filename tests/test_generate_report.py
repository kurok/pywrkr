"""The Jenkins report generator: offline SVG charts, no crash on odd keys, escaping."""

from __future__ import annotations

import ast
import importlib.util
import json
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "infra" / "jenkins" / "generate_report.py"
_SVG = _ROOT / "src" / "pywrkr" / "svg_charts.py"
_EXAMPLE = _ROOT / "examples" / "basic-benchmark.json"


def _load_script():
    spec = importlib.util.spec_from_file_location("generate_report", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


generate_report = _load_script()


def _sample_ms(block: str, name: str) -> str:
    """A latency of the sample as the report shows it, also after the sample is made again."""
    return f"{json.loads(_EXAMPLE.read_text())[block][name] * 1000:.2f}ms"


def _run(tmp_path, monkeypatch, **overrides) -> str:
    data = json.loads(_EXAMPLE.read_text())
    data.update(overrides)
    src = tmp_path / "results.json"
    out = tmp_path / "out" / "report.html"
    src.write_text(json.dumps(data))
    monkeypatch.setattr(sys, "argv", ["generate_report.py", str(src), str(out)])
    generate_report.main()
    return out.read_text()


def test_report_is_offline(tmp_path, monkeypatch):
    html = _run(tmp_path, monkeypatch)
    assert not re.findall(r"""(?:src|href)\s*=\s*["'](?:https?:)?//""", html)
    assert html.count("<svg") == 2
    assert "chart.js" not in html.lower()
    assert "<script" not in html
    assert "<canvas" not in html


def test_error_type_and_tag_values_are_escaped(tmp_path, monkeypatch):
    payload = "<img onerror=x>"
    html = _run(
        tmp_path,
        monkeypatch,
        error_types={payload: 3},
        total_errors=3,
        tags={"k": payload},
    )
    assert payload not in html
    assert "&lt;img onerror=x&gt;" in html


def test_non_numeric_status_keys_render(tmp_path, monkeypatch):
    html = _run(tmp_path, monkeypatch, status_codes={"abc": 2, "0": 1, "200": 5})
    assert html.count("<svg") == 2
    assert "abc (2)" in html
    # Unknown codes are drawn red, like 5xx.
    assert html.count('fill="#ef4444"') >= 2


def test_percentile_key_is_escaped_and_odd_key_sorts_last(tmp_path, monkeypatch):
    html = _run(
        tmp_path,
        monkeypatch,
        percentiles={"p<b>": 0.5, "p99": 0.2, "p50": 0.1},
    )
    assert "<b>" not in html
    assert "p&lt;b&gt;" in html
    assert html.index("<td>p50</td>") < html.index("<td>p99</td>") < html.index("p&lt;b&gt;")


def test_run_settings_are_escaped(tmp_path, monkeypatch):
    html = _run(tmp_path, monkeypatch, target_rps="<i>9</i>", connections="<u>x</u>")
    assert "<i>9</i>" not in html
    assert "<u>x</u>" not in html
    assert "&lt;i&gt;9&lt;/i&gt;" in html


def _cards(html: str) -> dict[str, tuple[str, str]]:
    """Each key-figure card as label -> (value, colour class)."""
    found = re.findall(
        r'<div class="kpi ?([^"]*)">\s*<div class="kpi-value">([^<]*)</div>'
        r'\s*<div class="kpi-label">([^<]*)</div>',
        html,
    )
    return {label: (value, css) for css, value, label in found}


def test_all_failed_run_shows_no_latency(tmp_path, monkeypatch):
    html = _run(
        tmp_path,
        monkeypatch,
        total_requests=20,
        total_errors=20,
        successful_requests=0,
        status_codes={},
        error_types={"ClientConnectorError": 20},
    )
    cards = _cards(html)
    for label in ("Mean Latency", "p50 Latency", "p95 Latency", "p99 Latency"):
        assert cards[label] == ("n/a", ""), label
    assert cards["Requests/sec"][1] == ""
    assert cards["Error Rate"] == ("100.00%", "kpi-bad")
    assert "All 20 requests failed." in html
    assert "Every request failed, so there are no response-time percentiles." in html
    for row in ("Min", "Max", "Mean", "Median", "Stdev", "p50", "p95", "p99.9"):
        assert f"<tr><td>{row}</td><td>n/a</td></tr>" in html, row


def test_one_success_keeps_the_latency(tmp_path, monkeypatch):
    html = _run(tmp_path, monkeypatch, total_requests=20, total_errors=19, successful_requests=1)
    cards = _cards(html)
    assert cards["p95 Latency"] == (_sample_ms("percentiles", "p95"), "kpi-good")
    assert cards["Requests/sec"][1] == "kpi-good"
    assert "requests failed." not in html
    assert "n/a" not in html


@pytest.mark.parametrize("percentiles", [{}, {"p50": 0.1}, {"p50": 0.1, "p95": None}])
def test_missing_p95_is_not_good(tmp_path, monkeypatch, percentiles):
    html = _run(tmp_path, monkeypatch, percentiles=percentiles)
    assert _cards(html)["p95 Latency"] == ("n/a", "")
    assert _cards(html)["Mean Latency"] == (_sample_ms("latency", "mean"), "")
    assert "requests failed." not in html


def test_missing_latency_is_not_zero(tmp_path, monkeypatch):
    html = _run(tmp_path, monkeypatch, latency={}, percentiles={})
    assert "0.00ms" not in html
    assert "<tr><td>Mean</td><td>n/a</td></tr>" in html
    assert "No data" in html


def test_dark_theme_text_colour_reaches_the_charts(tmp_path, monkeypatch):
    html = _run(tmp_path, monkeypatch)
    assert 'fill="#94a3b8"' in html
    assert 'fill="#999"' not in html


def test_falls_back_to_installed_pywrkr_when_file_is_missing(monkeypatch):
    real_is_file = pathlib.Path.is_file

    def fake_is_file(self):
        return False if self.name == "svg_charts.py" else real_is_file(self)

    monkeypatch.setattr(pathlib.Path, "is_file", fake_is_file)
    module = generate_report._load_svg_charts()
    assert module.__name__ == "pywrkr.svg_charts"


def test_clear_error_when_neither_source_is_available(monkeypatch):
    real_is_file = pathlib.Path.is_file
    monkeypatch.setattr(
        pathlib.Path,
        "is_file",
        lambda self: False if self.name == "svg_charts.py" else real_is_file(self),
    )
    monkeypatch.setitem(sys.modules, "pywrkr.svg_charts", None)
    with pytest.raises(RuntimeError, match="svg_charts"):
        generate_report._load_svg_charts()


def test_svg_charts_text_color_parameter():
    from pywrkr import svg_charts

    bar = svg_charts.bar_chart(["a"], [1], text_color="#abcdef", y_title="ms")
    donut = svg_charts.donut_chart(["a", "b"], [1, 2], ["#111", "#222"], text_color="#abcdef")
    assert 'fill="#abcdef"' in bar and 'fill="#999"' not in bar
    assert 'fill="#abcdef"' in donut and 'fill="#999"' not in donut
    # Default is unchanged.
    assert 'fill="#999"' in svg_charts.bar_chart(["a"], [1], y_title="ms")
    assert 'fill="#999"' in svg_charts.donut_chart(["a"], [1], ["#111"])


def test_svg_charts_parses_as_python_38():
    # Grammar only: this catches 3.9+ syntax, not 3.9+ code evaluated at import
    # time (e.g. ``list[int]`` outside an annotation) or newer stdlib calls.
    ast.parse(_SVG.read_text(), feature_version=(3, 8))


def test_unanswered_requests_have_their_own_slice(tmp_path, monkeypatch):
    html = _run(
        tmp_path,
        monkeypatch,
        total_requests=100,
        total_errors=90,
        status_codes={"200": 10},
        error_types={"ClientConnectorError": 90},
    )
    assert "200: 10 (10.0%)" in html
    assert "no response: 90 (90.0%)" in html


def test_a_run_with_all_answers_has_no_such_slice(tmp_path, monkeypatch):
    html = _run(tmp_path, monkeypatch, total_requests=10, status_codes={"200": 8, "500": 2})
    assert "200: 8 (80.0%)" in html
    assert "no response" not in html


def test_websocket_shares_count_handshakes_not_messages(tmp_path, monkeypatch):
    websocket = {"primary_metric": "messages", "connections": {"opened": 3, "failed": 1}}
    html = _run(
        tmp_path, monkeypatch, total_requests=500, status_codes={"101": 3}, websocket=websocket
    )
    assert "101: 3 (75.0%)" in html
    assert "no response: 1 (25.0%)" in html
