"""Target URLs are logged without credentials or query strings (#309)."""

from __future__ import annotations

import asyncio
import io
import logging

import pytest

from pywrkr.config import BenchmarkConfig, loggable_url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://h.example/a/b?token=SECRET&y=1",
            "https://h.example/a/b?token=<redacted>&y=<redacted>",
        ),
        ("https://user:pass@h.example:8443/a", "https://h.example:8443/a"),
        ("https://u:p@ss@h.example/", "https://h.example/"),
        ("http://h.example/", "http://h.example/"),
        ("http://[::1]:9000/x?k=v", "http://[::1]:9000/x?k=<redacted>"),
        ("https://h/p;jsessionid=SECRET#frag", "https://h/p;<redacted>#<redacted>"),
        ("user:SECRET@host/p?x=1", "host/p?x=<redacted>"),
        ("http://[::1/x", "<unparseable url>"),
        ("http://h/a;x=1/c", "http://h/a;<redacted>/c"),
        ("http://h/a;x=1/b;y=2/c?q=1", "http://h/a;<redacted>/b;<redacted>/c?q=<redacted>"),
        ("h.example/a;sid=SECRET?t=x", "h.example/a;<redacted>?t=<redacted>"),
        ("file:///x;S", "file:///x;<redacted>"),
        ("/p;sid=S", "/p;<redacted>"),
        ("/users/@me/x", "/users/@me/x"),
        ("/files/a@b.txt", "/files/a@b.txt"),
        ("user:pw@host/p", "host/p"),
        ("${base}/x@y", "${base}/x@y"),
        ("/echo?ms=200&plain=1", "/echo?ms=<redacted>&plain=<redacted>"),
        ("/p?flag&a=1", "/p?<redacted>&a=<redacted>"),
        ("/p?a=&b", "/p?a=<redacted>&<redacted>"),
        ("/p?a=1&&b=2&", "/p?a=<redacted>&b=<redacted>"),
        ("/p?id=1&id=2&id=3", "/p?id=<redacted>&id=<redacted>&id=<redacted>"),
        ("/p?id2=1&v1=2", "/p?id2=<redacted>&v1=<redacted>"),
        ("/p?user%5Bid%5D=1", "/p?user[id]=<redacted>"),
        ("/p?my+name=1", "/p?<redacted>=<redacted>"),
        ("/p?page%5Fsize=1", "/p?page_size=<redacted>"),
        ("/p?a%00b=1", "/p?<redacted>=<redacted>"),
        ("/p?a%0Ab=1", "/p?<redacted>=<redacted>"),
        ("/p?%zz=1", "/p?<redacted>=<redacted>"),
        ("/p?AKIAIOSFODNN7EXAMPLE=1", "/p?<redacted>=<redacted>"),
        ("/p?" + "a" * 33 + "=1", "/p?<redacted>=<redacted>"),
        ("/p?" + "a" * 32 + "=1", "/p?" + "a" * 32 + "=<redacted>"),
        ("/p?1abc=1", "/p?<redacted>=<redacted>"),
        ("/p?q=1#SECRET", "/p?q=<redacted>#<redacted>"),
        ("/p?&&", "/p?<redacted>"),
    ],
)
def test_loggable_url(url, expected):
    assert loggable_url(url, keep_query_names=True) == expected


def test_the_default_redacts_the_whole_query():
    assert loggable_url("/echo?ms=1&plain=2") == "/echo?<redacted>"


def test_a_query_with_more_than_16_parts_is_cut_off():
    query = "&".join(f"k{i}=SECRETVAL{i}" for i in range(20))
    shown = loggable_url("/p?" + query, keep_query_names=True)
    assert shown.count("=<redacted>") == 16
    assert shown.endswith("&<redacted>")
    assert "SECRETVAL" not in shown


def test_keep_query_names_false_redacts_the_whole_query():
    assert loggable_url("/p?a=1&b=2", keep_query_names=False) == "/p?<redacted>"
    assert loggable_url("/p", keep_query_names=False) == "/p"
    assert loggable_url("/p?a=1#f", keep_query_names=False) == "/p?<redacted>#<redacted>"


