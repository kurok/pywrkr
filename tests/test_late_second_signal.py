"""A second Ctrl-C that arrives while an interrupted run is ending must not change exit 130."""

import asyncio
import http.server
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from pywrkr import run_lifecycle
from pywrkr.config import Interrupt
from pywrkr.run_lifecycle import run_then_exit

# Runs the real CLI and delivers the second SIGINT right after asyncio.run() has
# returned, which is where a real one lands a few milliseconds after the first.
CHILD = """
import asyncio, os, signal, sys, threading
from pywrkr.main import main
second = sys.argv.pop(1) == "second"
real_run = asyncio.run
def run(*args, **kwargs):
    threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGINT)).start()
    result = real_run(*args, **kwargs)
    if second:
        os.kill(os.getpid(), signal.SIGINT)
    return result
asyncio.run = run
main()
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("signals", ["first", "second"], ids=["control-one-signal", "two-signals"])
def test_exit_code_is_130(signals):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                CHILD,
                signals,
                "-d",
                "20",
                "-u",
                "2",
                "-c",
                "2",
                "--think-time",
                "10",
                f"http://127.0.0.1:{server.server_port}/",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        server.shutdown()
    assert "partial results" in done.stdout
    assert "Traceback" not in done.stderr, done.stderr
    assert done.returncode == 130


def _pywrkr(*arguments):
    return subprocess.Popen(
        [sys.executable, "-m", "pywrkr", *arguments],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def _signal_twice(process, signum, gap):
    """Two signals *gap* seconds apart, then a few more; return what it wrote to stderr."""
    process.send_signal(signum)
    time.sleep(gap)
    process.send_signal(signum)
    for _ in range(3):
        time.sleep(0.015)
        process.send_signal(signum)  # does nothing when the process is gone
    return process.communicate(timeout=30)[1]


def _end(process):
    if process.poll() is None:
        process.kill()
    process.communicate()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("mode", ["-c", "-u", "--autofind", "--url-file", "ws"])
@pytest.mark.parametrize("gap", [0.004, 0.015])
def test_real_signals_in_quick_succession(signum, mode, gap, tmp_path):
    """Two signals give 130, wherever in the end of the run the second one lands."""
    # Accepts connections and answers nothing. One that arrives says that the run
    # has started, so its handlers are there, however slow the machine is.
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(30)
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        if mode == "--url-file":
            (tmp_path / "urls.txt").write_text(url)
            arguments = ["--url-file", str(tmp_path / "urls.txt"), "-d", "60"]
        elif mode == "--autofind":
            arguments = [url, "--autofind", "--step-duration", "60"]
        elif mode == "ws":
            arguments = [url.replace("http", "ws"), "-c", "2", "-d", "60"]
        else:
            arguments = [url, mode, "2", "-d", "60"]
        process = _pywrkr(*arguments)
        try:
            connection, _ = listener.accept()
            with connection:
                errors = _signal_twice(process, signum, gap)
        finally:
            _end(process)
    assert "Traceback" not in errors, errors
    assert process.returncode == 130, errors


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("target", ["--master", "--worker"])
def test_real_signals_to_a_distributed_run(signum, target):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(0.25)
        with socket.create_server(("127.0.0.1", 0)) as probe:
            port = str(probe.getsockname()[1])
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        nodes = {
            "--master": _pywrkr(
                url,
                "--master",
                "--bind",
                "127.0.0.1",
                "--port",
                port,
                "--expect-workers",
                "1",
                "-c",
                "2",
                "-d",
                "60",
            ),
            "--worker": _pywrkr("--worker", f"127.0.0.1:{port}"),
        }
        try:
            connection = None
            give_up = time.monotonic() + 60
            while connection is None and time.monotonic() < give_up:
                try:
                    connection, _ = listener.accept()
                except TimeoutError:
                    if nodes["--worker"].poll() is not None:  # the master was not ready
                        _end(nodes["--worker"])
                        nodes["--worker"] = _pywrkr("--worker", f"127.0.0.1:{port}")
            assert connection is not None, "the run did not start"
            with connection:
                errors = _signal_twice(nodes[target], signum, 0.012)
        finally:
            for process in nodes.values():
                _end(process)
    assert "Traceback" not in errors, errors
    assert nodes[target].returncode == 130, errors


async def _interrupted_run():
    interrupt = Interrupt()
    uninstall = interrupt.install()
    signal.raise_signal(signal.SIGTERM)
    await asyncio.wait_for(interrupt.interrupted.wait(), 10)
    uninstall()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_the_second_late_signal_exits_and_the_last_steps_ignore_all(monkeypatch):
    exits, last_steps = [], []
    monkeypatch.setattr(run_lifecycle.os, "_exit", exits.append)
    monkeypatch.setattr(run_lifecycle.atexit, "register", last_steps.append)
    before = {
        signal.SIGINT: signal.signal(signal.SIGINT, signal.default_int_handler),
        signal.SIGTERM: signal.signal(signal.SIGTERM, signal.SIG_DFL),
    }
    try:
        run_then_exit(_interrupted_run())
        signal.raise_signal(signal.SIGINT)
        assert exits == []
        signal.raise_signal(signal.SIGINT)
        assert exits == [130]
        (ignore,) = last_steps
        ignore()
        assert {signal.getsignal(signum) for signum in before} == {signal.SIG_IGN}
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_handlers_of_the_caller_come_back_after_an_interrupted_run():
    def own(*_):
        pass

    signums = (signal.SIGINT, signal.SIGTERM)
    before = [signal.signal(signum, own) for signum in signums]
    try:
        run_then_exit(_interrupted_run())
        assert Interrupt.seen
        assert [signal.getsignal(signum) for signum in signums] == [own, own]
    finally:
        for signum, handler in zip(signums, before):
            signal.signal(signum, handler)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_run_without_an_interrupt_leaves_the_handlers_alone():
    async def run():
        uninstall = Interrupt().install()
        uninstall()
        return 5

    before = [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)]
    assert run_then_exit(run()) == 5
    assert [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)] == before


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_signal_before_the_run_has_handlers_acts_as_usual():
    async def run():
        signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(5)

    # A shell starts a background job with SIGINT ignored, so set it here.
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            run_then_exit(run())
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, before)


def test_in_another_thread_it_only_runs():
    async def run():
        return 7

    results = []
    thread = threading.Thread(target=lambda: results.append(run_then_exit(run())))
    thread.start()
    thread.join(10)
    assert results == [7]
