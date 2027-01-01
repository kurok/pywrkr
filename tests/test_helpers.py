"""A crash of pywrkr does not pass as an expected failure (#732)."""

from __future__ import annotations

import socket
import sys
import traceback
from unittest.mock import patch

import pytest

from tests.helpers import cli, closed_port, finish_cli, free_port, run_main, spawn_cli

Failed = pytest.fail.Exception


@pytest.fixture
def crashing(tmp_path, monkeypatch):
    """``python -m pywrkr`` finds this package first and ends with a traceback and code 1."""
    package = tmp_path / "pywrkr"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "__main__.py").write_text("raise RuntimeError('injected crash')\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)


def test_cli_fails_on_a_crash(crashing):
    with pytest.raises(Failed, match="(?s)traceback on stderr.*injected crash"):
        cli()
    done = cli(allow_traceback=True)
    assert done.returncode == 1
    assert "injected crash" in done.stderr


def test_a_spawned_process_fails_on_a_crash(crashing):
    with pytest.raises(Failed, match="(?s)traceback on stderr.*injected crash"):
        finish_cli(spawn_cli())
    out, err = finish_cli(spawn_cli(), allow_traceback=True)
    assert out == "" and "injected crash" in err


def test_a_spawned_process_that_hangs_is_stopped():
    # A master waits for its worker. Without --bind or with port 0 it is refused at once.
    options = ("--master", "--bind", "127.0.0.1", "--expect-workers", "1")
    proc = spawn_cli(*options, "--port", str(free_port()), "http://127.0.0.1:1/")
    with pytest.raises(Failed, match="still ran after 0.2s"):
        finish_cli(proc, timeout=0.2)
    assert proc.returncode is not None


def test_an_expected_failure_is_returned():
    done = cli("http://127.0.0.1:1/", "-n", "1")
    assert done.returncode == 1
    assert "Every request to" in done.stderr


def test_run_main_passes_an_exception_on():
    with patch("pywrkr.main._determine_and_run_mode", side_effect=RuntimeError("injected crash")):
        with pytest.raises(RuntimeError, match="injected crash"):
            run_main("http://127.0.0.1:1/", "-n", "1")


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_run_main_fails_on_a_traceback_that_was_printed(stream):
    def crash(*args):
        try:
            raise RuntimeError("injected crash")
        except RuntimeError:
            traceback.print_exc(file=getattr(sys, stream))
            sys.exit(1)

    argv = ("http://127.0.0.1:1/", "-n", "1")
    with patch("pywrkr.main._determine_and_run_mode", crash):
        with pytest.raises(Failed, match=f"(?s)traceback on {stream}.*injected crash"):
            run_main(*argv)
        assert run_main(*argv, allow_traceback=True).returncode == 1


@pytest.mark.parametrize(
    ("ending", "code"), [(None, None), (SystemExit(), 0), (SystemExit(0), 0), (SystemExit(3), 3)]
)
def test_run_main_tells_a_return_from_an_exit(ending, code):
    with patch("pywrkr.main._determine_and_run_mode", side_effect=ending):
        assert run_main("http://127.0.0.1:1/", "-n", "1").returncode == code


def test_a_closed_port_refuses_connections_and_is_not_given_away():
    port = closed_port()
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=5)
    with socket.socket() as other, pytest.raises(OSError):
        other.bind(("127.0.0.1", port))
