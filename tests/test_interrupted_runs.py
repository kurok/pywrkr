"""A run stopped by SIGINT/SIGTERM reports what it measured and exits 130 (#389)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from io import StringIO
from unittest.mock import patch

import pytest
from aiohttp import web

import pywrkr
from pywrkr.api import build_result
from pywrkr.config import BenchmarkConfig, Interrupt, StepResult, WorkerStats
from pywrkr.distributed import _recv_msg, _send_msg, _serialize_stats, run_master
from pywrkr.exit_codes import (
    _PRECEDENCE,
    EXIT_EXPORT_FAILED,
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_REGRESSION,
    EXIT_THRESHOLD,
    autofind_exit_code,
    combine_exit_codes,
)
from pywrkr.reporting import _banner_html, build_results_dict, print_results

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

#: Seconds a signalled process gets to print its report and exit. The runs are
#: -d 30, so anything near this means the signal did nothing.
EXIT_BUDGET = 5.0


def free_port() -> int:
    with closing(socket.socket()) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Target:
    """An aiohttp server on a free port, in its own thread, counting hits per path."""

    def __init__(self, slow: float = 0.0) -> None:
        self.hits: Counter[str] = Counter()
        self.slow = slow
        self.port = free_port()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def _handle(self, request: web.Request) -> web.Response:
        self.hits[request.path] += 1
        await asyncio.sleep(self.slow or 0.002)
        return web.Response(text="ok")

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            app = web.Application()
            app.router.add_get("/{tail:.*}", self._handle)
            runner = web.AppRunner(app)
            try:
                self._loop.run_until_complete(runner.setup())
                self._loop.run_until_complete(web.TCPSite(runner, "127.0.0.1", self.port).start())
                self._ready.set()
                self._loop.run_forever()
            finally:
                self._loop.run_until_complete(runner.cleanup())
        finally:
            self._loop.close()

    def __enter__(self) -> "Target":
        self._thread.start()
        assert self._ready.wait(10), "test server did not start"
        return self

    def __exit__(self, *exc: object) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)

    def wait_for_hits(self, path: str, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while not self.hits[path]:
            assert time.monotonic() < deadline, f"no request reached {path}"
            time.sleep(0.02)


@pytest.fixture
def target() -> Iterator[Target]:
    with Target() as t:
        yield t


def spawn(*args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "pywrkr", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def start_master(*args: str) -> tuple[subprocess.Popen, int]:
    """Start a ``--master`` on a free port and wait until it listens; return it and the port.

    ``free_port`` only reserves the port until its socket closes, so under
    parallel tests another process can take it before the master binds. Retry
    on a new port when the master exits with "address already in use".

    Readiness is judged by failing to bind the port, not by connecting to it: a
    connection would be admitted as one of the workers the master waits for.
    """
    for _ in range(5):
        port = free_port()
        proc = spawn("--master", "--bind", "127.0.0.1", "--port", str(port), *args)
        deadline = time.monotonic() + 20
        while proc.poll() is None:
            with closing(socket.socket()) as probe:
                try:
                    probe.bind(("127.0.0.1", port))
                except OSError:
                    time.sleep(0.1)  # in use: the master, or a stranger that it will outlive
                    if proc.poll() is None:
                        return proc, port
                    break
            assert time.monotonic() < deadline, "master did not listen"
            time.sleep(0.05)
        _, err = proc.communicate()
        if "address already in use" not in err.lower():
            pytest.fail(f"master exited before listening\n{err}")
    raise AssertionError("no free port for the master after 5 tries")


def finish(
    proc: subprocess.Popen, *signals: int, timeout: float = 30.0
) -> tuple[int, str, str, float]:
    """Send *signals*, wait; return (rc, stdout, stderr, seconds taken after the signal)."""
    t0 = time.monotonic()
    for sig in signals:
        proc.send_signal(sig)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:  # a hang is a failure, not a stuck suite
        proc.kill()
        out, err = proc.communicate()
        pytest.fail(f"process hung {timeout}s after the signal\n{out}\n{err}")
    return proc.returncode, out, err, time.monotonic() - t0


# --- exit code -----------------------------------------------------------------


def test_interrupted_ranks_above_every_verdict() -> None:
    assert EXIT_INTERRUPTED == 130
    # Left out of _PRECEDENCE on purpose: an unknown code ranks highest.
    assert EXIT_INTERRUPTED not in _PRECEDENCE
    for other in (EXIT_THRESHOLD, EXIT_REGRESSION, EXIT_FAILED, EXIT_EXPORT_FAILED, 0):
        assert combine_exit_codes(other, EXIT_INTERRUPTED) == EXIT_INTERRUPTED
        assert combine_exit_codes(EXIT_INTERRUPTED, other) == EXIT_INTERRUPTED
    every = (EXIT_THRESHOLD, EXIT_REGRESSION, EXIT_FAILED, EXIT_EXPORT_FAILED, EXIT_INTERRUPTED)
    assert combine_exit_codes(*every) == EXIT_INTERRUPTED


# --- result schema and reports ---------------------------------------------------


def test_results_dict_always_has_interrupted() -> None:
    stats = WorkerStats()
    assert build_results_dict(stats, 1.0, 1)["interrupted"] is False
    assert build_results_dict(stats, 1.0, 1, interrupted=True)["interrupted"] is True
    assert build_results_dict(stats, 1.0, 1)["schema_version"] == 1


def test_library_result_matches_cli_json_shape() -> None:
    result = build_result(WorkerStats(), BenchmarkConfig(url="http://x/", duration=1), 1.0)
    assert result.to_dict()["interrupted"] is False


def test_html_banner_marks_an_interrupted_run() -> None:
    stats = WorkerStats()
    stats.total_requests = 10
    assert "Interrupted" not in _banner_html(stats, [])
    banner = _banner_html(stats, [], True)
    assert 'class="banner red"' in banner and "Interrupted" in banner


def test_terminal_summary_marks_an_interrupted_run() -> None:
    stats = WorkerStats()
    stats.total_requests = 10
    config = BenchmarkConfig(url="http://x/", duration=1)
    for flag in (False, True):
        out = StringIO()
        print_results(stats, 1.0, 1, 0.0, config, file=out, interrupted=flag)
        assert ("Interrupted: " in out.getvalue()) is flag


def test_autofind_exit_code_130_and_interrupted_step_is_not_judged() -> None:
    ok = StepResult(1, 1.0, 0.01, 0.02, 0.03, 0.0, 10, 0, True, export_errors=[])
    cut = StepResult(2, 1.0, 0.01, 0.02, 0.03, 0.0, 10, 10, False, interrupted=True)
    assert autofind_exit_code([ok, cut]) == EXIT_INTERRUPTED
    # Its all-errors numbers must not turn into an "every request failed" exit 1.
    assert autofind_exit_code([cut]) == EXIT_INTERRUPTED


# --- subprocess: single run and -u ------------------------------------------------


@posix_only
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["SIGINT", "SIGTERM"])
@pytest.mark.parametrize("mode", [["-c", "2"], ["-u", "2"]], ids=["connections", "users"])
def test_signal_gives_partial_report_json_and_130(
    target: Target, tmp_path, sig: int, mode: list[str]
) -> None:
    out_json = tmp_path / "r.json"
    proc = spawn(target.base + "/", *mode, "-d", "30", "--json", str(out_json))
    target.wait_for_hits("/")
    time.sleep(0.5)
    rc, out, err, took = finish(proc, sig)

    assert rc == 130, err
    assert took < EXIT_BUDGET
    assert "BENCHMARK RESULTS" in out
    assert re.search(r"Interrupted:\s+yes", out)
    assert "Traceback" not in err
    data = json.loads(out_json.read_text())
    assert data["interrupted"] is True
    assert data["total_requests"] > 0
    assert data["duration_sec"] < 25


@posix_only
def test_deadline_run_is_not_interrupted(target: Target, tmp_path) -> None:
    out_json = tmp_path / "r.json"
    rc, out, err, _ = finish(
        spawn(target.base + "/", "-c", "2", "-d", "1", "--json", str(out_json))
    )
    assert rc == 0, err
    assert json.loads(out_json.read_text())["interrupted"] is False
    assert "Interrupted" not in out


# --- subprocess: --url-file ---------------------------------------------------------


@posix_only
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["SIGINT", "SIGTERM"])
def test_url_file_signal_writes_combined_json(target: Target, tmp_path, sig: int) -> None:
    urls = tmp_path / "urls.txt"
    urls.write_text("\n".join(f"{target.base}/{p}" for p in "abc") + "\n")
    out_json = tmp_path / "r.json"
    proc = spawn("--url-file", str(urls), "-c", "2", "-d", "2", "--json", str(out_json))
    target.wait_for_hits("/b")  # the first endpoint is done, the second is running
    time.sleep(0.5)
    rc, out, err, took = finish(proc, sig, timeout=20)

    assert rc == 130, err
    assert took < EXIT_BUDGET
    assert target.hits["/c"] == 0, "the third endpoint must not start"
    data = json.loads(out_json.read_text())
    assert data["interrupted"] is True
    assert [e["url"].rsplit("/", 1)[1] for e in data["endpoints"]] == ["a", "b"]
    assert data["endpoints"][0]["interrupted"] is False
    assert data["endpoints"][1]["interrupted"] is True
    assert data["endpoints"][1]["total_requests"] > 0
    assert "Interrupted: yes" in out


# --- subprocess: --autofind -----------------------------------------------------------


@posix_only
def test_autofind_signal_is_inconclusive(target: Target, tmp_path) -> None:
    out_json = tmp_path / "r.json"
    proc = spawn(
        target.base + "/",
        "--autofind",
        "--step-duration",
        "30",
        "--start-users",
        "2",
        "--json",
        str(out_json),
    )
    target.wait_for_hits("/")
    time.sleep(0.5)
    rc, out, err, took = finish(proc, signal.SIGINT)

    assert rc == 130, err
    assert took < EXIT_BUDGET
    assert "Maximum sustainable" not in out
    assert "Interrupted: result inconclusive" in out
    data = json.loads(out_json.read_text())
    assert data["interrupted"] is True
    assert data["max_sustainable_users"] is None
    assert data["steps"][-1]["interrupted"] is True


# --- subprocess: --master -----------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("count", [1, 2], ids=["first-signal", "second-signal"])
def test_master_signal_while_waiting_for_workers(count: int) -> None:
    # Listening, so the handlers are installed too.
    proc, _ = start_master("--expect-workers", "2", "http://127.0.0.1:9/", "-d", "5")
    time.sleep(0.3)
    rc, _, err, took = finish(proc, *[signal.SIGINT] * count, timeout=20)
    assert rc == 130, err
    assert took < EXIT_BUDGET
    assert "Traceback" not in err


# --- in-process --------------------------------------------------------------------------


def _config(target: Target, **kw) -> BenchmarkConfig:
    kw.setdefault("connections", 2)
    kw.setdefault("duration", 30)
    return BenchmarkConfig(url=target.base + "/", threads=1, _quiet=True, **kw)


@posix_only
def test_in_process_sigint_stops_run_and_restores_handlers() -> None:
    before = signal.getsignal(signal.SIGINT)

    async def go():
        loop = asyncio.get_running_loop()
        loop.call_later(1, os.kill, os.getpid(), signal.SIGINT)
        t0 = time.monotonic()
        stats, code = await pywrkr.workers.run_benchmark(_config(target))
        return stats, code, time.monotonic() - t0

    with Target() as target:
        stats, code, took = asyncio.run(go())
    assert code == 130
    assert 0.5 < took < EXIT_BUDGET
    assert stats.total_requests > 0
    assert signal.getsignal(signal.SIGINT) is before  # handlers are removed again


@posix_only
def test_in_process_user_simulation_sigterm() -> None:
    async def go():
        asyncio.get_running_loop().call_later(1, os.kill, os.getpid(), signal.SIGTERM)
        return await pywrkr.workers.run_user_simulation(_config(target, users=2))

    with Target() as target:
        _, code = asyncio.run(go())
    assert code == 130


def test_in_process_deadline_is_not_an_interrupt() -> None:
    async def go():
        return await pywrkr.workers.run_benchmark(_config(target, duration=1))

    with Target() as target:
        _, code = asyncio.run(go())
    assert code == 0


def test_library_run_installs_no_handlers() -> None:
    async def go():
        before = signal.getsignal(signal.SIGINT)
        await pywrkr.workers.run_benchmark(
            _config(target, duration=1), install_signal_handlers=False
        )
        return before, signal.getsignal(signal.SIGINT)

    with Target() as target:
        before, after = asyncio.run(go())
    assert after is before


def test_signal_after_the_deadline_is_a_first_interrupt_not_a_force() -> None:
    """Requests still in flight at the deadline get the grace period; a signal then is
    an interrupt (exit 130), and the grace still runs because nobody forced it."""

    async def go():
        interrupt = Interrupt()
        # Deadline at 1s; the slow target holds requests past it into the grace.
        asyncio.get_running_loop().call_later(1.4, interrupt.handle_signal)
        t0 = time.monotonic()
        with patch("sys.stdout", new_callable=StringIO):
            _, code = await pywrkr.workers.run_benchmark(
                _config(target, duration=1, timeout_sec=30), interrupt=interrupt
            )
        return code, interrupt, time.monotonic() - t0

    with Target(slow=6.0) as target:
        code, interrupt, took = asyncio.run(go())
    assert code == 130
    assert interrupt.interrupted.is_set()
    assert not interrupt.force.is_set()
    assert took > 1.9, f"a first interrupt must not skip the grace ({took:.1f}s)"


def test_second_signal_forces_the_stop_during_the_grace() -> None:
    async def go():
        interrupt = Interrupt()
        loop = asyncio.get_running_loop()
        loop.call_later(0.5, interrupt.handle_signal)
        loop.call_later(0.9, interrupt.handle_signal)
        t0 = time.monotonic()
        _, code = await pywrkr.workers.run_benchmark(
            _config(target, timeout_sec=30), interrupt=interrupt
        )
        return code, interrupt, time.monotonic() - t0

    with Target(slow=6.0) as target:
        code, interrupt, took = asyncio.run(go())
    assert code == 130
    assert interrupt.force.is_set()
    assert took < 1.8, f"the grace is 2s and a second signal ends it ({took:.1f}s)"


# --- master: partial report from the workers that finished -----------------------------


def test_master_reports_finished_workers_when_interrupted(tmp_path) -> None:
    out_json = tmp_path / "m.json"
    port = free_port()

    async def fake_worker(finish_run: bool) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            await _recv_msg(reader)  # the config
            if finish_run:
                stats = WorkerStats()
                stats.total_requests = 42
                await _send_msg(
                    writer, {"type": "result", "stats": _serialize_stats(stats), "duration": 1.0}
                )
            else:
                await asyncio.sleep(30)  # still running when the signal lands
        finally:
            writer.close()
            await writer.wait_closed()

    async def go():
        interrupt = Interrupt()
        ready = asyncio.Event()
        config = BenchmarkConfig(url="http://127.0.0.1:9/", duration=30, json_output=str(out_json))
        master = asyncio.create_task(
            run_master(config, "127.0.0.1", port, 2, ready=ready, interrupt=interrupt)
        )
        await ready.wait()
        workers = [asyncio.create_task(fake_worker(f)) for f in (True, False)]
        try:
            await asyncio.sleep(1.0)
            interrupt.handle_signal()
            with patch("sys.stdout", new_callable=StringIO):
                return await asyncio.wait_for(master, 10)
        finally:
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    # The silent worker never answers the stop; do not wait the full grace for it.
    with patch("pywrkr.distributed.WORKER_STOP_GRACE_SECONDS", 0.5):
        result = asyncio.run(go())
    assert result is not None
    stats, code = result
    assert code == 130
    assert stats.total_requests == 42
    assert json.loads(out_json.read_text())["interrupted"] is True


# --- follow-ups to #397 ------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "sigint"])
def test_run_restores_the_previous_signal_handler_inside_the_loop(sig: int) -> None:
    """remove_signal_handler resets to SIG_DFL / default_int_handler; the caller's stays."""

    def mine(signum, frame):  # pragma: no cover - never fired
        pass

    original = signal.signal(sig, mine)

    async def go():
        await pywrkr.workers.run_benchmark(_config(target, duration=1))
        # Still inside the loop: asyncio.run has not yet torn its own state down.
        return signal.getsignal(sig)

    try:
        with Target() as target:
            after = asyncio.run(go())
    finally:
        signal.signal(sig, original)
    assert after is mine


