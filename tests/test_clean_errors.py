"""Clean errors for unwritable output files and a bad --ca-bundle (#358)."""

from __future__ import annotations

import os
import stat
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

import pywrkr
from pywrkr.backends import (
    CABundleError,
    check_ca_bundle,
    ssl_context_from,
    validate_ca_bundle,
)
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, SSLConfig, WorkerStats
from pywrkr.distributed import check_worker_target
from pywrkr.openapi_import import SpecError, _fetch_remote
from pywrkr.reporting import _write_output_files, print_results, write_output
from tests.helpers import OPENSSL, make_test_ca, run_main


def _unverified_with_bundle(path: str) -> SSLConfig:
    """A bundle with verification off: only reachable by setting the field after
    construction, since a bundle given to the constructor implies verify (#491)."""
    cfg = SSLConfig(ca_bundle=path)
    cfg.verify = False
    return cfg


CAN_RESTRICT = os.name != "nt" and (not hasattr(os, "geteuid") or os.geteuid() != 0)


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


@pytest.fixture
def ro_dir(tmp_path):
    if not CAN_RESTRICT:
        pytest.skip("needs a non-root POSIX user to make a directory read-only")
    d = tmp_path / "ro"
    d.mkdir()
    d.chmod(stat.S_IRUSR | stat.S_IXUSR)
    yield d
    d.chmod(stat.S_IRWXU)


def test_write_output_returns_false_and_prints(capsys):
    def boom():
        raise PermissionError(13, "Permission denied")

    assert write_output("JSON results", "/x/y.json", boom) is False
    err = capsys.readouterr().err
    assert err == "Error: cannot write JSON results to /x/y.json: Permission denied\n"
    assert write_output("JSON results", "/x/y.json", lambda: None) is True


def test_write_output_does_not_swallow_value_errors():
    def bad():
        raise ValueError("Out of range float values are not JSON compliant")

    with pytest.raises(ValueError):
        write_output("JSON results", "/x", bad)


def _stats() -> WorkerStats:
    s = WorkerStats()
    s.total_requests = 1
    s.latencies = [0.01]
    return s


def test_write_output_files_keeps_writing_after_a_failure(tmp_path, capsys):
    csv_path = tmp_path / "p.csv"
    config = BenchmarkConfig(
        url="http://x/", json_output=str(tmp_path / "missing" / "r.json"), csv_output=str(csv_path)
    )
    ok = _write_output_files(_stats(), 1.0, 1, config, file=StringIO())
    assert ok is False
    assert csv_path.exists()
    assert "cannot write JSON results" in capsys.readouterr().err


def test_print_results_returns_true_when_fine(tmp_path):
    config = BenchmarkConfig(url="http://x/", json_output=str(tmp_path / "r.json"))
    assert print_results(_stats(), 1.0, 1, 0.0, config, file=StringIO()) is True


