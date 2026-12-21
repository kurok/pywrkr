"""URLs with credentials stay out of plugin, --url-file and library-mode messages (#498)."""

from __future__ import annotations

import asyncio
import logging
from unittest import mock

import pytest

import pywrkr
from pytest_pywrkr import resolve_target
from pywrkr import main as main_mod
from pywrkr import workers
from pywrkr.config import default_step_name
from pywrkr.multi_url import load_url_file

_LINE = "PSOT https://svc:PW@h/x?token=SECRET\n"


def _run_cli(argv, capsys):
    with mock.patch("sys.argv", ["pywrkr", *argv]), pytest.raises(SystemExit) as exc:
        main_mod.main()
    return exc.value.code, capsys.readouterr()


def test_resolve_target_error_redacts_the_query():
    with pytest.raises(pytest.UsageError) as exc:
        resolve_target("/v1/s?api_key=SECRET", None)
    text = str(exc.value)
    assert "/v1/s?api_key=<redacted>" in text
    assert "SECRET" not in text


def test_resolve_target_joins_the_base_url():
    """Regression: the returned URL is not redacted."""
    assert resolve_target("/a?k=v", "http://h/") == "http://h/a?k=v"


def test_library_request_error_redacts_the_url(caplog):
    async def handle(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: zz\r\n\r\n")
        await writer.drain()
        writer.close()

    async def go():
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            await pywrkr.arun(
                f"http://127.0.0.1:{port}/x?api_key=SECRET", connections=1, num_requests=1
            )
        finally:
            server.close()
            await server.wait_closed()

    with caplog.at_level(logging.DEBUG, logger="pywrkr"):
        asyncio.run(go())
    assert "Request error" in caplog.text
    assert "SECRET" not in caplog.text


def test_worker_crash_log_redacts_the_url(caplog):
    class Boom(Exception):
        pass

    async def crash(*args, **kwargs):
        raise Boom("failed for https://svc:PW@h/x?token=SECRET")

    async def go():
        with mock.patch.object(workers, "worker", crash):
            await pywrkr.arun("http://127.0.0.1:1/", connections=1, duration=1)

    with caplog.at_level(logging.DEBUG, logger="pywrkr"):
        try:
            asyncio.run(go())
        except Exception:  # the crash may also fail the run; only the log matters
            pass
    assert "crashed" in caplog.text
    assert "SECRET" not in caplog.text
    assert "PW@" not in caplog.text


def test_url_file_unknown_method_error_hides_the_line(tmp_path):
    path = tmp_path / "urls.txt"
    path.write_text(_LINE)
    with pytest.raises(ValueError) as exc:
        load_url_file(str(path))
    text = str(exc.value)
    assert "line 1" in text
    assert "PSOT" in text
    for secret in ("SECRET", "PW", "svc"):
        assert secret not in text


def test_url_file_error_is_clean_on_the_cli(tmp_path, capsys):
    path = tmp_path / "urls.txt"
    path.write_text(_LINE)
    code, out = _run_cli(["--url-file", str(path), "-n", "1"], capsys)
    assert code == 64
    # argparse's usage text names `--worker-secret SECRET`, so look for the value
    # with its marker.
    assert "token=SECRET" not in out.err
    assert "PW@" not in out.err
    assert "token=SECRET" not in out.out


@pytest.mark.parametrize(
    "target",
    [
        '"https://svc:SECRETPW@h.example/health',
        "http:/svc:SECRETPW@h.example/health",
        "my_scheme://svc:SECRETPW@h.example/x",
    ],
)
def test_cli_error_for_a_malformed_url_has_no_password(target, capsys):
    """Regression: fixed by #495; kept here with the rest of the leak gate."""
    code, out = _run_cli([target, "-n", "1"], capsys)
    assert code == 64
    assert "SECRETPW" not in out.err
    assert "SECRETPW" not in out.out


def test_step_name_for_a_templated_url_has_no_password():
    """Regression: fixed by #495."""
    name = default_step_name("GET", "${scheme}://user:SECRETPW@host/x")
    assert "host/x" in name
    assert "SECRETPW" not in name
