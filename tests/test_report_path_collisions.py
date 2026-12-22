"""CSV and HTML reports must not replace a baseline or another output (#669)."""

from __future__ import annotations

import asyncio
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pywrkr.config import BenchmarkConfig
from pywrkr.main import _build_parser, _parse_and_validate_args, main
from pywrkr.multi_types import UrlEntry
from pywrkr.multi_url import endpoint_reports, run_multi_url
from pywrkr.reporting import check_report_paths

GOOD = '{"total_requests": 1}'


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "run.json").write_text(GOOD)
    os.link("run.json", "hard")
    os.symlink("run.json", "soft")
    (tmp_path / "urls").write_text("http://127.0.0.1:9/a\nhttp://127.0.0.1:9/b\n")
    return tmp_path


def parse(*args):
    parser = _build_parser()
    return _parse_and_validate_args(parser, parser.parse_args(list(args)))


def refused(capsys, *args) -> str:
    with pytest.raises(SystemExit) as error:
        parse(*args)
    assert error.value.code == 64
    message = capsys.readouterr().err
    assert "name the same file" in message
    return message


@pytest.mark.parametrize("spelling", ["run.json", "./run.json", "hard", "soft"])
@pytest.mark.parametrize(
    "other",
    [["--baseline", "run.json"], ["--save-baseline", "run.json"], ["--json", "run.json"]],
    ids=lambda pair: pair[0],
)
@pytest.mark.parametrize("report", ["--csv", "--html-report"])
def test_a_report_must_not_name_another_file_of_the_run(workdir, capsys, report, other, spelling):
    message = refused(capsys, "http://127.0.0.1:9/", *other, report, spelling)
    assert other[0] in message and report in message
    assert (workdir / "run.json").read_text() == GOOD


def test_csv_and_html_must_differ_even_when_neither_exists(workdir, capsys):
    refused(capsys, "http://127.0.0.1:9/", "--csv", "new", "--html-report", "./new")
    assert not (workdir / "new").exists()


def test_a_report_must_not_replace_a_file_of_the_baseline_glob(workdir, capsys):
    url = "http://127.0.0.1:9/"
    refused(capsys, url, "--baseline", "run*.json", "--csv", "soft")
    parse(url, "--baseline", "run*.json", "--csv", "other.csv")
    # A rolling set may still replace its own oldest member.
    parse(url, "--baseline", "run*.json", "--json", "run.json", "--csv", "other.csv")


@pytest.mark.parametrize("report", ["--csv", "--html-report"])
@pytest.mark.parametrize("other", ["--json", "--baseline", "--save-baseline"])
def test_numbered_reports_are_checked_by_their_final_name(workdir, capsys, report, other):
    document = '{"mode": "multi_url", "endpoints": []}'
    (workdir / "out-2.txt").write_text(document)
    args = ["--url-file", "urls", report, "out.txt", other]
    message = refused(capsys, *args, "out-2.txt")
    assert f"{report} for endpoint 2" in message
    assert (workdir / "out-2.txt").read_text() == document
    if other != "--baseline":
        parse(*args, "out.txt")  # With two endpoints nothing else writes this name.


def test_one_endpoint_keeps_the_plain_name(workdir, capsys):
    (workdir / "urls").write_text("http://127.0.0.1:9/a\n")
    refused(capsys, "--url-file", "urls", "--csv", "out.csv", "--json", "out.csv")
    parse("--url-file", "urls", "--csv", "out.csv", "--json", "out-1.csv")
    assert endpoint_reports("a.csv", None) == [("--csv", "a.csv")]


def test_two_numbered_reports_that_are_one_file(workdir, capsys):
    (workdir / "out-1.csv").write_text("x")
    os.link("out-1.csv", "out-2.csv")
    refused(capsys, "--url-file", "urls", "--csv", "out.csv")


def test_devices_and_directories_are_left_alone(workdir):
    parse("http://127.0.0.1:9/", "--csv", os.devnull, "--html-report", os.devnull)
    # A directory cannot be written to, which the run reports for each of them.
    (workdir / "dir").mkdir()
    check_report_paths(endpoint_reports("dir", "dir", 2), None, None, "dir")
    check_report_paths(endpoint_reports("no/", None, 2))


@pytest.fixture
def target():
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            """Keep the test output quiet."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()
    server.server_close()
    thread.join()


def test_nothing_is_sent_and_the_baseline_survives(workdir, target, monkeypatch, capsys):
    url, hits = target
    monkeypatch.setattr(
        "sys.argv",
        ["pywrkr", url, "-n", "1", "--baseline", "run.json", "--html-report", "run.json"],
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 64
    assert "name the same file" in capsys.readouterr().err
    assert hits == []
    assert (workdir / "run.json").read_text() == GOOD


def test_the_library_refuses_it_before_the_first_endpoint(workdir, target):
    url, hits = target
    entries = [UrlEntry(url=f"{url}/a"), UrlEntry(url=f"{url}/b")]
    config = BenchmarkConfig(
        url=url, connections=1, num_requests=1, csv_output="run.csv", json_output="run-1.csv"
    )
    with pytest.raises(ValueError, match="--json and --csv for endpoint 1 name the same file"):
        asyncio.run(run_multi_url(entries, config))
    assert hits == []
    assert not (workdir / "run-1.csv").exists()
