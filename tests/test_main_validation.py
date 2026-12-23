"""Tests for main.py CLI validation paths and mode dispatch.

Targets uncovered lines in main.py validation functions:
_validate_url_and_mode, _validate_load_params, _validate_rate_and_traffic,
_resolve_body, _parse_tags_and_thresholds, _parse_and_validate_args,
_determine_and_run_mode, _run_har_import, and main().
"""

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from pywrkr.compare import EXIT_USAGE
from pywrkr.config import DEFAULT_DURATION
from pywrkr.main import (
    _build_compare_parser,
    _build_har_import_parser,
    _build_openapi_import_parser,
    _build_parser,
    _build_summary_parser,
    _header_arg,
    _parse_and_validate_args,
    _run_har_import,
    main,
)


def test_main_baseline_url_file_result_exits_64_before_the_run(tmp_path, capsys):
    multi = tmp_path / "multi.json"
    multi.write_text(json.dumps({"mode": "multi_url", "endpoint_count": 1, "endpoints": [{}]}))
    argv = ["pywrkr", "-n", "1", "http://127.0.0.1:9/", "--baseline", str(multi)]
    with patch.object(sys, "argv", argv), pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 64
    assert "--url-file result" in capsys.readouterr().err


def _parse(cli_args: list[str]):
    """Helper: parse CLI args and run validation, returning (config, args)."""
    parser = _build_parser()
    args = parser.parse_args(cli_args)
    return _parse_and_validate_args(parser, args)


# ---------------------------------------------------------------------------
# -H converter
# ---------------------------------------------------------------------------


class TestHeaderArg:
    def test_valid_header(self):
        assert _header_arg("Content-Type: application/json") == [
            ("Content-Type", "application/json")
        ]

    def test_value_with_colon(self):
        assert _header_arg("X-Custom: val:with:colons") == [("X-Custom", "val:with:colons")]

    def test_header_no_colon_raises(self):
        import argparse

        with pytest.raises(argparse.ArgumentTypeError, match="Invalid header"):
            _header_arg("InvalidHeaderNoColon")


# ---------------------------------------------------------------------------
# _validate_url_and_mode error paths
# ---------------------------------------------------------------------------


class TestValidateUrlAndMode:
    @pytest.mark.parametrize("port", [-1, 0, 65536])
    @pytest.mark.parametrize("flag", ["--worker", "--port"])
    def test_distributed_ports_are_checked_before_dispatch(self, flag, port, capsys):
        args = (
            ["--worker", f"127.0.0.1:{port}"]
            if flag == "--worker"
            else [
                "http://127.0.0.1/",
                "--master",
                "--bind",
                "127.0.0.1",
                "--expect-workers",
                "1",
                "--port",
                str(port),
            ]
        )
        with patch("pywrkr.main.run_worker_node", return_value=1) as worker:
            with pytest.raises(SystemExit) as error:
                _parse(args)
            assert error.value.code == EXIT_USAGE
            worker.assert_not_called()
        message = capsys.readouterr().err
        assert flag in message.splitlines()[-1] and str(port) in message.splitlines()[-1]
        assert "Traceback" not in message

    @pytest.mark.parametrize("port", [1, 65535])
    def test_distributed_port_endpoints_are_valid(self, port):
        with patch("pywrkr.main.run_worker_node", return_value=0) as worker:
            with pytest.raises(SystemExit) as result:
                _parse(["--worker", f"127.0.0.1:{port}"])
            assert result.value.code == 0
            assert worker.await_args.args[:2] == ("127.0.0.1", port)
        _, args = _parse(
            [
                "http://127.0.0.1/",
                "--master",
                "--bind",
                "127.0.0.1",
                "--expect-workers",
                "1",
                "--port",
                str(port),
            ]
        )
        assert args.port == port

    def test_worker_invalid_port(self):
        """Line 529-530: --worker with non-integer port."""
        with pytest.raises(SystemExit):
            _parse(["--worker", "host:notaport"])

    def test_master_requires_url(self):
        """Line 549-550: --master without URL."""
        with pytest.raises(SystemExit):
            _parse(["--master", "--expect-workers", "2"])

    def test_url_required_without_scenario_or_url_file(self):
        """Line 554: no url, no url-file, no scenario."""
        with pytest.raises(SystemExit):
            _parse([])

    def test_invalid_url_scheme(self):
        """Line 559: non-http(s) scheme."""
        with pytest.raises(SystemExit):
            _parse(["ftp://example.com/"])


