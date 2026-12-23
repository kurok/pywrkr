"""A master that cannot listen says so in one line (#692)."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import socket

import pytest

from pywrkr.config import BenchmarkConfig
from pywrkr.distributed import MasterListenError, run_master
from tests.test_usage_exit_code import cli

URL = "http://127.0.0.1:1/"


@contextlib.contextmanager
def _busy_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        yield sock.getsockname()[1]


def _master(host: str, port: int, *more: str):
    return cli(URL, "--master", "--bind", host, "--expect-workers", "1", "--port", str(port), *more)


def test_a_busy_port():
    with _busy_port() as port:
        result = _master("127.0.0.1", port, "--worker-wait-timeout", "60")
    assert result.returncode == 1
    reason = os.strerror(errno.EADDRINUSE)
    assert f"Error: Cannot listen on 127.0.0.1 port {port}: {reason}\n" in result.stderr
    assert "Traceback" not in result.stderr
    assert "aiting for" not in result.stdout + result.stderr


@pytest.mark.parametrize("host", ["no-such-host.invalid", "a..b", "192.0.2.1"])
def test_an_address_that_cannot_be_used(host):
    result = _master(host, 9220, "--worker-secret", "not-a-real-secret")
    assert result.returncode == 1
    assert f"Error: Cannot listen on {host} port 9220: " in result.stderr
    assert "Traceback" not in result.stderr


def test_a_library_caller_gets_an_oserror_with_its_number():
    ready = asyncio.Event()
    with _busy_port() as port, pytest.raises(OSError) as error:
        asyncio.run(run_master(BenchmarkConfig(url=URL), "127.0.0.1", port, 1, ready=ready))
    assert isinstance(error.value, MasterListenError)
    assert error.value.errno == errno.EADDRINUSE
    assert not ready.is_set()


def test_several_addresses_are_all_named():
    error = MasterListenError(["127.0.0.1", "::1"], 5, OSError(errno.EACCES, "x"))
    assert "127.0.0.1, ::1 port 5: " in str(error)
    assert "every interface port 5" in str(MasterListenError(None, 5, OSError(1, "x")))
