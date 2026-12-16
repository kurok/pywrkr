"""SLO threshold verdicts in the ``--html-report`` file (#444)."""

from __future__ import annotations

import io
import json
import re

import pytest

from pywrkr.config import BenchmarkConfig, Threshold, WorkerStats
from pywrkr.reporting import (
    build_results_dict,
    evaluate_thresholds,
    generate_gatling_html_report,
    parse_threshold,
    print_results,
    print_threshold_results,
)

DURATION = 10.0


def _stats(n: int = 200) -> WorkerStats:
    stats = WorkerStats()
    stats.total_requests = n
    stats.latencies.extend([0.04 + i * 0.0001 for i in range(n)])
    stats.status_codes[200] = n
    return stats


def _config(*exprs: str, **kw) -> BenchmarkConfig:
    return BenchmarkConfig(
        url="http://localhost:8080/api",
        thresholds=[parse_threshold(e) for e in exprs],
        **kw,
    )


def _card(html: str) -> str:
    """The SLO card's markup, or '' when absent."""
    m = re.search(r'<div class="chart-card full slo-card".*?Thresholds: [A-Z ]+</p>', html, re.S)
    return m.group(0) if m else ""


def _rows(html: str) -> list[tuple[str, str, str]]:
    return re.findall(
        r"<tr><td>(.*?)</td><td>(.*?)</td><td><span[^>]*>(.*?)</span></td></tr>",
        _card(html),
        re.S,
    )


def _text(html: str) -> str:
    return re.sub(r"<[^>]+>", " ", _card(html))


def _terminal(results) -> str:
    out = io.StringIO()
    print_threshold_results(results, file=out)
    return out.getvalue()


class TestSloCard:
    def test_card_lists_expression_actual_and_status(self):
        config = _config("p95 < 5s", "p95 < 1us")
        html = generate_gatling_html_report(_stats(), DURATION, 4, config)
        rows = _rows(html)
        assert [r[0] for r in rows] == ["p95 &lt; 5s", "p95 &lt; 1us"]
        assert [r[2] for r in rows] == ["PASS", "FAIL"]
        assert "Thresholds: SOME FAILED" in _text(html)
        assert "<p95" not in html  # expression is escaped

    def test_all_passed_line(self):
        html = generate_gatling_html_report(_stats(), DURATION, 4, _config("p95 < 5s"))
        assert "Thresholds: ALL PASSED" in _text(html)
        assert "SOME FAILED" not in html

    def test_card_sits_between_run_details_and_charts(self):
        html = generate_gatling_html_report(_stats(), DURATION, 4, _config("p95 < 5s"))
        assert (
            html.index("run-details") < html.index("SLO Thresholds") < html.index('class="charts"')
        )

    def test_actual_equals_terminal_and_json(self):
        config = _config("p95 < 5s", "avg_latency < 1ms", "error_rate < 1%", "rps > 1")
        stats = _stats()
        results = evaluate_thresholds(config.thresholds, stats, DURATION)
        html = generate_gatling_html_report(stats, DURATION, 4, config)
        terminal = _terminal(results)
        data = build_results_dict(stats, DURATION, 4, config, include_thresholds=True)
        rows = _rows(html)
        assert len(rows) == 4
        for (_, actual, status), (th, _, passed), js in zip(
            rows, results, data["thresholds"], strict=True
        ):
            assert actual in terminal
            assert re.search(
                rf"{re.escape(th.raw_expr)}\s+{re.escape(actual)}\s+{status}", terminal
            )
            assert (status == "PASS") is passed is js["passed"]

    def test_explicit_threshold_results_are_used_as_given(self):
        config = _config("p95 < 5s")
        th = config.thresholds[0]
        html = generate_gatling_html_report(
            _stats(), DURATION, 4, config, threshold_results=[(th, 0.0123, False)]
        )
        (row,) = _rows(html)
        assert row[1:] == ("12.30ms", "FAIL")

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_actual_is_not_measured_and_fails(self, bad):
        config = _config("p95 < 5s")
        th = config.thresholds[0]
        html = generate_gatling_html_report(
            _stats(), DURATION, 4, config, threshold_results=[(th, bad, True)]
        )
        (row,) = _rows(html)
        assert row[1:] == ("not measured", "FAIL")
        assert "nan" not in _card(html).lower().replace("not measured", "")
        assert "inf" not in _card(html).lower()
        assert "Thresholds: SOME FAILED" in _text(html)

    def test_unmeasured_metric_fails_with_the_terminal_note(self):
        config = _config("p99.99 < 5s")
        stats = _stats(50)
        html = generate_gatling_html_report(stats, DURATION, 4, config)
        (row,) = _rows(html)
        assert row[1:] == ("not measured", "FAIL")
        terminal = _terminal(evaluate_thresholds(config.thresholds, stats, DURATION))
        note = re.search(r"Note: (.*)\.\n", terminal).group(1)
        assert note in _card(html)

    def test_step_note_only_for_a_step_that_ran(self):
        stats = _stats(50)
        stats.step_latencies["login"] = [0.01] * 5
        config = _config("step:login p99.99 < 1s", "step:ghost p99.99 < 1s")
        html = generate_gatling_html_report(stats, DURATION, 4, config)
        assert _card(html).count("Note:") == 1
        results = evaluate_thresholds(config.thresholds, stats, DURATION)
        out = io.StringIO()
        print_threshold_results(
            results,
            file=out,
            known_steps=stats.step_requests.keys() | stats.step_latencies.keys(),
        )
        assert out.getvalue().count("Note:") == 1

    def test_markup_in_a_step_name_is_escaped(self):
        config = BenchmarkConfig(
            url="http://localhost:8080/",
            thresholds=[
                Threshold(
                    metric="p95",
                    operator="<",
                    value=1.0,
                    raw_expr="step:<img src=x onerror=alert(1)> p95 < 1s",
                    step="<img src=x onerror=alert(1)>",
                )
            ],
        )
        stats = _stats()
        stats.step_latencies["<img src=x onerror=alert(1)>"] = [0.01] * 5
        html = generate_gatling_html_report(stats, DURATION, 4, config)
        assert "<img" not in html
        assert "&lt;img src=x onerror=alert(1)&gt;" in _card(html)

    def test_no_thresholds_no_card(self):
        config = BenchmarkConfig(url="http://localhost:8080/api")
        html = generate_gatling_html_report(_stats(), DURATION, 4, config)
        assert "SLO Thresholds" not in html
        assert "Thresholds:" not in html

    def test_no_config_no_card(self):
        assert "SLO Thresholds" not in generate_gatling_html_report(_stats(), DURATION, 4)

    def test_status_is_text_with_a_class(self):
        html = generate_gatling_html_report(_stats(), DURATION, 4, _config("p95 < 5s", "p95 < 1us"))
        assert 'class="status-ok">PASS<' in html
        assert 'class="status-fail">FAIL<' in html
        assert ".status-fail" in html and "var(--accent)" in html