@posix_only
def test_master_interrupted_with_no_workers_writes_the_report(tmp_path) -> None:
    out_json = tmp_path / "m.json"
    proc, _ = start_master(
        "--expect-workers", "2", "http://127.0.0.1:9/", "-d", "5", "--json", str(out_json)
    )
    time.sleep(0.3)
    rc, _, err, took = finish(proc, signal.SIGINT, timeout=20)
    assert rc == 130, err
    assert took < EXIT_BUDGET
    assert "Traceback" not in err
    data = json.loads(out_json.read_text())
    assert data["interrupted"] is True
    assert data["total_requests"] == 0


@pytest.mark.parametrize("users", [None, 2], ids=["benchmark", "user-simulation"])
def test_setup_failure_leaves_no_relay_task(users: int | None) -> None:
    async def go():
        with patch("pywrkr.workers.create_backend", side_effect=RuntimeError("boom")):
            config = _config(target, duration=1, **({"users": users} if users else {}))
            run = pywrkr.workers.run_user_simulation if users else pywrkr.workers.run_benchmark
            with pytest.raises(RuntimeError, match="boom"):
                await run(config, install_signal_handlers=False)
        await asyncio.sleep(0)
        return [
            t
            for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and "_relay_interrupt" in repr(t.get_coro())
        ]

    with Target() as target:
        assert asyncio.run(go()) == []


