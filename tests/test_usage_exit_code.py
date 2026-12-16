"""Usage errors exit 64 (sysexits EX_USAGE); 2 means only a breached threshold (#371).

The rule: 64 when the command line, or a file or path it names, is invalid
before any request is sent. 1 when something fails after the run starts.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from pywrkr import compare, exit_codes
from pywrkr.api import EXIT_THRESHOLD_BREACH
from pywrkr.main import _build_parser, _Parser

SRC = Path(__file__).resolve().parent.parent / "src" / "pywrkr"
UNREACHABLE = "http://127.0.0.1:9/"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def server():
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/"
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)


def cli(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pywrkr", *argv],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.fixture
def results_file(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "duration_sec": 1.0,
                "total_requests": 10,
                "total_errors": 0,
                "requests_per_sec": 10.0,
                "latency": {"mean": 0.01, "p50": 0.01, "p95": 0.02, "p99": 0.03, "max": 0.04},
                "percentiles": {"50": 0.01, "95": 0.02, "99": 0.03},
                "config": {"url": "http://x/", "connections": 1},
            }
        )
    )
    return str(path)


# ---------------------------------------------------------------------------
# The constant and its places
# ---------------------------------------------------------------------------


def test_exit_usage_is_exported_and_is_64():
    assert exit_codes.EXIT_USAGE == 64
    assert "EXIT_USAGE" in exit_codes.__all__
    assert "usage" in (exit_codes.__doc__ or "").lower()
    assert "also use 2" not in (exit_codes.__doc__ or "")


def test_old_import_paths_keep_working():
    assert compare.EXIT_USAGE is exit_codes.EXIT_USAGE
    assert compare.EXIT_USAGE == 64
    assert EXIT_THRESHOLD_BREACH == exit_codes.EXIT_THRESHOLD == 2


def test_usage_never_combines_with_a_run_verdict():
    assert exit_codes.combine_exit_codes(exit_codes.EXIT_USAGE, 2) == 64
    assert exit_codes.combine_exit_codes(exit_codes.EXIT_USAGE) == 64
    assert exit_codes.combine_exit_codes(exit_codes.EXIT_USAGE, 130) == 130


# ---------------------------------------------------------------------------
# Every parser reports usage errors as 64
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["--no-such-flag", UNREACHABLE],
        ["-c", "notanumber", UNREACHABLE],
        ["-u", "0", "-d", "2", UNREACHABLE],
        ["--threshold", "bogus expression", UNREACHABLE],
        ["--fail-on", "nope", "--baseline", "b.json", UNREACHABLE],
        ["--master", UNREACHABLE],
        [],
        ["har-import", "--no-such-flag"],
        ["har-import"],
        ["openapi-import", "--no-such-flag"],
        ["compare", "--no-such-flag"],
        ["compare", "only-one.json"],
        ["summary", "--no-such-flag"],
        ["summary"],
    ],
    ids=lambda a: " ".join(a)[:40] or "no-args",
)
def test_bad_command_line_exits_64(argv):
    proc = cli(*argv)
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert "usage:" in proc.stderr


def test_error_message_format_is_the_argparse_one():
    proc = cli("--no-such-flag", UNREACHABLE)
    assert re.search(r"^pywrkr: error: ", proc.stderr, re.M) or "error:" in proc.stderr


def test_every_parser_is_a_usage_parser():
    from pywrkr import main as m

    parsers = [
        m._build_parser(),
        m._build_har_import_parser(),
        m._build_compare_parser(),
        m._build_summary_parser(),
        m._build_openapi_import_parser(),
    ]
    assert all(isinstance(p, _Parser) for p in parsers)
    assert isinstance(_build_parser(), _Parser)


def test_parser_error_exits_with_exit_usage(capsys):
    parser = _Parser(prog="x")
    with pytest.raises(SystemExit) as exc:
        parser.error("boom")
    assert exc.value.code == exit_codes.EXIT_USAGE
    assert "x: error: boom" in capsys.readouterr().err


def test_subparsers_inherit_the_usage_parser(capsys):
    parser = _Parser(prog="x")
    sub = parser.add_subparsers(parser_class=_Parser).add_parser("y")
    with pytest.raises(SystemExit) as exc:
        sub.error("boom")
    assert exc.value.code == 64


# ---------------------------------------------------------------------------
# Threshold / autofind keep 2
# ---------------------------------------------------------------------------


def test_threshold_breach_exits_2(server):
    proc = cli(server, "-n", "5", "-c", "1", "--threshold", "p50 < 0.00001ms")
    assert proc.returncode == 2, proc.stdout + proc.stderr


def test_autofind_not_sustainable_exits_2(server):
    proc = cli(
        server,
        "--autofind",
        "--max-p95",
        "0.0000001",
        "--start-users",
        "1",
        "--max-users",
        "2",
        "--step-duration",
        "1",
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr


def test_clean_run_exits_0(server):
    assert cli(server, "-n", "3", "-c", "1").returncode == 0


# ---------------------------------------------------------------------------
# 64 versus 1: inputs named on the command line
# ---------------------------------------------------------------------------


def test_missing_output_parent_directory_exits_64(server, tmp_path):
    proc = cli(server, "-n", "3", "--json", str(tmp_path / "nope" / "r.json"))
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert "parent directory does not exist" in proc.stderr


def test_unwritable_output_after_the_run_starts_exits_1(server, tmp_path):
    # A directory passes the parent check and fails when the run writes it.
    proc = cli(server, "-n", "3", "--json", str(tmp_path))
    assert proc.returncode == 1, proc.stdout + proc.stderr


def test_missing_baseline_is_left_to_the_post_run_check(server, tmp_path):
    # A missing file may be created by another job during the run, so it is not
    # rejected up front: the run happens, then the comparison fails with 1.
    proc = cli(server, "-n", "2", "--baseline", str(tmp_path / "nope.json"))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "Total Requests" in proc.stdout or "Requests/sec" in proc.stdout


def test_bad_baseline_content_exits_64(server, tmp_path):
    bad = tmp_path / "b.json"
    bad.write_text("not json")
    proc = cli(server, "-n", "1", "--baseline", str(bad))
    assert proc.returncode == 64, proc.stdout + proc.stderr


def test_rolling_glob_on_the_first_run_exits_1_and_still_saves(server, tmp_path):
    (tmp_path / "runs").mkdir()
    out = tmp_path / "runs" / "new.json"
    proc = cli(
        server, "-n", "3", "--baseline", str(tmp_path / "runs" / "*.json"),
        "--save-baseline", str(out),
    )  # fmt: skip
    # Nothing to compare with yet (#432): the run no longer reads itself. It still
    # saves, so the next run of the rolling job has a file to compare with.
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "matched no files" in proc.stderr
    assert out.exists()


def test_same_baseline_spelled_two_ways_exits_64(server, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    proc = cli(server, "-n", "3", "--baseline", "./b.json", "--save-baseline", "b.json")
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert "name the same file" in proc.stderr


def test_malformed_baseline_that_is_also_the_save_path_exits_64(server, tmp_path):
    path = tmp_path / "b.json"
    path.write_text("garbage")
    proc = cli(server, "-n", "3", "--baseline", str(path), "--save-baseline", str(path))
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert path.read_text() == "garbage"


def test_url_file_result_as_baseline_exits_64(server, tmp_path):
    multi = tmp_path / "multi.json"
    multi.write_text(json.dumps({"mode": "multi_url", "endpoint_count": 1, "endpoints": [{}]}))
    proc = cli(server, "-n", "1", "--baseline", str(multi))
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert "--url-file result" in proc.stderr
    assert "Requests per second" not in proc.stdout


def test_baseline_glob_with_a_malformed_match_exits_64(server, tmp_path):
    (tmp_path / "a.json").write_text("garbage")
    proc = cli(server, "-n", "1", "--baseline", str(tmp_path / "*.json"))
    assert proc.returncode == 64, proc.stdout + proc.stderr


def test_baseline_that_this_run_saves_exits_64_before_any_request(server, tmp_path):
    path = tmp_path / "b.json"
    proc = cli(server, "-n", "3", "--baseline", str(path), "--save-baseline", str(path))
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert not path.exists()


def test_bad_ca_bundle_exits_64(tmp_path):
    proc = cli(
        "https://127.0.0.1:1/", "-n", "1", "--ssl-verify", "--ca-bundle", str(tmp_path / "x.pem")
    )
    assert proc.returncode == 64, proc.stdout + proc.stderr


def test_all_failed_still_exits_1():
    assert cli(UNREACHABLE, "-n", "2", "-c", "1").returncode == 1


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


def test_compare_missing_file_exits_64(results_file, tmp_path):
    proc = cli("compare", results_file, str(tmp_path / "gone.json"))
    assert proc.returncode == 64, proc.stdout + proc.stderr


def test_compare_bad_json_exits_64(results_file, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    assert cli("compare", results_file, str(bad)).returncode == 64


def test_compare_bad_rule_exits_64(results_file):
    proc = cli("compare", results_file, results_file, "--fail-on", "nope")
    assert proc.returncode == 64, proc.stdout + proc.stderr


def test_compare_clean_exits_0(results_file):
    assert cli("compare", results_file, results_file).returncode == 0


def _autofind_file(tmp_path, shape: str) -> str:
    """Write an --autofind result with the real writer, in one of its shapes."""
    from pywrkr.config import AutofindConfig, StepResult
    from pywrkr.workers import _write_autofind_json

    path = tmp_path / f"af-{shape}.json"
    config = AutofindConfig(url="http://127.0.0.1:1/", json_output=str(path), tags={"env": "t"})
    ok = StepResult(1, 10.0, 0.01, 0.02, 0.03, 0.0, 10, 0, True)
    if shape == "interrupted":
        cut = StepResult(2, 5.0, 0.01, 0.02, 0.03, 0.0, 5, 0, False, interrupted=True)
        _write_autofind_json(config, [ok, cut], None, "2026-12-16T10:00:00+00:00")
    else:
        _write_autofind_json(config, [ok], 1, "2026-12-16T10:00:00+00:00")
    if shape == "older":
        # 4.0.2 and earlier: no schema_version, config or tags.
        data = json.loads(path.read_text())
        for key in ("schema_version", "config", "tags"):
            del data[key]
        assert "mode" not in data
        path.write_text(json.dumps(data))
    return str(path)


AUTOFIND_SHAPES = ["current", "older", "interrupted"]


def _assert_autofind_refusal(proc, marker: str) -> None:
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert "is an --autofind result" in proc.stderr
    assert marker in proc.stderr
    assert "does not look like pywrkr" not in proc.stderr
    assert not proc.stdout


@pytest.mark.parametrize("shape", AUTOFIND_SHAPES)
def test_autofind_result_is_named_by_compare_and_baseline(shape, results_file, tmp_path):
    af = _autofind_file(tmp_path, shape)
    urls = tmp_path / "urls.txt"
    urls.write_text("http://127.0.0.1:1/\n")
    single = "-u N, without --autofind"
    for args in (
        ("compare", af, results_file),
        ("compare", results_file, af),
        ("http://127.0.0.1:1/", "--baseline", af),
        ("http://127.0.0.1:1/", "--baseline", str(tmp_path / "af-*.json")),
        ("summary", results_file, "--baseline", af),
    ):
        _assert_autofind_refusal(cli(*args), single)
    # --url-file wants a --url-file baseline, and says so.
    proc = cli("--url-file", str(urls), "--baseline", af)
    _assert_autofind_refusal(proc, "--url-file needs a baseline")
    assert "single-run result" not in proc.stderr


@pytest.mark.parametrize("shape", AUTOFIND_SHAPES)
def test_summary_renders_an_autofind_result(shape, tmp_path):
    proc = cli("summary", _autofind_file(tmp_path, shape))
    assert proc.returncode == 0, proc.stderr
    assert "| Users | req/s |" in proc.stdout
    assert "| Metric | Value |" not in proc.stdout


@pytest.mark.parametrize("shape", AUTOFIND_SHAPES)
def test_summary_refuses_gates_on_an_autofind_result(shape, results_file, tmp_path):
    af = _autofind_file(tmp_path, shape)
    for gate in (
        ("--threshold", "p95 < 500ms"),
        ("--baseline", results_file),
        ("--baseline", results_file, "--fail-on", "p95 > +10%"),
    ):
        _assert_autofind_refusal(cli("summary", af, *gate), "-u N, without --autofind")


@pytest.mark.parametrize("shape", AUTOFIND_SHAPES)
def test_autofind_result_in_process(shape, results_file, tmp_path):
    af = _autofind_file(tmp_path, shape)
    data = json.loads(Path(af).read_text())
    assert compare.is_autofind_result(data)
    with pytest.raises(compare.ResultsError, match="is an --autofind result"):
        compare.load_results(af)
    with pytest.raises(compare.ResultsError, match="is an --autofind result"):
        compare.load_baseline(af)
    with pytest.raises(compare.ResultsError, match="is an --autofind result"):
        compare.load_baseline(str(tmp_path / "af-*.json"))
    from pywrkr.multi_baseline import load_multi_baseline

    with pytest.raises(compare.ResultsError, match="--url-file needs a baseline"):
        load_multi_baseline(af)


def test_is_autofind_result_leaves_other_files_alone(results_file):
    assert not compare.is_autofind_result(json.loads(Path(results_file).read_text()))
    assert not compare.is_autofind_result({"mode": "multi_url", "endpoints": []})
    assert compare.is_autofind_result({"max_sustainable_users": None, "steps": []})


def test_summary_missing_file_exits_64(tmp_path):
    assert cli("summary", str(tmp_path / "gone.json")).returncode == 64


def test_summary_bad_threshold_exits_64(results_file):
    assert cli("summary", results_file, "--threshold", "garbage").returncode == 64


def test_summary_fail_on_without_baseline_exits_64(results_file):
    assert cli("summary", results_file, "--fail-on", "p95 > +10%").returncode == 64


def test_summary_missing_baseline_exits_64(results_file, tmp_path):
    proc = cli("summary", results_file, "--baseline", str(tmp_path / "gone.json"))
    assert proc.returncode == 64


def test_summary_threshold_breach_is_still_2(results_file):
    assert cli("summary", results_file, "--threshold", "p95 < 1ms").returncode == 2


def test_har_import_missing_input_exits_64(tmp_path):
    assert cli("har-import", str(tmp_path / "gone.har")).returncode == 64


def test_har_import_invalid_input_exits_64(tmp_path):
    bad = tmp_path / "bad.har"
    bad.write_text("{}")
    assert cli("har-import", str(bad)).returncode == 64


def test_har_import_unwritable_output_exits_1(tmp_path):
    har = tmp_path / "ok.har"
    har.write_text(
        json.dumps(
            {
                "log": {
                    "entries": [
                        {
                            "request": {"url": "http://h/x", "method": "GET", "headers": []},
                            "response": {"status": 200},
                        }
                    ]
                }
            }
        )
    )
    # The output is a directory: the input is fine, the write fails.
    proc = cli("har-import", str(har), "-o", str(tmp_path))
    assert proc.returncode == 1, proc.stdout + proc.stderr


def test_openapi_import_missing_input_exits_64(tmp_path):
    assert cli("openapi-import", str(tmp_path / "gone.yaml")).returncode == 64


def test_openapi_import_unwritable_output_exits_1(tmp_path):
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "t", "version": "1"},
                "servers": [{"url": "http://localhost:9"}],
                "paths": {"/a": {"get": {"responses": {"200": {"description": "ok"}}}}},
            }
        )
    )
    proc = cli("openapi-import", str(spec), "-o", str(tmp_path))
    assert proc.returncode == 1, proc.stdout + proc.stderr


# ---------------------------------------------------------------------------
# Contract: no bare exit(1)/exit(2) on a usage path
# ---------------------------------------------------------------------------


def test_no_bare_numeric_exit_on_usage_paths():
    """A usage path must exit EXIT_USAGE (or call parser.error), never a literal."""
    text = (SRC / "main.py").read_text(encoding="utf-8")
    hits = re.findall(r"sys\.exit\((\d+)\)", text)
    # The single "master returned nothing" 1 is the only literal (130 is EXIT_INTERRUPTED).
    assert sorted(hits) == ["1"], hits
    for path in SRC.glob("*.py"):
        body = path.read_text(encoding="utf-8")
        assert "EXIT_USAGE = 1" not in body
        assert not re.search(r"parser\.exit\(\s*[12]\b", body)
    # Nothing aliases a usage code onto another one any more.
    assert "_EXIT_FAILED" not in (SRC / "compare.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Review follow-ups: strict-config, remote spec fetch, missing output directory
# ---------------------------------------------------------------------------


def test_compare_strict_config_mismatch_exits_1(results_file, tmp_path):
    other = json.loads(Path(results_file).read_text())
    other["config"]["connections"] = 99
    path = tmp_path / "other.json"
    path.write_text(json.dumps(other))
    proc = cli("compare", results_file, str(path), "--strict-config")
    assert proc.returncode == 1, proc.stdout + proc.stderr


def test_har_import_missing_output_directory_exits_64(tmp_path):
    har = tmp_path / "ok.har"
    har.write_text(
        json.dumps(
            {
                "log": {
                    "entries": [
                        {
                            "request": {"url": "http://h/x", "method": "GET", "headers": []},
                            "response": {"status": 200},
                        }
                    ]
                }
            }
        )
    )
    proc = cli("har-import", str(har), "-o", str(tmp_path / "nope" / "s.json"))
    assert proc.returncode == 64, proc.stdout + proc.stderr


def test_openapi_import_missing_output_directory_exits_64(tmp_path):
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "t", "version": "1"},
                "servers": [{"url": "http://localhost:9"}],
                "paths": {"/a": {"get": {"responses": {"200": {"description": "ok"}}}}},
            }
        )
    )
    proc = cli("openapi-import", str(spec), "-o", str(tmp_path / "nope" / "s.json"))
    assert proc.returncode == 64, proc.stdout + proc.stderr


class _SpecHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        code = {"/missing": 404, "/boom": 503}.get(self.path, 200)
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def spec_server():
    httpd = HTTPServer(("127.0.0.1", 0), _SpecHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)


def test_openapi_import_remote_4xx_exits_64(spec_server):
    assert cli("openapi-import", spec_server + "/missing").returncode == 64


def test_openapi_import_remote_5xx_exits_1(spec_server):
    assert cli("openapi-import", spec_server + "/boom").returncode == 1


def test_openapi_import_remote_refused_connection_exits_1():
    assert cli("openapi-import", "http://127.0.0.1:9/spec.json").returncode == 1


def test_openapi_import_remote_invalid_spec_exits_64(spec_server):
    # 200 with an empty body: fetched fine, but not an OpenAPI document.
    assert cli("openapi-import", spec_server + "/empty").returncode == 64


def test_spec_fetch_error_is_a_spec_error():
    from pywrkr.openapi_import import SpecError, SpecFetchError

    assert issubclass(SpecFetchError, SpecError)


# ---------------------------------------------------------------------------
# In-process checks of the same paths (the subprocess tests above do not count
# towards coverage)
# ---------------------------------------------------------------------------


def _ns(**kw):
    base = {"baseline": None, "save_baseline": None, "autofind": False}
    base.update(kw)
    return argparse.Namespace(**base)


def test_check_baseline_input_in_process(results_file, tmp_path, monkeypatch, capsys):
    from pywrkr.main import _check_baseline_input

    _check_baseline_input(_ns())  # no baseline
    _check_baseline_input(_ns(baseline=results_file))  # valid
    _check_baseline_input(_ns(baseline=str(tmp_path / "gone.json")))  # missing: post-run
    _check_baseline_input(_ns(baseline=str(tmp_path / "none-*.json")))  # empty glob
    bad = tmp_path / "bad.json"
    bad.write_text("garbage")
    _check_baseline_input(_ns(baseline=str(bad), autofind=True))  # autofind skips
    monkeypatch.chdir(tmp_path)
    for baseline, save in ((str(bad), str(bad)), ("./bad.json", "bad.json")):  # same file (#432)
        with pytest.raises(SystemExit) as same:
            _check_baseline_input(_ns(baseline=baseline, save_baseline=save))
        assert same.value.code == 64
    for spec in (str(bad), str(tmp_path / "ba*.json")):
        with pytest.raises(SystemExit) as exc:
            _check_baseline_input(_ns(baseline=spec))
        assert exc.value.code == 64
    assert "not valid JSON" in capsys.readouterr().err


@pytest.mark.parametrize(
    "exc,output,expected",
    [
        (FileNotFoundError(2, "No such file", "/x/out.json"), "/x/out.json", 64),
        (PermissionError(13, "denied", "/x/out.json"), "/x/out.json", 1),
        (PermissionError(13, "denied", "/x/in.har"), "/x/out.json", 64),
        (OSError("no filename"), None, 64),
    ],
)
def test_import_oserror_exit_codes(exc, output, expected):
    from pywrkr.main import _exit_for_import_oserror

    with pytest.raises(SystemExit) as raised:
        _exit_for_import_oserror(exc, output)
    assert raised.value.code == expected


def test_openapi_import_fetch_error_exits_1_in_process(monkeypatch):
    from pywrkr.main import _build_openapi_import_parser, _run_openapi_import
    from pywrkr.openapi_import import SpecError, SpecFetchError

    args = _build_openapi_import_parser().parse_args(["http://127.0.0.1:9/s.json"])
    for error, code in ((SpecFetchError("down"), 1), (SpecError("bad"), 64)):

        def boom(*a, error=error, **k):
            raise error

        monkeypatch.setattr("pywrkr.main.convert_openapi", boom)
        with pytest.raises(SystemExit) as exc:
            _run_openapi_import(args)
        assert exc.value.code == code
    monkeypatch.setattr(
        "pywrkr.main.convert_openapi",
        lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "d", "x")),
    )
    with pytest.raises(SystemExit) as exc:
        _run_openapi_import(args)
    assert exc.value.code == 64


def test_unwritable_baseline_after_the_run_is_1(tmp_path, capsys):
    from pywrkr.config import BenchmarkConfig, WorkerStats
    from pywrkr.reporting import run_baseline_gate

    cfg = BenchmarkConfig(url="http://x/", save_baseline=str(tmp_path / "no" / "b.json"))
    stats = WorkerStats()
    assert run_baseline_gate(stats, 1.0, 1, cfg, None) == exit_codes.EXIT_FAILED


@pytest.mark.parametrize(
    "failure,expected",
    [
        ("http503", "SpecFetchError"),
        ("http404", "SpecError"),
        ("refused", "SpecFetchError"),
        ("timeout", "SpecFetchError"),
        ("value", "SpecError"),
    ],
)
def test_fetch_remote_classifies_failures(failure, expected, monkeypatch):
    import urllib.error
    import urllib.request

    from pywrkr import openapi_import as oi

    def fake(request, timeout=None, context=None):
        if failure.startswith("http"):
            raise urllib.error.HTTPError(request.full_url, int(failure[4:]), "x", {}, None)
        raise {
            "refused": urllib.error.URLError("refused"),
            "timeout": TimeoutError("timed out"),
            "value": ValueError("bad url"),
        }[failure]

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    with pytest.raises(oi.SpecError) as exc:
        oi._fetch_remote("http://127.0.0.1:9/s.json")
    assert type(exc.value).__name__ == expected


def test_har_import_output_that_is_a_directory_exits_1_in_process(tmp_path, capsys):
    from pywrkr.main import _build_har_import_parser, _run_har_import

    har = tmp_path / "ok.har"
    har.write_text(
        json.dumps(
            {
                "log": {
                    "entries": [
                        {
                            "request": {"url": "http://h/x", "method": "GET", "headers": []},
                            "response": {"status": 200},
                        }
                    ]
                }
            }
        )
    )
    args = _build_har_import_parser().parse_args([str(har), "-o", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        _run_har_import(args)
    assert exc.value.code == 1
    assert "Error:" in capsys.readouterr().err


# --- --url-file with --save-baseline / --baseline (#412) ---------------------------


class _CountingHandler(BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):  # noqa: N802
        type(self).hits += 1
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture
def counting_server():
    handler = type("_Counting", (_CountingHandler,), {"hits": 0})
    httpd = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/", handler
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)


@pytest.mark.parametrize(
    "extra",
    [
        ["--fail-on", "p95 > +10%"],
        ["--strict-config"],
    ],
    ids=["fail-on-only", "strict-config-only"],
)
def test_url_file_with_baseline_flags_exits_64_and_sends_nothing(counting_server, tmp_path, extra):
    url, handler = counting_server
    urls = tmp_path / "urls.txt"
    urls.write_text(f"{url}a\n{url}b\n", encoding="utf-8")
    proc = cli("--url-file", str(urls), "-n", "2", *extra)
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert handler.hits == 0
    assert not (tmp_path / "base.json").exists()


# ---------------------------------------------------------------------------
# Unusable values in a baseline file (#434)
# ---------------------------------------------------------------------------


def _baseline_doc(**overrides):
    doc = {
        "schema_version": 1,
        "duration_sec": 1.0,
        "total_requests": 10,
        "total_errors": 0,
        "requests_per_sec": 10.0,
        "latency": {"mean": 0.01},
        "percentiles": {"p95": 0.02},
        "config": {"url_host": "127.0.0.1", "connections": 1},
    }
    doc.update(overrides)
    return doc


@pytest.mark.parametrize("steps", [[1], {"a": 1}], ids=["list", "block-not-object"])
def test_baseline_with_malformed_step_stats_exits_64_before_any_request(
    counting_server, tmp_path, steps
):
    url, handler = counting_server
    path = tmp_path / "b.json"
    path.write_text(json.dumps(_baseline_doc(step_stats=steps)))
    proc = cli(url, "-n", "5", "--baseline", str(path), "--fail-on", "p95 > +10%")
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert handler.hits == 0
    assert "Traceback" not in proc.stderr
    assert "step_stats" in proc.stderr
    assert len(proc.stderr.strip().splitlines()) == 1


def test_run_time_gate_with_a_nan_baseline_exits_3(server, tmp_path):
    path = tmp_path / "b.json"
    path.write_text(json.dumps(_baseline_doc(percentiles={"p95": "@@"})).replace('"@@"', "NaN"))
    proc = cli(server, "-n", "5", "--baseline", str(path), "--fail-on", "p95 > +10%")
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "[UNKNOWN] p95" in proc.stdout
    assert "Traceback" not in proc.stderr