def test_redact_urls_in_free_text_keeps_the_whole_query_redacted():
    from pywrkr.reporting import _redact_urls

    text = "GET /echo?ms=SECRET1 and https://h/x?token=SECRET2&a=1 failed"
    out = _redact_urls(text)
    assert out == "GET /echo?<redacted> and https://h/x?<redacted> failed"


def test_url_file_endpoints_that_differ_by_query_are_distinguishable():
    from pywrkr.config import WorkerStats
    from pywrkr.multi_url import MultiUrlResult
    from pywrkr.reporting import build_multi_url_json, print_multi_url_summary

    results = [
        MultiUrlResult(
            url=f"http://h.example{path}",
            method="GET",
            stats=WorkerStats(),
            duration=1.0,
            exit_code=0,
        )
        for path in ("/slow?ms=200", "/slow?id=1")
    ]
    table = io.StringIO()
    print_multi_url_summary(results, file=table)
    rows = [line for line in table.getvalue().splitlines() if "/slow" in line]
    assert len(rows) == 2
    assert "/slow?ms=<redacted>" in rows[0] and "/slow?id=<redacted>" in rows[1]
    urls = [e["url"] for e in build_multi_url_json(results)["endpoints"]]
    assert urls == ["http://h.example/slow?ms=<redacted>", "http://h.example/slow?id=<redacted>"]
    assert "200" not in "".join(urls)


def test_a_multi_url_run_never_logs_or_prints_the_query_string(caplog):
    """A real run against a closed port: the endpoint line, the workers'
    "Running benchmark" line, the 100%-errors line and the summary table
    all show the redacted URL."""
    from pywrkr.multi_url import UrlEntry, run_multi_url
    from pywrkr.reporting import print_multi_url_summary

    url = "http://127.0.0.1:9/v1?api_key=SECRET"
    config = BenchmarkConfig(url=url, connections=1, num_requests=1, timeout_sec=1.0)
    with caplog.at_level(logging.DEBUG, logger="pywrkr"):
        results = asyncio.run(run_multi_url([UrlEntry(url=url)], config))
    table = io.StringIO()
    print_multi_url_summary(results, file=table)

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "http://127.0.0.1:9/v1?<redacted>" in logged  # logs keep the whole query redacted
    assert "Every request to" in logged
    assert "SECRET" not in logged
    assert "SECRET" not in table.getvalue()


def test_url_host_drops_userinfo():
    from pywrkr.config import WorkerStats
    from pywrkr.reporting import build_results_dict

    config = BenchmarkConfig(url="https://user:pass@h.example/x")
    results = build_results_dict(WorkerStats(), 1.0, 0, config=config)
    assert results["config"]["url_host"] == "h.example"


_SECRET_URLS = [
    "http://user:pass@h.example/a",
    "http://h.example/a?token=SECRET",
    "http://h.example/a;jsessionid=SECRET",
    "http://h.example/a#SECRET",
]


def _assert_clean(text: str) -> None:
    assert "SECRET" not in text
    assert "pass" not in text


@pytest.mark.parametrize("url", _SECRET_URLS)
class TestReportOutputsRedactTheTargetUrl:
    """Saved reports and the dashboard never carry a target URL's secrets."""

    def test_html_report(self, url, tmp_path):
        from pywrkr.config import WorkerStats
        from pywrkr.reporting import generate_gatling_html_report, write_html_report

        stats = WorkerStats()
        config = BenchmarkConfig(url=url, connections=1, duration=1.0)
        html = generate_gatling_html_report(stats, 1.0, 1, config, start_time=1000.0)
        # The run details block sits next to the header; neither may carry secrets.
        assert '<dl class="run-details">' in html
        path = tmp_path / "report.html"
        write_html_report(str(path), html)
        _assert_clean(path.read_text())

    def test_url_file_json(self, url):
        import json

        from pywrkr.config import WorkerStats
        from pywrkr.multi_url import MultiUrlResult
        from pywrkr.reporting import build_multi_url_json

        result = MultiUrlResult(
            url=url, method="GET", stats=WorkerStats(), duration=1.0, exit_code=0
        )
        _assert_clean(json.dumps(build_multi_url_json([result])))

    def test_autofind_json(self, url, tmp_path):
        from pywrkr.config import AutofindConfig
        from pywrkr.workers import _write_autofind_json

        path = tmp_path / "autofind.json"
        config = AutofindConfig(url=url, json_output=str(path))
        _write_autofind_json(config, [], None)
        _assert_clean(path.read_text())

    def test_live_dashboard_target_row(self, url):
        pytest.importorskip("rich")
        from rich.console import Console

        from pywrkr.config import WorkerStats
        from pywrkr.workers import LiveDashboard

        config = BenchmarkConfig(url=url, connections=1, duration=1.0)
        dash = LiveDashboard([WorkerStats()], config, start_time=0.0)
        console = Console(record=True, width=120)
        console.print(dash._build_display([]))
        _assert_clean(console.export_text())