# ---------------------------------------------------------------------------
# _validate_load_params error paths
# ---------------------------------------------------------------------------


class TestValidateLoadParams:
    def test_connections_zero(self):
        """Line 568: connections < 1."""
        with pytest.raises(SystemExit):
            _parse(["-c", "0", "http://localhost/"])

    def test_threads_zero(self):
        """Line 570: threads < 1."""
        with pytest.raises(SystemExit):
            _parse(["-t", "0", "http://localhost/"])

    def test_duration_zero(self):
        """Line 572: duration <= 0."""
        with pytest.raises(SystemExit):
            _parse(["-d", "0", "http://localhost/"])

    def test_duration_negative(self):
        with pytest.raises(SystemExit):
            _parse(["-d", "-5", "http://localhost/"])

    def test_num_requests_zero(self):
        """Line 574: num_requests < 1."""
        with pytest.raises(SystemExit):
            _parse(["-n", "0", "http://localhost/"])

    def test_user_sim_with_num_requests(self):
        """Line 586: -u with -n is invalid."""
        with pytest.raises(SystemExit):
            _parse(["-u", "10", "-n", "100", "http://localhost/"])

    def test_user_sim_without_duration(self):
        """Line 588: -u without -d."""
        with pytest.raises(SystemExit):
            _parse(["-u", "10", "http://localhost/"])

    def test_num_requests_and_duration_together(self):
        """Line 590: both -n and -d."""
        with pytest.raises(SystemExit):
            _parse(["-n", "100", "-d", "10", "http://localhost/"])

    def test_timeout_zero_rejected(self):
        with pytest.raises(SystemExit):
            _parse(["--timeout", "0", "http://localhost/"])

    def test_timeout_negative_rejected(self):
        with pytest.raises(SystemExit):
            _parse(["--timeout", "-5", "http://localhost/"])

    def test_ramp_up_negative_rejected(self):
        with pytest.raises(SystemExit):
            _parse(["--ramp-up", "-1", "-d", "10", "http://localhost/"])

    def test_think_time_negative_rejected(self):
        with pytest.raises(SystemExit):
            _parse(["--think-time", "-0.5", "-u", "1", "-d", "5", "http://localhost/"])

    def test_think_jitter_above_one_rejected(self):
        with pytest.raises(SystemExit):
            _parse(["--think-jitter", "1.5", "-u", "1", "-d", "5", "http://localhost/"])

    def test_think_jitter_negative_rejected(self):
        with pytest.raises(SystemExit):
            _parse(["--think-jitter", "-0.1", "-u", "1", "-d", "5", "http://localhost/"])


# ---------------------------------------------------------------------------
# _validate_rate_and_traffic error paths
# ---------------------------------------------------------------------------


