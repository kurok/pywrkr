"""Target credentials from the environment or an ``@file`` (#505).

``-A``, ``-C`` and ``-H`` values are visible to other local users in the
process table, so each also has an environment variable and an ``@FILE`` form.
Every value below is FAKE.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from unittest.mock import AsyncMock, patch

import pytest

from pywrkr import main as pywrkr_main
from pywrkr.main import main

BASE = "http://127.0.0.1:9/"
ENV_NAMES = ("PYWRKR_BASIC_AUTH", "PYWRKR_COOKIE", "PYWRKR_HEADERS")
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes and /dev/fd")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def run_cli(argv, capsys):
    """Run main() with the benchmark stubbed; return (exit code, config, out, err)."""
    with (
        patch.object(sys, "argv", ["pywrkr", *argv]),
        patch("pywrkr.main.run_benchmark", new_callable=AsyncMock) as run,
    ):
        run.return_value = (None, 0)
        with pytest.raises(SystemExit) as exc:
            main()
    out, err = capsys.readouterr()
    assert "Traceback" not in err
    config = run.call_args.args[0] if run.call_args else None
    return exc.value.code, config, out, err


def ok(argv, capsys):
    code, config, _, err = run_cli(argv, capsys)
    assert code == 0, err
    return config


def write(tmp_path, name, data, mode=0o600):
    path = tmp_path / name
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    if os.name == "posix":
        path.chmod(mode)
    return str(path)


# --- environment variables ----------------------------------------------------


def test_basic_auth_from_env(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_BASIC_AUTH", "svc:FAKEPASS")
    assert ok([BASE], capsys).basic_auth == "svc:FAKEPASS"


def test_cookie_from_env(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_COOKIE", "a=1; b=2")
    assert ok([BASE], capsys).cookies == ["a=1; b=2"]


def test_headers_from_env(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_HEADERS", "Authorization: Bearer FAKETOKEN\nX-Env: 1")
    assert ok([BASE], capsys).headers == {"Authorization": "Bearer FAKETOKEN", "X-Env": "1"}


def test_basic_auth_flag_beats_env(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_BASIC_AUTH", "env:FAKEENV")
    assert ok([BASE, "-A", "flag:FAKEFLAG"], capsys).basic_auth == "flag:FAKEFLAG"


def test_cookie_flag_replaces_env(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_COOKIE", "env=1")
    assert ok([BASE, "-C", "flag=2"], capsys).cookies == ["flag=2"]


def test_header_flag_beats_env_case_insensitively(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_HEADERS", "authorization: A\nX-Env: 1")
    config = ok([BASE, "-H", "Authorization: B"], capsys)
    assert config.headers == {"X-Env": "1", "Authorization": "B"}


def test_empty_env_is_ignored(monkeypatch, capsys):
    for name in ENV_NAMES:
        monkeypatch.setenv(name, "")
    config = ok([BASE], capsys)
    assert config.basic_auth is None
    assert not config.cookies
    assert not config.headers


def test_malformed_env_header_is_not_echoed(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_HEADERS", "Bearer FAKETOKEN")
    code, _, _, err = run_cli([BASE], capsys)
    assert code == 64
    assert "PYWRKR_HEADERS line 1" in err
    assert "FAKETOKEN" not in err


def test_env_header_with_cr_is_refused(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_HEADERS", "X-A: 1\nX-B: FAKE\rTOKEN")
    code, _, _, err = run_cli([BASE], capsys)
    assert code == 64
    assert "PYWRKR_HEADERS line 2" in err
    assert "FAKE" not in err


def test_malformed_env_basic_auth_is_not_echoed(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_BASIC_AUTH", "FAKEPASSNOCOLON")
    code, _, _, err = run_cli([BASE], capsys)
    assert code == 64
    assert "PYWRKR_BASIC_AUTH" in err
    assert "FAKEPASSNOCOLON" not in err


def test_env_credentials_trigger_the_tls_warning(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_BASIC_AUTH", "svc:FAKEPASS")
    code, _, _, err = run_cli(["https://127.0.0.1/", "--allow-insecure-credentials"], capsys)
    assert code == 0, err
    assert "SSL verification is disabled while credentials are in use" in err


def test_env_credentials_refused_over_unverified_tls(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_COOKIE", "sid=FAKECOOKIE")
    code, config, _, err = run_cli(["https://127.0.0.1/"], capsys)
    assert code == 64, err
    assert "--ssl-verify" in err
    assert config is None
    assert "FAKECOOKIE" not in err


def test_autofind_refuses_env_credentials(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_BASIC_AUTH", "svc:FAKEPASS")
    code, _, _, err = run_cli([BASE, "--autofind"], capsys)
    assert code == 64
    assert "PYWRKR_BASIC_AUTH" in err
    assert "FAKEPASS" not in err


def test_ws_target_names_cookie_env(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_COOKIE", "sid=FAKECOOKIE")
    code, _, _, err = run_cli(["ws://127.0.0.1:9/"], capsys)
    assert code == 64
    assert "PYWRKR_COOKIE" in err
    assert "FAKECOOKIE" not in err


def test_worker_mode_ignores_credential_env(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_BASIC_AUTH", "no-colon-FAKE")
    with (
        patch.object(sys, "argv", ["pywrkr", "--worker", "127.0.0.1:1"]),
        patch("pywrkr.main.run_worker_node", new_callable=AsyncMock) as worker,
    ):
        worker.return_value = 0
        with pytest.raises(SystemExit) as exc:
            main()
    assert exc.value.code == 0
    assert worker.called


# --- @file values ---------------------------------------------------------------


def test_basic_auth_from_file(tmp_path, capsys):
    path = write(tmp_path, "auth.txt", "svc:FAKEPASS\r\n")
    assert ok([BASE, "-A", f"@{path}"], capsys).basic_auth == "svc:FAKEPASS"


def test_basic_auth_file_keeps_trailing_spaces(tmp_path, capsys):
    path = write(tmp_path, "auth.txt", "svc:FAKEPASS  \n")
    assert ok([BASE, "-A", f"@{path}"], capsys).basic_auth == "svc:FAKEPASS  "


def test_headers_from_file(tmp_path, capsys):
    path = write(tmp_path, "h.txt", "Authorization: Bearer FAKETOKEN\r\n\r\nX-A: 1\r\n")
    config = ok([BASE, "-H", f"@{path}"], capsys)
    assert config.headers == {"Authorization": "Bearer FAKETOKEN", "X-A": "1"}


def test_cookies_from_file(tmp_path, capsys):
    path = write(tmp_path, "c.txt", "a=1\r\n\r\nb=2\r\n")
    assert ok([BASE, "-C", f"@{path}"], capsys).cookies == ["a=1", "b=2"]


def test_file_and_literal_headers_combine(tmp_path, capsys):
    path = write(tmp_path, "h.txt", "X-F: file\n")
    config = ok([BASE, "-H", f"@{path}", "-H", "X-A: 1"], capsys)
    assert config.headers == {"X-F": "file", "X-A": "1"}


def test_literal_values_still_work(capsys):
    config = ok([BASE, "-A", "u:p:q", "-C", "a=b", "-H", "X: @y"], capsys)
    assert config.basic_auth == "u:p:q"
    assert config.cookies == ["a=b"]
    assert config.headers == {"X": "@y"}
    assert ok([BASE, "-A", "@user:pass"], capsys).basic_auth == "@user:pass"


def _missing(tmp_path):
    return str(tmp_path / "nope.txt")


def _directory(tmp_path):
    return str(tmp_path)


def _empty(tmp_path):
    return write(tmp_path, "empty.txt", "\n  \n")


def _not_utf8(tmp_path):
    return write(tmp_path, "bin.txt", b"a: \xff\xfe\n")


@pytest.mark.parametrize("flag", ["-A", "-H", "-C"])
@pytest.mark.parametrize("make", [_missing, _directory, _empty, _not_utf8])
def test_bad_credential_file_exits_64(tmp_path, capsys, flag, make):
    path = make(tmp_path)
    code, _, _, err = run_cli([BASE, flag, f"@{path}"], capsys)
    assert code == 64
    assert "cannot read" in err
    assert {"-A": "--basic-auth", "-H": "--header", "-C": "--cookie"}[flag] in err
    assert "\xff" not in err


def test_basic_auth_file_with_two_lines_exits_64(tmp_path, capsys):
    path = write(tmp_path, "auth.txt", "a:FAKEONE\nb:FAKETWO\n")
    code, _, _, err = run_cli([BASE, "-A", f"@{path}"], capsys)
    assert code == 64
    assert "exactly one" in err
    assert "FAKEONE" not in err and "FAKETWO" not in err


def test_file_header_with_nul_is_refused(tmp_path, capsys):
    path = write(tmp_path, "h.txt", b"X-A: 1\nX-B: FAKE\0TOKEN\n")
    code, _, _, err = run_cli([BASE, "-H", f"@{path}"], capsys)
    assert code == 64
    assert path in err and "line 2" in err
    assert "FAKE" not in err


def test_header_file_malformed_line_is_not_echoed(tmp_path, capsys):
    path = write(tmp_path, "h.txt", "X-A: 1\nBearer FAKETOKEN\n")
    code, _, _, err = run_cli([BASE, "-H", f"@{path}"], capsys)
    assert code == 64
    assert "line 2" in err
    assert "FAKETOKEN" not in err


def test_header_file_vertical_tab_not_split(tmp_path, capsys):
    path = write(tmp_path, "h.txt", "X-A: one\x0btwo\x0cthree\n")
    assert ok([BASE, "-H", f"@{path}"], capsys).headers == {"X-A": "one\x0btwo\x0cthree"}


def test_credential_file_bom_stripped(tmp_path, capsys):
    path = write(tmp_path, "auth.txt", b"\xef\xbb\xbfsvc:FAKEPASS\n")
    assert ok([BASE, "-A", f"@{path}"], capsys).basic_auth == "svc:FAKEPASS"


def test_credential_file_too_large_exits_64(tmp_path, capsys):
    path = write(tmp_path, "big.txt", b"X-A: " + b"a" * 70000 + b"\n")
    code, _, _, err = run_cli([BASE, "-H", f"@{path}"], capsys)
    assert code == 64
    assert "too large" in err


@posix_only
def test_fd_path_works(capsys):
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"svc:FAKEPASS\n")
        os.close(write_fd)
        write_fd = -1
        config = ok([BASE, "-A", f"@/dev/fd/{read_fd}"], capsys)
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
    assert config.basic_auth == "svc:FAKEPASS"


@posix_only
def test_world_readable_file_warns(tmp_path, capsys):
    path = write(tmp_path, "auth.txt", "svc:FAKEPASS\n", mode=0o644)
    code, config, _, err = run_cli([BASE, "-A", f"@{path}"], capsys)
    assert code == 0
    assert path in err and "readable" in err
    assert "FAKEPASS" not in err
    assert config.basic_auth == "svc:FAKEPASS"


@posix_only
def test_private_file_does_not_warn(tmp_path, capsys):
    path = write(tmp_path, "auth.txt", "svc:FAKEPASS\n", mode=0o600)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    _, _, _, err = run_cli([BASE, "-A", f"@{path}"], capsys)
    assert "readable" not in err


# --- cookie injection ---------------------------------------------------------------


@pytest.mark.parametrize("bad", ["a=1\r\nX: y", "a=1\nb=2", "a=1\0"])
def test_cookie_crlf_refused_literal(bad, capsys):
    code, _, _, err = run_cli([BASE, "-C", bad], capsys)
    assert code == 64
    assert "CR, LF or NUL" in err


def test_cookie_crlf_refused_file(tmp_path, capsys):
    path = write(tmp_path, "c.txt", b"a=1\nb=FAKE\rX-Injected: 1\n")
    code, _, _, err = run_cli([BASE, "-C", f"@{path}"], capsys)
    assert code == 64
    assert "line 2" in err
    assert "FAKE" not in err


def test_cookie_crlf_refused_env(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_COOKIE", "a=1\r\nX-Injected: FAKE")
    code, _, _, err = run_cli([BASE], capsys)
    assert code == 64
    assert "PYWRKR_COOKIE" in err
    assert "FAKE" not in err


# --- no value in any message ------------------------------------------------------------


def test_literal_header_error_not_echoed(capsys):
    code, _, _, err = run_cli([BASE, "-H", "Bearer FAKETOKEN"], capsys)
    assert code == 64
    assert "Invalid header" in err
    assert "FAKETOKEN" not in err


@pytest.mark.parametrize(
    "call",
    [
        lambda: pywrkr_main._header_arg("Bearer FAKETOKEN"),
        lambda: pywrkr_main._header_arg("X: a\rb"),
        lambda: pywrkr_main._header_arg("@/nonexistent/FAKE"),
        lambda: pywrkr_main._cookie_arg("a=\r"),
        lambda: pywrkr_main._cookie_arg("@/nonexistent/FAKE"),
        lambda: pywrkr_main._basic_auth_arg("@/nonexistent/FAKE"),
    ],
)
def test_converters_never_raise_plain_valueerror(call):
    with pytest.raises(argparse.ArgumentTypeError) as exc:
        call()
    assert not isinstance(exc.value, ValueError)
    assert "FAKETOKEN" not in str(exc.value)


def test_secret_absent_from_outputs(tmp_path, monkeypatch, capsys):
    path = write(tmp_path, "auth.txt", "svc:FAKESECRETPASS\n")
    monkeypatch.setenv("PYWRKR_COOKIE", "sid=FAKESECRETCOOKIE")
    monkeypatch.setenv("PYWRKR_HEADERS", "Authorization: Bearer FAKESECRETTOKEN")
    out_json = tmp_path / "out.json"
    code, config, out, err = run_cli([BASE, "-A", f"@{path}", "--json", str(out_json)], capsys)
    assert code == 0, err
    assert config.basic_auth == "svc:FAKESECRETPASS"
    text = out + err + (out_json.read_text() if out_json.exists() else "")
    for secret in ("FAKESECRETPASS", "FAKESECRETCOOKIE", "FAKESECRETTOKEN"):
        assert secret not in text
    if out_json.exists():
        json.loads(out_json.read_text())


@posix_only
@pytest.mark.parametrize(("mode", "warns"), [(0o620, False), (0o640, True), (0o604, True)])
def test_permission_warning_checks_read_bits_only(tmp_path, capsys, mode, warns):
    path = write(tmp_path, "auth.txt", "svc:FAKEPASS\n", mode=mode)
    _, _, _, err = run_cli([BASE, "-A", f"@{path}"], capsys)
    assert ("readable by other users" in err) is warns


def test_env_basic_auth_with_cr_is_refused(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_BASIC_AUTH", "svc:FAKE\rPASS")
    code, _, _, err = run_cli([BASE], capsys)
    assert code == 64
    assert "PYWRKR_BASIC_AUTH" in err
    assert "FAKE" not in err


def test_autofind_names_both_header_sources(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_HEADERS", "X: 1")
    code, _, _, err = run_cli([BASE, "--autofind", "-H", "X: 2"], capsys)
    assert code == 64
    assert "-H/--header and PYWRKR_HEADERS" in err


def test_ws_error_grammar_for_one_item(monkeypatch, capsys):
    monkeypatch.setenv("PYWRKR_COOKIE", "sid=FAKECOOKIE")
    _, _, _, err = run_cli(["ws://127.0.0.1:9/"], capsys)
    assert "PYWRKR_COOKIE describes an HTTP request and does not apply" in err