def test_live_dashboard_target_row_keeps_brackets_in_names():
    pytest.importorskip("rich")
    from rich.console import Console

    from pywrkr.config import WorkerStats
    from pywrkr.workers import LiveDashboard

    config = BenchmarkConfig(url="http://h.example/x?q[bold]=1", connections=1, duration=1.0)
    dash = LiveDashboard([WorkerStats()], config, start_time=0.0)
    console = Console(record=True, width=120)
    console.print(dash._build_display([]))
    assert "/x?q[bold]=<redacted>" in console.export_text()


def test_the_default_redacts_the_whole_query_in_errors_and_export_endpoints():
    from pywrkr.config import check_url_scheme
    from pywrkr.streaming import PushFailureLog

    endpoint = "ftp://h.example/otlp?api-key=SECRET&a=1"
    with pytest.raises(ValueError) as exc:
        check_url_scheme(endpoint)
    assert "ftp://h.example/otlp?<redacted>" in str(exc.value)
    assert "SECRET" not in str(exc.value)

    log = PushFailureLog()
    log.record("otlp", "http://h.example/otlp?api-key=SECRET&a=1", False, "boom")
    shown = str(log.entries())
    assert "http://h.example/otlp?<redacted>" in shown
    assert "SECRET" not in shown
    assert "a=<redacted>" not in shown


_LEAKY = [
    "h.example/a;sid=SECRET?t=x",
    "file:///x;SECRET",
    "/p;sid=SECRET",
    "ftp://u:pass@h/x?k=SECRET",
    '"https://u:SECRET@h/x',
    "my_scheme://u:SECRET@h/x",
]


@pytest.mark.parametrize("url", _LEAKY)
def test_the_scheme_error_redacts_the_url(url):
    from pywrkr.config import check_url_scheme

    with pytest.raises(ValueError) as exc:
        check_url_scheme(url)
    _assert_clean(str(exc.value))


@pytest.mark.parametrize("url", _SECRET_URLS)
class TestOtherMessagesRedactTheUrl:
    def test_spec_fetch_errors(self, url, monkeypatch):
        import urllib.error

        from pywrkr import openapi_import as oi
        from pywrkr.openapi_import import SpecError, _fetch_remote

        def boom(*a, **k):
            raise urllib.error.URLError("refused")

        monkeypatch.setattr(oi, "_open_spec", boom)
        with pytest.raises(SpecError) as exc:
            _fetch_remote(url)
        _assert_clean(str(exc.value))

        def http_err(*a, **k):
            raise urllib.error.HTTPError(url, 500, "bad", None, None)  # type: ignore[arg-type]

        monkeypatch.setattr(oi, "_open_spec", http_err)
        with pytest.raises(SpecError) as exc2:
            _fetch_remote(url)
        _assert_clean(str(exc2.value))

    def test_unnamed_scenario_step_name(self, url, tmp_path):
        import json

        from pywrkr.config import load_scenario

        path = "/x" + url.split("h.example/a", 1)[1]
        f = tmp_path / "s.json"
        f.write_text(json.dumps({"steps": [{"path": path}, {"path": path + "z"}]}))
        names = [s.name for s in load_scenario(str(f)).steps]
        for n in names:
            _assert_clean(n)
        assert len(set(names)) == 2  # the step index keeps them apart

    def test_url_file_json_has_an_index(self, url):
        from pywrkr.config import WorkerStats
        from pywrkr.multi_url import MultiUrlResult
        from pywrkr.reporting import build_multi_url_json

        rs = [
            MultiUrlResult(url=url, method="GET", stats=WorkerStats(), duration=1.0, exit_code=0)
        ] * 2
        assert [e["index"] for e in build_multi_url_json(rs)["endpoints"]] == [1, 2]