def test_run_in_a_worker_thread_installs_no_handlers() -> None:
    """add_signal_handler raises RuntimeError off the main thread; the run must still work."""
    result: list[tuple] = []
    errors: list[Exception] = []

    def work() -> None:
        try:
            with Target() as target:
                result.append(
                    asyncio.run(pywrkr.workers.run_benchmark(_config(target, duration=1)))
                )
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    t = threading.Thread(target=work)
    t.start()
    t.join(30)
    assert not errors, errors
    assert result and result[0][1] == 0


def test_csv_without_latencies_is_not_a_write_failure(tmp_path):
    """An empty run writes no CSV, but that must not count as a failed output."""
    from io import StringIO

    from pywrkr.config import BenchmarkConfig, WorkerStats
    from pywrkr.reporting import _write_output_files

    config = BenchmarkConfig(url="http://127.0.0.1:1/", csv_output=str(tmp_path / "out.csv"))
    out = StringIO()
    ok = _write_output_files(WorkerStats(), 1.0, 1, 0.0, config, file=out)
    assert ok is True
    assert "CSV percentile data written" not in out.getvalue()


# --- subprocess: an interrupt reaches the workers, and a worker's interrupt the master (#423) ---


def spawn_worker(port: int) -> subprocess.Popen:
    return spawn("--worker", f"127.0.0.1:{port}")