class TestValidateRateAndTraffic:
    def test_rate_ramp_without_rate(self):
        """Line 612: --rate-ramp without --rate."""
        with pytest.raises(SystemExit):
            _parse(["--rate-ramp", "200", "-d", "10", "http://localhost/"])

    def test_rate_ramp_without_duration(self):
        """Line 614: --rate-ramp without -d."""
        with pytest.raises(SystemExit):
            _parse(["--rate", "100", "--rate-ramp", "200", "-n", "100", "http://localhost/"])

    def test_rate_ramp_zero_rejected(self):
        with pytest.raises(SystemExit):
            _parse(["--rate", "100", "--rate-ramp", "0", "-d", "10", "http://localhost/"])

    def test_rate_ramp_negative_rejected(self):
        with pytest.raises(SystemExit):
            _parse(["--rate", "100", "--rate-ramp", "-50", "-d", "10", "http://localhost/"])

    def test_traffic_profile_without_rate(self):
        """Line 617-618: --traffic-profile without --rate."""
        with pytest.raises(SystemExit):
            _parse(["--traffic-profile", "sine", "-d", "10", "http://localhost/"])

    def test_traffic_profile_without_duration(self):
        """Line 619-620: --traffic-profile without -d."""
        with pytest.raises(SystemExit):
            _parse(["--traffic-profile", "sine", "--rate", "100", "-n", "100", "http://localhost/"])

    def test_traffic_profile_with_rate_ramp(self):
        """Line 621-622: --traffic-profile combined with --rate-ramp."""
        with pytest.raises(SystemExit):
            _parse(
                [
                    "--traffic-profile",
                    "sine",
                    "--rate",
                    "100",
                    "--rate-ramp",
                    "200",
                    "-d",
                    "10",
                    "http://localhost/",
                ]
            )

    def test_invalid_traffic_profile(self):
        """Line 624-626: bad --traffic-profile value."""
        with pytest.raises(SystemExit):
            _parse(
                [
                    "--traffic-profile",
                    "invalid_profile_name",
                    "--rate",
                    "100",
                    "-d",
                    "10",
                    "http://localhost/",
                ]
            )

    def test_valid_traffic_profile_sine(self):
        """Valid sine traffic profile parses correctly."""
        config, _ = _parse(
            [
                "--traffic-profile",
                "sine",
                "--rate",
                "100",
                "-d",
                "10",
                "http://localhost/",
            ]
        )
        assert config.traffic_profile is not None
        assert "sine" in config.traffic_profile.describe()


# ---------------------------------------------------------------------------
# _resolve_body
# ---------------------------------------------------------------------------


class TestResolveBody:
    def test_post_file_not_found(self):
        """Line 636: --post-file with nonexistent file."""
        with pytest.raises(SystemExit):
            _parse(["--post-file", "/nonexistent/file.txt", "http://localhost/"])

    def test_post_file_valid(self):
        """Line 637-638: --post-file with valid file."""
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".txt", delete=False) as f:
            f.write(b"test body content")
            path = f.name
        try:
            config, _ = _parse(["--post-file", path, "-m", "POST", "http://localhost/"])
            assert config.body == b"test body content"
        finally:
            os.unlink(path)

    def test_body_flag(self):
        """Line 640: --body flag."""
        config, _ = _parse(["--body", "hello world", "-m", "POST", "http://localhost/"])
        assert config.body == b"hello world"


# ---------------------------------------------------------------------------
# _parse_tags_and_thresholds
# ---------------------------------------------------------------------------


class TestParseTagsAndThresholds:
    def test_invalid_tag_format(self):
        """Line 652: tag without '='."""
        with pytest.raises(SystemExit):
            _parse(["--tag", "invalidtag", "http://localhost/"])

    def test_valid_tags(self):
        """Line 653-654: valid tags."""
        config, _ = _parse(
            [
                "--tag",
                "env=prod",
                "--tag",
                "team=platform",
                "http://localhost/",
            ]
        )
        assert config.tags == {"env": "prod", "team": "platform"}

    def test_valid_threshold(self):
        """Line 658-661: valid threshold."""
        config, _ = _parse(
            [
                "--threshold",
                "p95<500ms",
                "http://localhost/",
            ]
        )
        assert len(config.thresholds) == 1
        assert config.thresholds[0].metric == "p95"

    def test_invalid_threshold(self):
        """Line 660-661: invalid threshold expression."""
        with pytest.raises(SystemExit):
            _parse(["--threshold", "not_a_threshold", "http://localhost/"])