def test_unnamed_steps_that_differ_by_an_at_sign_keep_distinct_runtime_names():
    from pywrkr.config import default_step_name

    assert default_step_name("GET", "/users/@me") != default_step_name("GET", "/teams/@me")


def _scenario_with_unnamed_query_step(tmp_path):
    import json

    f = tmp_path / "s.json"
    f.write_text(json.dumps({"name": "s", "steps": [{"path": "/x?api_key=TOPSECRETVAL&a=1"}]}))
    return str(f)


def _parse(*argv):
    from unittest.mock import patch

    from pywrkr.main import _build_parser, _parse_and_validate_args

    parser = _build_parser()
    with patch("sys.argv", ["pywrkr", *argv]):
        return _parse_and_validate_args(parser, parser.parse_args(list(argv)))


def test_a_step_threshold_on_an_unnamed_step_with_a_query_validates_and_is_evaluated(tmp_path):
    from pywrkr.config import WorkerStats, default_step_name
    from pywrkr.reporting import evaluate_thresholds

    scenario = _scenario_with_unnamed_query_step(tmp_path)
    name = default_step_name("GET", "/x?api_key=TOPSECRETVAL&a=1", 1)
    assert name == "Step 1: GET /x?api_key=<redacted>&a=<redacted>"
    config, _ = _parse(
        "http://x/", "-d", "1", "--scenario", scenario, "--threshold", f"step:{name} p95 < 1s"
    )
    stats = WorkerStats()
    stats.step_latencies[name].extend([0.01, 0.02])
    stats.total_requests = 2
    verdicts = evaluate_thresholds(config.thresholds, stats, 1.0)
    assert verdicts[0][1] is not None and verdicts[0][2]


def test_the_known_steps_error_is_redacted(tmp_path, capsys):
    scenario = _scenario_with_unnamed_query_step(tmp_path)
    with pytest.raises(SystemExit):
        _parse("http://x/", "-d", "1", "--scenario", scenario, "--threshold", "step:nope p95 < 1s")
    err = capsys.readouterr().err
    assert "Known steps" in err
    assert "GET /x?api_key=<redacted>&a=<redacted>" in err
    assert "TOPSECRETVAL" not in err


def test_a_har_entry_with_a_token_gets_a_redacted_step_name_but_a_raw_path(tmp_path):
    import json

    from pywrkr.har_import import convert_har

    har = {
        "log": {
            "entries": [
                {
                    "startedDateTime": "2024-01-01T00:00:00.000Z",
                    "time": 10,
                    "request": {
                        "method": "GET",
                        "url": "https://api.example.com/x?token=TOPSECRETVAL",
                        "headers": [],
                        "queryString": [],
                    },
                    "response": {"status": 200, "headers": [], "content": {"size": 0}},
                }
            ]
        }
    }
    f = tmp_path / "t.har"
    f.write_text(json.dumps(har))
    step = json.loads(convert_har(str(f), output_format="scenario"))["steps"][0]
    assert "TOPSECRETVAL" not in step["name"]
    assert step["path"] == "/x?token=TOPSECRETVAL"


def test_a_worker_extract_error_does_not_show_the_raw_path_of_an_unnamed_step():
    from pywrkr.distributed import _deserialize_scenario_step

    data = {"path": "/x?token=TOPSECRETVAL", "extract": {"v": {"bogus": 1}}}
    with pytest.raises(ValueError) as exc:
        _deserialize_scenario_step(data)
    assert "TOPSECRETVAL" not in str(exc.value)