def wait_exit(proc: subprocess.Popen, timeout: float) -> tuple[int, str, str, float]:
    """Wait for *proc* with no signal; return (rc, stdout, stderr, seconds)."""
    return finish(proc, timeout=timeout)


def hits_stay_put(target: Target, seconds: float = 1.0) -> None:
    before = sum(target.hits.values())
    time.sleep(seconds)
    assert sum(target.hits.values()) == before, "the target is still being hit"


def reap(*procs: subprocess.Popen) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


@posix_only
def test_master_interrupt_stops_the_workers(target: Target, tmp_path) -> None:
    out_json = tmp_path / "m.json"
    master, port = start_master(
        "--expect-workers", "2", target.base + "/", "-c", "2", "-d", "30", "--json", str(out_json)
    )
    workers = [spawn_worker(port) for _ in range(2)]
    try:
        target.wait_for_hits("/")
        time.sleep(0.5)
        rc, _, err, took = finish(master, signal.SIGINT, timeout=25)
        assert rc == 130, err
        assert took < 15, f"the stop did not reach the workers ({took:.1f}s)"
        assert "Traceback" not in err
        for w in workers:
            wrc, _, werr, _ = wait_exit(w, 10)
            assert wrc == 130, werr
            assert "Traceback" not in werr
        hits_stay_put(target)
    finally:
        reap(master, *workers)
    data = json.loads(out_json.read_text())
    assert data["interrupted"] is True
    assert data["total_requests"] > 0
    assert data["duration_sec"] < 25