@pytest.mark.skipif(OPENSSL is None, reason="needs openssl")
class TestValidateCaBundle(unittest.TestCase):
    def test_cases(self):
        with TemporaryDirectory() as tmp:
            d = Path(tmp)
            ca = make_test_ca(d)
            validate_ca_bundle(str(ca))
            bogus = d / "bogus.txt"
            bogus.write_text("not a certificate\n")
            for path, reason in (
                (str(d / "nope.pem"), "no such file"),
                (str(d), "directory"),
                (str(bogus), "not a valid CA bundle"),
            ):
                with self.subTest(path=path):
                    with self.assertRaises(CABundleError) as ctx:
                        validate_ca_bundle(path, "--ca-bundle")
                    self.assertTrue(str(ctx.exception).startswith(f"--ca-bundle {path}: "))
                    self.assertIn(reason, str(ctx.exception))
                    with self.assertRaises(CABundleError):
                        ssl_context_from(SSLConfig(verify=True, ca_bundle=path))

    def test_run_raises_cabundle_error(self):
        with self.assertRaises(CABundleError):
            pywrkr.run(
                "https://127.0.0.1:1/",
                duration=0.2,
                ssl_config=SSLConfig(verify=True, ca_bundle="/nope.pem"),
            )

    def test_fetch_remote_raises_spec_error(self):
        with self.assertRaises(SpecError) as ctx:
            _fetch_remote(
                "https://127.0.0.1:1/spec.json", SSLConfig(verify=True, ca_bundle="/nope.pem")
            )
        self.assertIn("no such file", str(ctx.exception))

    def test_worker_refuses_a_bad_bundle_only_when_it_would_use_it(self):
        bad = SSLConfig(verify=True, ca_bundle="/only/on/master.pem")
        with self.assertRaises(CABundleError):
            check_worker_target(BenchmarkConfig(url="https://10.0.0.1/", ssl_config=bad))
        check_worker_target(BenchmarkConfig(url="http://10.0.0.1/", ssl_config=bad))
        check_worker_target(
            BenchmarkConfig(url="https://10.0.0.1/", ssl_config=_unverified_with_bundle("/x.pem"))
        )
        steps = [
            ScenarioStep(path="/x"),
            ScenarioStep(path="wss://10.0.0.1/", ws="wss://10.0.0.1/"),
        ]
        with self.assertRaisesRegex(CABundleError, "ca_bundle from master /only/on/master.pem"):
            check_worker_target(
                BenchmarkConfig(
                    url="http://10.0.0.1/", ssl_config=bad, scenario=Scenario(steps=steps)
                )
            )

    def test_check_ca_bundle_rule(self):
        def step(url):
            return Scenario(steps=[ScenarioStep(path=url, ws=url if "://" in url else None)])

        good = SSLConfig(verify=True, ca_bundle="/nope.pem")
        cases = [
            (good, ["https://h/"], None, True),
            (good, ["HTTPS://h/"], None, True),
            (good, ["http://h/"], None, False),
            (good, ["ws://h/"], None, False),
            (good, ["wss://h/"], None, True),
            (good, ["http://h/"], step("wss://h/x"), True),
            (good, ["http://h/"], step("/plain"), False),
            (good, ["http://h/"], step("${d.u}"), False),
            # Valid HTTP step paths that urlparse rejects (#427 review).
            (good, ["http://h/"], step("//[x/y"), False),
            (good, ["http://h/"], step("//a]b/"), False),
            (good, ["http://h/"], step("//[${a}]/y"), False),
            (_unverified_with_bundle("/nope.pem"), ["https://h/"], None, False),
            (SSLConfig(verify=True, ca_bundle=None), ["https://h/"], None, False),
        ]
        for cfg, urls, scenario, expected in cases:
            with self.subTest(verify=cfg.verify, bundle=cfg.ca_bundle, urls=urls):
                if expected:
                    with self.assertRaisesRegex(CABundleError, "src /nope.pem: no such file"):
                        check_ca_bundle(cfg, urls, scenario, "src")
                else:
                    self.assertFalse(check_ca_bundle(cfg, urls, scenario, "src"))

    def test_a_run_that_follows_redirects_opens_the_bundle(self):
        good = SSLConfig(verify=True, ca_bundle="/nope.pem")
        with self.assertRaisesRegex(CABundleError, "src /nope.pem: no such file"):
            check_ca_bundle(good, ["http://h/"], None, "src", follow_redirects=True)
        unverified = _unverified_with_bundle("/nope.pem")
        self.assertFalse(check_ca_bundle(unverified, ["http://h/"], follow_redirects=True))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["--json", "--csv", "--html-report"])
def test_preflight_missing_parent_directory(flag, server):
    code, out, err = run_main(server, "-n", "5", flag, "/nonexistent-dir-358/x")
    assert code == 64
    assert "parent directory does not exist" in err
    assert "Requests per second" not in out and "Total Requests" not in out


def test_runtime_write_failure_keeps_report_and_exits_1(server, ro_dir):
    target = ro_dir / "r.json"
    code, out, err = run_main(server, "-n", "5", "--json", str(target))
    assert code == 1
    assert "Total Requests" in out or "Requests" in out
    assert f"Error: cannot write JSON results to {target}" in err


def test_threshold_breach_beats_write_failure(server, ro_dir):
    target = ro_dir / "r.json"
    code, out, err = run_main(
        server, "-n", "5", "--json", str(target), "--threshold", "p95 < 0.0001ms"
    )
    assert code == 2
    assert "cannot write JSON results" in err
    assert "p95" in out