# ---------------------------------------------------------------------------
# Scenario loading via CLI
# ---------------------------------------------------------------------------


class TestScenarioValidation:
    def test_scenario_with_base_url_fallback(self):
        """Line 692-693: scenario with base_url fills in args.url."""
        scenario_data = {
            "base_url": "http://localhost:8080",
            "steps": [{"path": "/api/test"}],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(scenario_data, f)
            path = f.name
        try:
            config, _ = _parse(["--scenario", path])
            assert config.url == "http://localhost:8080"
        finally:
            os.unlink(path)

    def test_scenario_without_base_url_or_positional_url(self):
        """Line 694-695: scenario without base_url and no URL arg."""
        scenario_data = {
            "steps": [{"path": "/api/test"}],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(scenario_data, f)
            path = f.name
        try:
            with pytest.raises(SystemExit):
                _parse(["--scenario", path])
        finally:
            os.unlink(path)

    def test_scenario_default_duration(self):
        """Scenario mode runs for the default duration without -d and -n."""
        scenario_data = {
            "base_url": "http://localhost:8080",
            "steps": [{"path": "/api/test"}],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(scenario_data, f)
            path = f.name
        try:
            config, _ = _parse(["--scenario", path])
            assert config.duration == DEFAULT_DURATION
        finally:
            os.unlink(path)

    @pytest.mark.parametrize(
        "filename, content, details",
        [
            ("broken.json", '{"steps": [', ("line 1", "column 12")),
            ("broken.yaml", "steps: [\n", ("YAML", "line 2", "column 1")),
            ("broken.yml", "steps: \x00", ("YAML",)),
            ("notes.txt", "steps: [\n", ("JSON", "line 1", "YAML", "line 2")),
            ("plain.txt", "just notes", ("JSON/YAML object", "str")),
            ("date.yaml", "steps: 2024-13-45\n", ("YAML", "month")),
            ("binary.json", b"\xff\xfe\x00", ("not UTF-8 text",)),
            ("binary.txt", b"\xff\xfe\x00", ("not UTF-8 text",)),
        ],
    )
    def test_invalid_scenario_file(self, tmp_path, capsys, filename, content, details):
        path = tmp_path / filename
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        with pytest.raises(SystemExit) as exc:
            _parse(["--scenario", str(path)])

        assert exc.value.code == EXIT_USAGE
        err = capsys.readouterr().err
        assert "Traceback" not in err
        assert len(err.splitlines()) == 1
        assert str(path) in err
        for detail in details:
            assert detail in err

    def test_scenario_fallback_without_pyyaml(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setitem(sys.modules, "yaml", None)
        path = tmp_path / "scenario.conf"
        path.write_text("steps: [\n", encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            _parse(["--scenario", str(path)])

        assert exc.value.code == EXIT_USAGE
        err = capsys.readouterr().err
        assert len(err.splitlines()) == 1
        assert str(path) in err
        assert "JSON" in err
        assert "pywrkr[yaml]" in err

    def test_yaml_scenario_without_pyyaml(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setitem(sys.modules, "yaml", None)
        path = tmp_path / "scenario.yaml"
        path.write_text("steps: []\n", encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            _parse(["--scenario", str(path)])

        assert exc.value.code == EXIT_USAGE
        assert "pywrkr[yaml]" in capsys.readouterr().err

    def test_unreadable_scenario_file(self, tmp_path, capsys):
        path = tmp_path / "scenario.json"
        path.write_text("{}", encoding="utf-8")
        # Patched, not chmod: root can read a mode-000 file.
        with patch(
            "builtins.open", side_effect=PermissionError(13, "Permission denied", str(path))
        ):
            with pytest.raises(SystemExit) as exc:
                _parse(["--scenario", str(path)])

        assert exc.value.code == EXIT_USAGE
        err = capsys.readouterr().err
        assert "Invalid --scenario" in err
        assert str(path) in err

    def test_scenario_file_not_found(self):
        """Line 685-688: missing scenario file."""
        with pytest.raises(SystemExit):
            _parse(["--scenario", "/nonexistent/scenario.json"])


# ---------------------------------------------------------------------------
# _determine_and_run_mode (mocked execution)
# ---------------------------------------------------------------------------


class TestDetermineAndRunMode:
    def test_url_file_validation_passes(self):
        """Line 536-543: valid url-file passes validation."""
        url_entries = "http://localhost/a\nhttp://localhost/b\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write(url_entries)
            path = f.name
        try:
            config, args = _parse(["--url-file", path])
            assert args.url_file == path
        finally:
            os.unlink(path)

    def test_url_file_invalid_scheme(self):
        """Line 542-543: url-file with non-http URL."""
        url_entries = "ftp://localhost/a\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write(url_entries)
            path = f.name
        try:
            with pytest.raises(SystemExit):
                _parse(["--url-file", path])
        finally:
            os.unlink(path)


# ---------------------------------------------------------------------------
# _run_har_import
# ---------------------------------------------------------------------------


class TestRunHarImport:
    def test_har_import_to_stdout(self):
        """Line 802-828: har-import outputs to stdout."""
        har_data = {
            "log": {
                "entries": [
                    {
                        "request": {
                            "method": "GET",
                            "url": "http://example.com/api/test",
                            "headers": [],
                        },
                        "response": {"status": 200},
                    }
                ]
            }
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".har", delete=False) as f:
            json.dump(har_data, f)
            path = f.name
        try:
            parser = _build_har_import_parser()
            args = parser.parse_args([path, "--format", "url-file"])
            # Should not raise
            with patch("builtins.print") as mock_print:
                _run_har_import(args)
                assert mock_print.called
        finally:
            os.unlink(path)

    def test_har_import_to_file(self):
        """Line 824-826: har-import writes to output file."""
        har_data = {
            "log": {
                "entries": [
                    {
                        "request": {
                            "method": "GET",
                            "url": "http://example.com/api/test",
                            "headers": [],
                        },
                        "response": {"status": 200},
                    }
                ]
            }
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".har", delete=False) as f:
            json.dump(har_data, f)
            har_path = f.name

        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            out_path = f.name
        try:
            parser = _build_har_import_parser()
            args = parser.parse_args([har_path, "--format", "url-file", "-o", out_path])
            with patch("builtins.print") as mock_print:
                _run_har_import(args)
                # Should print confirmation message
                assert any("Wrote" in str(call) for call in mock_print.call_args_list)
            assert os.path.exists(out_path)
        finally:
            os.unlink(har_path)
            if os.path.exists(out_path):
                os.unlink(out_path)

    def test_har_import_file_not_found(self):
        """Line 820-822: har-import with nonexistent file."""
        parser = _build_har_import_parser()
        args = parser.parse_args(["/nonexistent/file.har", "--format", "url-file"])
        with pytest.raises(SystemExit):
            _run_har_import(args)


# ---------------------------------------------------------------------------
# main() entry point
# ---------------------------------------------------------------------------


class TestMain:
    def test_main_har_import_subcommand(self):
        """Line 839-843: main() dispatches to har-import subcommand."""
        har_data = {
            "log": {
                "entries": [
                    {
                        "request": {
                            "method": "GET",
                            "url": "http://example.com/api",
                            "headers": [],
                        },
                        "response": {"status": 200},
                    }
                ]
            }
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".har", delete=False) as f:
            json.dump(har_data, f)
            har_path = f.name
        try:
            argv = ["pywrkr", "har-import", har_path, "--format", "url-file"]
            with patch.object(sys, "argv", argv):
                with patch("builtins.print"):
                    main()
        finally:
            os.unlink(har_path)

    def test_main_no_args_exits(self):
        """Line 845-848: main() with no args triggers parser error."""
        with patch.object(sys, "argv", ["pywrkr"]):
            with pytest.raises(SystemExit):
                main()


# ---------------------------------------------------------------------------
# Default duration behavior
# ---------------------------------------------------------------------------


class TestDefaultDuration:
    def test_default_duration_when_no_mode_specified(self):
        """When neither -d, -n, nor -u is given, defaults to DEFAULT_DURATION."""
        config, _ = _parse(["http://localhost/"])
        assert config.duration is not None  # Should use default (10s)

    def test_num_requests_mode_no_default_duration(self):
        """With -n, duration should remain None."""
        config, _ = _parse(["-n", "100", "http://localhost/"])
        assert config.duration is None
        assert config.num_requests == 100


# ---------------------------------------------------------------------------
# Master mode validation
# ---------------------------------------------------------------------------


class TestMasterMode:
    def test_master_without_expect_workers(self):
        """Line 547-548: --master without --expect-workers."""
        with pytest.raises(SystemExit):
            _parse(["--master", "http://localhost/"])

    def test_master_with_zero_workers(self):
        """--master with --expect-workers 0."""
        with pytest.raises(SystemExit):
            _parse(["--master", "--expect-workers", "0", "http://localhost/"])


# ---------------------------------------------------------------------------
# SSL + credential warning
# ---------------------------------------------------------------------------


class TestSslCredentialWarning:
    @pytest.fixture(autouse=True)
    def _no_tls_environment(self, monkeypatch):
        """PYWRKR_SSL_VERIFY / PYWRKR_CA_BUNDLE in the caller's shell must not
        change what these tests see."""
        monkeypatch.delenv("PYWRKR_SSL_VERIFY", raising=False)
        monkeypatch.delenv("PYWRKR_CA_BUNDLE", raising=False)
        monkeypatch.delenv("PYWRKR_ALLOW_INSECURE_CREDENTIALS", raising=False)

    def _refused(self, capsys, argv):
        """The parse exits 64 with an Error naming the way out; returns stderr."""
        with pytest.raises(SystemExit) as exc:
            _parse(argv)
        assert exc.value.code == 64
        err = capsys.readouterr().err
        assert err.startswith("Error: refusing to send credentials")
        for hint in (
            "--ssl-verify",
            "PYWRKR_SSL_VERIFY=1",
            "--ca-bundle",
            "--allow-insecure-credentials",
        ):
            assert hint in err
        return err

    def test_refused_with_basic_auth_no_verify(self, capsys):
        self._refused(capsys, ["-A", "user:pass", "https://example.com/"])

    def test_refused_with_cookie_no_verify(self, capsys):
        self._refused(capsys, ["-C", "session=abc", "https://example.com/"])

    def test_opt_out_flag_keeps_the_warning(self, capsys):
        _parse(["--allow-insecure-credentials", "-A", "user:pass", "https://example.com/"])
        err = capsys.readouterr().err
        assert "WARNING: SSL verification is disabled while credentials" in err
        assert "NOTE" not in err

    def test_opt_out_env_keeps_the_warning(self, capsys, monkeypatch):
        monkeypatch.setenv("PYWRKR_ALLOW_INSECURE_CREDENTIALS", "1")
        _parse(["-C", "a=b", "https://example.com/"])
        assert "WARNING: SSL verification is disabled while credentials" in capsys.readouterr().err

    def test_no_warning_when_ssl_verify_enabled(self, capsys):
        _parse(["--ssl-verify", "-A", "user:pass", "https://example.com/"])
        captured = capsys.readouterr()
        assert "WARNING" not in captured.err

    def test_no_warning_without_credentials(self, capsys):
        _parse(["https://example.com/"])
        captured = capsys.readouterr()
        assert "WARNING" not in captured.err

    def test_no_warning_for_http_with_credentials(self, capsys):
        _parse(["-A", "user:pass", "http://example.com/"])
        captured = capsys.readouterr()
        assert "WARNING" not in captured.err

    @pytest.mark.parametrize(
        "header",
        ["Authorization: Bearer x", "X-API-Key: k", "cookie: a=b", "X-Auth-Token: t", "Api-Key: k"],
    )
    def test_refused_with_a_credential_header_no_verify(self, capsys, header):
        """-H Authorization carries a credential just as -A does (#309)."""
        self._refused(capsys, ["-H", header, "https://example.com/"])

    def test_https_without_verify_notes_it_once(self, capsys):
        """Unverified TLS stays the default, but is no longer silent (#309)."""
        _parse(["https://example.com/"])
        err = capsys.readouterr().err
        assert err.count("NOTE: the target's TLS certificate is not verified") == 1

    def test_refused_with_userinfo_in_the_url(self, capsys):
        self._refused(capsys, ["https://user:pass@example.com/"])

    @pytest.mark.parametrize("url", ["HTTPS://example.com/", "wss://example.com/socket"])
    def test_note_covers_every_tls_scheme_spelling(self, capsys, url):
        _parse([url])
        assert "NOTE: the target's TLS certificate is not verified" in capsys.readouterr().err

    def test_note_and_warning_cover_url_file_targets(self, capsys, tmp_path):
        url_file = tmp_path / "urls.txt"
        url_file.write_text("https://example.com/a\nhttp://example.com/b\n")
        _parse(["--url-file", str(url_file)])
        assert "NOTE: the target's TLS certificate is not verified" in capsys.readouterr().err
        self._refused(capsys, ["--url-file", str(url_file), "-H", "Authorization: Bearer x"])

    def test_refused_with_a_credential_header_in_a_scenario_step(self, capsys, tmp_path):
        scenario = tmp_path / "s.json"
        scenario.write_text(
            json.dumps(
                {
                    "base_url": "https://example.com",
                    "steps": [{"path": "/", "headers": {"Authorization": "Bearer T"}}],
                }
            )
        )
        self._refused(capsys, ["--scenario", str(scenario)])

    def test_no_note_when_verifying_or_on_plain_http(self, capsys):
        _parse(["--ssl-verify", "https://example.com/"])
        _parse(["http://example.com/"])
        assert "NOTE" not in capsys.readouterr().err


# ---------------------------------------------------------------------------
# CLI reference / argparse parity
# ---------------------------------------------------------------------------

# Flags argparse adds for us, or that exist only as internal plumbing, and so
# have nothing to document.
_DOCS_PARITY_ALLOWLIST = {"--help"}


def _collect_long_options(parser):
    """Every ``--long`` option string in a parser, following its subparsers."""
    found = set()
    for action in parser._actions:
        found.update(s for s in action.option_strings if s.startswith("--"))
        if isinstance(action, argparse._SubParsersAction):
            for subparser in action.choices.values():
                found |= _collect_long_options(subparser)
    return found


def test_cli_reference_documents_every_cli_flag():
    """CLAUDE.md requires docs/cli-reference.md parity with argparse; this is the guard."""
    parsers = [
        _build_parser(),
        _build_compare_parser(),
        _build_har_import_parser(),
        _build_openapi_import_parser(),
        _build_summary_parser(),
    ]
    flags = set()
    for parser in parsers:
        flags |= _collect_long_options(parser)
    flags -= _DOCS_PARITY_ALLOWLIST

    reference_path = Path(__file__).resolve().parents[1] / "docs" / "cli-reference.md"
    reference = reference_path.read_text(encoding="utf-8")
    # Whole flags only: --rate must not count as documented because --rate-ramp is.
    documented = set(re.findall(r"--[a-z0-9][a-z0-9-]*", reference))
    undocumented = sorted(flags - documented)

    assert not undocumented, (
        "CLI flags missing from docs/cli-reference.md: "
        + ", ".join(undocumented)
        + " — document them or add them to _DOCS_PARITY_ALLOWLIST with a reason."
    )