class TestCallers:
    def test_print_results_writes_the_verdicts_to_the_file(self, tmp_path):
        path = tmp_path / "r.html"
        config = _config("p95 < 5s", "p95 < 1us", html_report=str(path))
        out = io.StringIO()
        assert print_results(_stats(), DURATION, 4, 0.0, config, file=out)
        html = path.read_text()
        assert [r[2] for r in _rows(html)] == ["PASS", "FAIL"]

    def test_print_results_passes_the_gates_own_verdicts(self, tmp_path):
        """The file shows what the gate decided, not a second evaluation of it."""
        path = tmp_path / "r.html"
        config = _config("p95 < 5s", html_report=str(path))
        verdicts = [(config.thresholds[0], 0.0123, False)]
        print_results(
            _stats(), DURATION, 4, 0.0, config, file=io.StringIO(), threshold_results=verdicts
        )
        assert _rows(path.read_text()) == [("p95 &lt; 5s", "12.30ms", "FAIL")]

    def test_fallback_evaluation_equals_the_gates_verdicts(self, tmp_path):
        """The distributed master calls print_results without verdicts."""
        stats = _stats()
        config = _config("p95 < 5s", "p95 < 1us", "p99.99 < 1s")
        gate = evaluate_thresholds(config.thresholds, stats, DURATION)
        a = generate_gatling_html_report(stats, DURATION, 4, config)
        b = generate_gatling_html_report(stats, DURATION, 4, config, threshold_results=gate)
        assert _rows(a) == _rows(b)

    def test_html_equals_json_file(self, tmp_path):
        j, h = tmp_path / "r.json", tmp_path / "r.html"
        config = _config("p95 < 5s", "p95 < 1us", json_output=str(j), html_report=str(h))
        print_results(_stats(), DURATION, 4, 0.0, config, file=io.StringIO())
        js = json.loads(j.read_text())["thresholds"]
        assert [r[2] == "PASS" for r in _rows(h.read_text())] == [t["passed"] for t in js]