def test_users_mode_write_failure(server, ro_dir):
    target = ro_dir / "r.csv"
    code, out, err = run_main(server, "-u", "2", "-d", "1", "--csv", str(target))
    assert code == 1
    assert "cannot write CSV percentile data" in err


def test_html_report_write_failure(server, ro_dir):
    code, _, err = run_main(server, "-n", "5", "--html-report", str(ro_dir / "r.html"))
    assert code == 1
    assert "cannot write HTML report" in err


def test_url_file_write_failure_reported_once(server, ro_dir, tmp_path):
    url_file = tmp_path / "urls.txt"
    url_file.write_text(f"{server}a\n{server}b\n")
    target = ro_dir / "r.json"
    code, _, err = run_main("--url-file", str(url_file), "-n", "3", "--json", str(target))
    assert code == 1
    assert err.count("cannot write JSON results") == 1


def test_autofind_write_failure(server, ro_dir):
    target = ro_dir / "r.json"
    code, _, err = run_main(
        "--autofind",
        server,
        "--start-users",
        "1",
        "--max-users",
        "2",
        "--step-duration",
        "1",
        "--json",
        str(target),
    )
    assert code in (1, 2)
    assert "cannot write JSON results" in err


@pytest.mark.skipif(OPENSSL is None, reason="needs openssl")
@pytest.mark.parametrize("kind", ["missing", "dir", "bogus"])
def test_bad_ca_bundle_with_https_exits_1(kind, tmp_path):
    path = {
        "missing": tmp_path / "nope.pem",
        "dir": tmp_path,
        "bogus": tmp_path / "bogus.txt",
    }[kind]
    if kind == "bogus":
        path.write_text("junk\n")
    code, out, err = run_main(
        "https://127.0.0.1:1/", "-n", "1", "--ssl-verify", "--ca-bundle", str(path)
    )
    assert code == 64
    assert f"Error: --ca-bundle {path}: " in err
    assert "Total Requests" not in out


def test_bad_ca_bundle_from_env_names_the_variable(monkeypatch):
    monkeypatch.setenv("PYWRKR_CA_BUNDLE", "/nope.pem")
    code, _, err = run_main("https://127.0.0.1:1/", "-n", "1", "--ssl-verify")
    assert code == 64
    assert "Error: PYWRKR_CA_BUNDLE /nope.pem: no such file" in err


def test_bad_ca_bundle_ignored_for_http_and_without_verify(server):
    code, _, err = run_main(server, "-n", "3", "--ssl-verify", "--ca-bundle", "/nope.pem")
    assert code == 0
    assert "--ca-bundle" not in err
    # --ca-bundle now implies verification (#491), so a bad bundle is reported
    # even without --ssl-verify instead of being ignored.
    code, _, err = run_main("https://127.0.0.1:1/", "-n", "1", "--ca-bundle", "/nope.pem")
    assert code == 64
    assert "Error: --ca-bundle /nope.pem: no such file" in err


@pytest.mark.parametrize("flag,kind", [("--csv", "CSV percentile data"), ("--html-report", "HTML")])
def test_url_file_csv_html_failure_reported_per_file(flag, kind, server, ro_dir, tmp_path):
    """One message per output file, never the same file twice (#449).

    ``--html-report`` and ``-e`` are per-endpoint documents in ``--url-file``
    mode (``out-1``, ``out-2``, ``out-3``), so an unwritable directory yields one
    message per endpoint, each naming its own file, and no duplicate.
    """
    url_file = tmp_path / "urls.txt"
    url_file.write_text(f"{server}a\n{server}b\n{server}c\n")
    target = ro_dir / "out"
    code, _, err = run_main("--url-file", str(url_file), "-n", "3", flag, str(target))
    assert code == 1
    messages = [line for line in err.splitlines() if f"cannot write {kind}" in line]
    assert len(messages) == 3
    assert len(set(messages)) == 3
    for index in (1, 2, 3):
        assert any(f"out-{index}" in line for line in messages)


