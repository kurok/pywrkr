"""Usage errors exit 64 (sysexits EX_USAGE); 2 means only a breached threshold (#371).

The rule: 64 when the command line, or a file or path it names, is invalid
before any request is sent. 1 when something fails after the run starts.
"""

from __future__ import annotations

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


def test_missing_baseline_exits_64_before_any_request(tmp_path):
    proc = cli(UNREACHABLE, "-n", "1", "--baseline", str(tmp_path / "nope.json"))
    assert proc.returncode == 64, proc.stdout + proc.stderr
    assert "Total Requests" not in proc.stdout


def test_bad_baseline_content_exits_64(server, tmp_path):
    bad = tmp_path / "b.json"
    bad.write_text("not json")
    proc = cli(server, "-n", "1", "--baseline", str(bad))
    assert proc.returncode == 64, proc.stdout + proc.stderr


def test_baseline_that_this_run_saves_is_not_checked_up_front(server, tmp_path):
    path = tmp_path / "b.json"
    proc = cli(server, "-n", "3", "--baseline", str(path), "--save-baseline", str(path))
    assert proc.returncode == 0, proc.stdout + proc.stderr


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
    # 130 (interrupted) and the single "master returned nothing" 1 are the only literals.
    assert sorted(hits) == ["1", "130"], hits
    for path in SRC.glob("*.py"):
        body = path.read_text(encoding="utf-8")
        assert "EXIT_USAGE = 1" not in body
        assert not re.search(r"parser\.exit\(\s*[12]\b", body)
    # Nothing aliases a usage code onto another one any more.
    assert "_EXIT_FAILED" not in (SRC / "compare.py").read_text(encoding="utf-8")