@posix_only
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["SIGINT", "SIGTERM"])
def test_worker_interrupt_marks_the_merged_run(target: Target, tmp_path, sig: int) -> None:
    out_json = tmp_path / "m.json"
    master, port = start_master(
        "--expect-workers", "1", target.base + "/", "-c", "2", "-d", "30", "--json", str(out_json)
    )
    worker = spawn_worker(port)
    try:
        target.wait_for_hits("/")
        time.sleep(0.5)
        wrc, _, werr, _ = finish(worker, sig, timeout=15)
        assert wrc == 130, werr
        mrc, _, merr, _ = wait_exit(master, 20)
        assert mrc == 130, merr
        assert "Traceback" not in merr + werr
        hits_stay_put(target)
    finally:
        reap(master, worker)
    data = json.loads(out_json.read_text())
    assert data["interrupted"] is True
    assert data["duration_sec"] < 15


@posix_only
def test_one_interrupted_worker_marks_the_run_and_the_other_finishes(
    target: Target, tmp_path
) -> None:
    out_json = tmp_path / "m.json"
    master, port = start_master(
        "--expect-workers", "2", target.base + "/", "-c", "2", "-d", "6", "--json", str(out_json)
    )
    first, second = spawn_worker(port), spawn_worker(port)
    try:
        target.wait_for_hits("/")
        time.sleep(0.5)
        rc1, _, err1, _ = finish(first, signal.SIGINT, timeout=15)
        assert rc1 == 130, err1
        rc2, _, err2, _ = wait_exit(second, 20)
        assert rc2 == 0, err2  # the master did not stop it; it ran its full -d 6
        mrc, _, merr, _ = wait_exit(master, 20)
        assert mrc == 130, merr
    finally:
        reap(master, first, second)
    data = json.loads(out_json.read_text())
    assert data["interrupted"] is True
    assert data["tags"]["workers_reported"] == "2"