def test_scenario_wss_step_under_http_base_checks_the_bundle(server, tmp_path):
    scenario = tmp_path / "s.json"
    scenario.write_text(
        '{"base_url": "%s", "steps": [{"ws": "wss://127.0.0.1:1/x"}]}' % server.rstrip("/")
    )
    code, _, err = run_main(
        "--scenario",
        str(scenario),
        "-u",
        "1",
        "-d",
        "1",
        "--ssl-verify",
        "--ca-bundle",
        "/nope.pem",
    )
    assert code == 64
    assert "Error: --ca-bundle /nope.pem: no such file" in err


def test_mid_run_ca_bundle_error_is_a_clean_exit(server):
    async def boom(config):
        raise CABundleError("ca_bundle /gone.pem: no such file")

    with patch("pywrkr.main.run_benchmark", boom):
        code, _, err = run_main(server, "-n", "1")
    assert code == 1
    assert "Error: ca_bundle /gone.pem: no such file" in err


def test_save_baseline_preflight(server):
    code, _, err = run_main(server, "-n", "1", "--save-baseline", "/nonexistent-358/b.json")
    assert code == 64
    assert "parent directory does not exist" in err


def test_missing_env_bundle_is_reported_once(monkeypatch, caplog):
    monkeypatch.setenv("PYWRKR_CA_BUNDLE", "/nope.pem")
    code, _, err = run_main("https://127.0.0.1:1/", "-n", "1", "--ssl-verify")
    assert code == 64
    assert "PYWRKR_CA_BUNDLE path does not exist" not in caplog.text + err


def test_unused_missing_env_bundle_still_warns(server, monkeypatch, caplog):
    monkeypatch.setenv("PYWRKR_CA_BUNDLE", "/nope.pem")
    code, _, err = run_main(server, "-n", "1", "--ssl-verify")
    assert code == 0
    assert (caplog.text + err).count("PYWRKR_CA_BUNDLE path does not exist") == 1


@pytest.mark.parametrize("flag,kind", [("--csv", "CSV percentile data"), ("--html-report", "HTML")])
@pytest.mark.parametrize("shape", ["trailing-slash", "existing-dir"])
@pytest.mark.parametrize("urls", [1, 2])
def test_directory_output_path_fails_as_in_single_url_mode(
    flag, kind, shape, urls, server, tmp_path
):
    """A directory given to --html-report / -e is never turned into a sibling file (#449).

    With one URL the write fails; with two or more ``--url-file`` entries it must
    fail the same way, not write ``reports-1`` and ``reports-2`` next to it.
    """
    target = tmp_path / "reports"
    target.mkdir()
    path = str(target) if shape == "existing-dir" else f"{target}/"
    argv = [flag, path]
    if urls == 1:
        argv = [server, "-n", "3", *argv]
    else:
        url_file = tmp_path / "urls.txt"
        url_file.write_text(f"{server}a\n{server}b\n")
        argv = ["--url-file", str(url_file), "-n", "4", *argv]
    code, _, err = run_main(*argv)
    assert code == 1
    assert err.count(f"cannot write {kind}") == 1  # once, not once per endpoint
    assert "Is a directory" in err
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("reports")) == ["reports"]


@pytest.mark.parametrize("command", ["main", "openapi-import"])
@pytest.mark.parametrize("ca_bundle", ["", "   "])
@pytest.mark.parametrize("has_env_fallback", [False, True])
def test_explicit_empty_ca_bundle_is_usage_error_even_with_env_fallback(
    command, ca_bundle, has_env_fallback, monkeypatch, tmp_path, server
):
    monkeypatch.delenv("PYWRKR_SSL_VERIFY", raising=False)
    monkeypatch.delenv("PYWRKR_CA_BUNDLE", raising=False)
    if has_env_fallback:
        monkeypatch.setenv("PYWRKR_CA_BUNDLE", "/valid/environment-fallback.pem")
    if command == "main":
        argv = (server, "-n", "1", "--ca-bundle", ca_bundle)
    else:
        spec = tmp_path / "openapi.json"
        spec.write_text('{"openapi":"3.0.0","info":{"title":"test","version":"1"},"paths":{}}')
        argv = (
            "openapi-import",
            str(spec),
            "-o",
            str(tmp_path / "scenario.json"),
            "--ca-bundle",
            ca_bundle,
        )

    code, _, err = run_main(*argv)

    assert code == 64
    assert "--ca-bundle" in err
    assert "empty" in err.lower() or "whitespace" in err.lower()
    assert "Traceback" not in err
