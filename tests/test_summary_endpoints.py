"""Empty and malformed multi-URL reports must not bypass gates (#611)."""

import json

import pytest

from pywrkr.main import _build_summary_parser, _run_summary

FAST = {"total_requests": 4, "percentiles": {"p95": 0.02}}


def summary(tmp_path, endpoints, *expressions):
    path = tmp_path / "results.json"
    path.write_text(json.dumps({"mode": "multi_url", "endpoints": endpoints}))
    argv = [str(path), "--github-output", str(tmp_path / "outputs")]
    for expr in expressions:
        argv.extend(["--threshold", expr])
    _run_summary(_build_summary_parser().parse_args(argv))


@pytest.mark.parametrize(
    "endpoints",
    [
        None,
        {},
        "invalid",
        [None, 5],
        [FAST, None],
        [FAST, {"step_stats": "bad"}],
        [{"percentiles": {"p95": 0.01}}],
        [{"total_requests": "bad", "percentiles": {"p95": 0.01}}],
        [FAST, dict(FAST, total_requests=True)],
        [dict(FAST, total_requests=-1)],
        [dict(FAST, total_errors=0.5)],
        [dict(FAST, total_bytes=None)],
        [dict(FAST, latency="bad")],
    ],
)
def test_malformed_endpoint_input_is_rejected_before_output(tmp_path, capsys, endpoints):
    with pytest.raises(SystemExit) as exc:
        summary(tmp_path, endpoints, "p95 < 200ms")
    assert exc.value.code == 64
    captured = capsys.readouterr()
    assert "endpoint" in captured.err
    assert not captured.out
    assert not (tmp_path / "outputs").exists()


def test_no_endpoints_fails_each_requested_threshold(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        summary(tmp_path, [], "p95 < 200ms", "total_requests >= 0")
    assert exc.value.code == 2
    report = capsys.readouterr().out
    assert "p95 < 200ms" in report
    assert "total_requests >= 0" in report
    assert report.count("not measured") == 2
    assert "No thresholds" not in report
    assert "passed=false" in (tmp_path / "outputs").read_text()


def test_no_endpoints_without_thresholds_is_report_only(tmp_path, capsys):
    summary(tmp_path, [])
    assert "reporting only" in capsys.readouterr().out


def test_valid_endpoint_can_still_pass(tmp_path, capsys):
    summary(tmp_path, [FAST], "p95 < 200ms")
    assert "all checks green on 1 endpoint" in capsys.readouterr().out