@posix_only
def test_killed_master_stops_the_worker(target: Target) -> None:
    master, port = start_master("--expect-workers", "1", target.base + "/", "-c", "2", "-d", "30")
    worker = spawn_worker(port)
    try:
        target.wait_for_hits("/")
        time.sleep(0.5)
        master.kill()
        master.communicate()
        wrc, _, werr, took = wait_exit(worker, 15)
        assert wrc == 1, werr
        assert took < 10
        assert "Traceback" not in werr
        hits_stay_put(target)
    finally:
        reap(master, worker)


def _read_frame(sock: socket.socket) -> dict:
    def _exact(n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            assert chunk, "the master closed the connection"
            buf += chunk
        return buf

    return json.loads(_exact(int.from_bytes(_exact(4), "big")))


@posix_only
def test_second_interrupt_skips_the_worker_grace() -> None:
    master, port = start_master("--expect-workers", "1", "http://127.0.0.1:9/", "-d", "30")
    try:
        # A worker that takes its config and then never answers anything.
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            assert _read_frame(sock)["type"] == "config"
            master.send_signal(signal.SIGINT)
            assert _read_frame(sock) == {"type": "stop"}
            t0 = time.monotonic()
            master.send_signal(signal.SIGINT)
            rc, _, err, _ = finish(master, timeout=10)
            took = time.monotonic() - t0
        assert rc == 130, err
        assert took < EXIT_BUDGET, f"the second signal should skip the 10s grace ({took:.1f}s)"
    finally:
        reap(master)
