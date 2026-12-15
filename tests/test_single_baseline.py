"""``--save-baseline`` and ``--baseline`` on a single run (#431, #432).

#431: a baseline file is only replaced by a run that completed. An interrupted
run, a run where every request failed, a crashed worker, an unwritable output or
(distributed) missing workers leave the file as it was. A breached threshold or a
regression still saves, as with ``--url-file``.

#432: the same file for both flags is refused up front (64), and the baseline is
always read before anything is written, so a run is never compared with itself.

Every server binds port 0. Nothing waits on a fixed sleep: the interrupt tests
wait until a request has reached the server.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from aiohttp import WSMsgType, web

from pywrkr import exit_codes
from pywrkr.compare import parse_fail_on
from pywrkr.config import (
    BenchmarkConfig,
    Interrupt,
    Scenario,
    ScenarioStep,
    WebSocketConfig,
    WorkerStats,
)
from pywrkr.distributed import _recv_msg, _send_msg, _serialize_stats, run_master
from pywrkr.multi_baseline import _save_skip_reason
from pywrkr.multi_types import MultiUrlResult
from pywrkr.reporting import (
    all_requests_failed,
    check_baseline_paths,
    failed_run_reason,
    parse_threshold,
    run_baseline_gate,
)
from pywrkr.websockets import run_websocket_benchmark
from pywrkr.workers import run_benchmark, run_user_simulation

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

#: What the "good" baseline file holds. Tests compare bytes, so any text will do.
GOOD = '{"sentinel": "a good baseline"}\n'
BREACH = parse_threshold("p95 < 1us")


# ---------------------------------------------------------------------------
# Servers and helpers
# ---------------------------------------------------------------------------


class Target:
    """An aiohttp server on port 0 in its own thread: HTTP with a fixed status, and ``/ws``."""

    def __init__(self, status: int = 200, delay: float = 0.0) -> None:
        self.status = status
        self.delay = delay
        self.hits: Counter[str] = Counter()
        self.port = 0
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def requests(self) -> int:
        return sum(self.hits.values())

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    async def _http(self, request: web.Request) -> web.Response:
        self.hits[request.path] += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return web.Response(status=self.status, text="x")

    async def _echo(self, request: web.Request) -> web.WebSocketResponse:
        self.hits[request.path] += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type is WSMsgType.TEXT:
                await ws.send_str("reply:" + msg.data)
        return ws

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        app = web.Application()
        app.router.add_get("/ws", self._echo)
        app.router.add_route("*", "/{tail:.*}", self._http)
        runner = web.AppRunner(app)
        self._loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", 0)
        self._loop.run_until_complete(site.start())
        self.port = site._server.sockets[0].getsockname()[1]
        self._ready.set()
        self._loop.run_forever()
        self._loop.run_until_complete(runner.cleanup())

    def __enter__(self) -> "Target":
        self._thread.start()
        assert self._ready.wait(10), "test server did not start"
        return self

    def __exit__(self, *exc: object) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)

    def wait_for_request(self, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while not self.requests:
            assert time.monotonic() < deadline, "no request reached the server"
            time.sleep(0.02)


@pytest.fixture
def target() -> Iterator[Target]:
    with Target() as t:
        yield t


@pytest.fixture
def failing() -> Iterator[Target]:
    with Target(status=500) as t:
        yield t


def closed_port_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}/"


def cli(*argv: str, cwd: "Path | None" = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pywrkr", *argv],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=cwd,
    )


def good_file(tmp_path: Path, name: str = "b.json") -> Path:
    path = tmp_path / name
    path.write_text(GOOD)
    return path


def assert_kept(path: Path, reason: str, err: str) -> None:
    assert path.read_text() == GOOD, "the good baseline was replaced"
    assert f"Baseline not saved to {path}: {reason}" in err
    assert "Traceback" not in err


def http_config(url: str, save: Path, **kw) -> BenchmarkConfig:
    kw.setdefault("num_requests", 8)
    kw.setdefault("connections", 2)
    kw.setdefault("duration", None)
    return BenchmarkConfig(url=url, save_baseline=str(save), **kw)


def run_http(config: BenchmarkConfig, **kw) -> tuple[WorkerStats, int]:
    return asyncio.run(run_benchmark(config, install_signal_handlers=False, **kw))


def users_config(url: str, save: Path, **kw) -> BenchmarkConfig:
    return BenchmarkConfig(
        url=url, users=2, duration=0.5, connections=2, save_baseline=str(save), **kw
    )


def scenario_config(base: str, save: Path, **kw) -> BenchmarkConfig:
    return BenchmarkConfig(
        url=base + "/",
        users=2,
        duration=0.5,
        connections=2,
        save_baseline=str(save),
        scenario=Scenario(base_url=base, steps=[ScenarioStep(path="/s", name="s")]),
        **kw,
    )


def run_users(config: BenchmarkConfig) -> tuple[WorkerStats, int]:
    return asyncio.run(run_user_simulation(config, install_signal_handlers=False))


def ws_config(url: str, save: Path, **kw) -> BenchmarkConfig:
    kw.setdefault("websocket", WebSocketConfig(messages=["hi"], message_interval=0.01))
    return BenchmarkConfig(url=url, connections=3, duration=1.0, save_baseline=str(save), **kw)


def run_ws(config: BenchmarkConfig) -> tuple[WorkerStats, int]:
    return asyncio.run(run_websocket_benchmark(config, install_signal_handlers=False))


def crash_first_request():
    """Make the first ``_execute_request`` raise, so one worker crashes."""
    from pywrkr import workers

    real = workers._execute_request
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return await real(*args, **kwargs)

    return patch("pywrkr.workers._execute_request", flaky)


def crash_first_socket():
    from pywrkr import websockets as ws_mod

    real = ws_mod._run_one_connection
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return await real(*args, **kwargs)

    return patch("pywrkr.websockets._run_one_connection", flaky)


def make_run(
    path: Path, delay: float, requests: int = 10, connections: int = 2, **kw
) -> BenchmarkConfig:
    """Run against a server that answers after *delay* and write the results to *path*."""
    with Target(delay=delay) as srv:
        config = BenchmarkConfig(
            url=srv.base + "/",
            num_requests=requests,
            connections=connections,
            duration=None,
            json_output=str(path),
            **kw,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            run_http(config)
    return config


# ---------------------------------------------------------------------------
# #431: a good baseline survives a run that did not complete
# ---------------------------------------------------------------------------


def test_every_request_answered_500_keeps_the_file(failing, tmp_path, capsys):
    path = good_file(tmp_path)
    _, code = run_http(http_config(failing.base + "/", path))
    assert code == 1
    assert_kept(path, "every request failed", capsys.readouterr().err)


def test_users_mode_all_500_keeps_the_file(failing, tmp_path, capsys):
    path = good_file(tmp_path)
    stats, code = run_users(users_config(failing.base + "/", path))
    assert stats.total_requests > 0
    assert code == 1
    assert_kept(path, "every request failed", capsys.readouterr().err)


def test_scenario_all_500_keeps_the_file(failing, tmp_path, capsys):
    path = good_file(tmp_path)
    _, code = run_users(scenario_config(failing.base, path))
    assert code == 1
    assert_kept(path, "every request failed", capsys.readouterr().err)


def test_closed_port_keeps_the_file(tmp_path, capsys):
    path = good_file(tmp_path)
    _, code = run_http(http_config(closed_port_url(), path))
    assert code == 1
    assert_kept(path, "every request failed", capsys.readouterr().err)


def test_websocket_that_refuses_every_handshake_keeps_the_file(failing, tmp_path, capsys):
    """0 requests, 2 errors per socket: that is ``all_requests_failed`` (errors >= requests)."""
    path = good_file(tmp_path)
    stats, code = run_ws(ws_config(failing.ws + "/", path))
    assert stats.total_requests == 0
    assert stats.errors > 0
    assert all_requests_failed(stats) is True
    assert code == 1
    assert_kept(path, "every request failed", capsys.readouterr().err)


@posix_only
def test_sigint_keeps_the_file_and_exits_130(target, tmp_path):
    path = good_file(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "pywrkr", "-d", "20", "-c", "2", target.base + "/"]
        + ["--save-baseline", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        target.wait_for_request()
        proc.send_signal(signal.SIGINT)
        _, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 130, err
    assert_kept(path, "the run was interrupted", err)


def test_interrupt_in_process_keeps_the_file(target, tmp_path, capsys):
    path = good_file(tmp_path)

    async def go():
        interrupt = Interrupt()
        task = asyncio.create_task(
            run_benchmark(
                http_config(target.base + "/", path, duration=20, num_requests=None),
                install_signal_handlers=False,
                interrupt=interrupt,
            )
        )
        deadline = time.monotonic() + 20
        while not target.requests:
            assert time.monotonic() < deadline, "no request reached the server"
            await asyncio.sleep(0.02)
        interrupt.handle_signal()
        return await asyncio.wait_for(task, 30)

    _, code = asyncio.run(go())
    assert code == exit_codes.EXIT_INTERRUPTED
    assert_kept(path, "the run was interrupted", capsys.readouterr().err)


def test_failed_and_interrupted_runs_create_no_file(failing, tmp_path, capsys):
    path = tmp_path / "new.json"
    _, code = run_http(http_config(failing.base + "/", path))
    assert code == 1
    assert not path.exists()
    assert f"Baseline not saved to {path}: every request failed" in capsys.readouterr().err

    with Target() as ok:
        interrupt = Interrupt()
        interrupt.handle_signal()  # already interrupted before the first request
        config = http_config(ok.base + "/", path, duration=20, num_requests=None)
        _, code = asyncio.run(
            run_benchmark(config, install_signal_handlers=False, interrupt=interrupt)
        )
    assert code == exit_codes.EXIT_INTERRUPTED
    assert not path.exists()


def test_crashed_worker_keeps_the_file(target, tmp_path, capsys):
    path = good_file(tmp_path)
    with crash_first_request():
        stats, code = run_http(http_config(target.base + "/", path))
    assert stats.crashed_workers == 1
    assert code == 1
    assert_kept(path, "a worker crashed", capsys.readouterr().err)


def test_crashed_worker_hidden_behind_a_threshold_breach_keeps_the_file(target, tmp_path, capsys):
    path = good_file(tmp_path)
    with crash_first_request():
        stats, code = run_http(http_config(target.base + "/", path, thresholds=[BREACH]))
    assert stats.crashed_workers == 1
    assert code == exit_codes.EXIT_THRESHOLD
    assert_kept(path, "a worker crashed", capsys.readouterr().err)


def test_crashed_socket_keeps_the_file(target, tmp_path, capsys):
    path = good_file(tmp_path)
    with crash_first_socket():
        stats, code = run_ws(ws_config(target.ws + "/ws", path))
    assert stats.crashed_workers == 1
    assert code == 1
    assert_kept(path, "a worker crashed", capsys.readouterr().err)


def test_crashed_socket_behind_a_threshold_breach_keeps_the_file(target, tmp_path, capsys):
    path = good_file(tmp_path)
    config = ws_config(
        target.ws + "/ws",
        path,
        websocket=WebSocketConfig(messages=["ping"], message_interval=0.0, expect_reply=True),
        thresholds=[BREACH],
    )
    with crash_first_socket():
        stats, code = run_ws(config)
    assert stats.crashed_workers == 1
    assert code == exit_codes.EXIT_THRESHOLD
    assert_kept(path, "a worker crashed", capsys.readouterr().err)


def test_unwritable_csv_keeps_the_file(target, tmp_path, capsys):
    path = good_file(tmp_path)
    _, code = run_http(http_config(target.base + "/", path, csv_output=str(tmp_path)))
    assert code == 1
    assert_kept(path, "an output file could not be written", capsys.readouterr().err)


def test_unwritable_csv_keeps_the_file_in_websocket_mode(target, tmp_path, capsys):
    path = good_file(tmp_path)
    _, code = run_ws(ws_config(target.ws + "/ws", path, csv_output=str(tmp_path)))
    assert code == 1
    assert_kept(path, "an output file could not be written", capsys.readouterr().err)


def test_a_value_that_cannot_be_serialized_keeps_the_file(target, tmp_path, capsys):
    """NaN is refused before the file is opened; the old one stays and there is no traceback."""
    from pywrkr import reporting

    real = reporting.build_results_dict

    def nan_results(*args, **kwargs):
        data = real(*args, **kwargs)
        data["requests_per_sec"] = float("nan")
        return data

    path = good_file(tmp_path)
    with patch("pywrkr.reporting.build_results_dict", nan_results):
        _, code = run_http(http_config(target.base + "/", path))
    err = capsys.readouterr().err
    assert code == 1
    assert path.read_text() == GOOD
    assert "could not write baseline" in err
    assert "Traceback" not in err


def test_failed_run_reason_is_shared_with_url_file():
    crashed = WorkerStats(total_requests=5, crashed_workers=1)
    assert failed_run_reason(crashed) == "a worker crashed"
    assert failed_run_reason(WorkerStats(total_requests=5, errors=5)) == "every request failed"
    assert failed_run_reason(WorkerStats(total_requests=5, errors=1)) is None
    # a breached threshold (exit 2) hiding a crash is seen
    result = MultiUrlResult(url="http://x/", method="GET", stats=crashed, duration=1.0, exit_code=2)
    assert _save_skip_reason([result], False) is not None


# --- master -----------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _fake_worker(port: int, behaviour: str, requests: int = 10, errors: int = 0) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        await _recv_msg(reader)  # the config
        if behaviour == "drop":
            return
        stats = WorkerStats()
        stats.total_requests = requests
        stats.errors = errors
        msg = {"type": "result", "stats": _serialize_stats(stats), "duration": 1.0}
        if behaviour == "interrupted":
            msg["interrupted"] = True
        await _send_msg(writer, msg)
    finally:
        writer.close()


def run_master_with(config: BenchmarkConfig, workers: list[tuple]) -> tuple[WorkerStats, int]:
    """Run a master and one fake worker per ``(behaviour, requests, errors)`` entry."""

    async def go():
        port = free_port()
        ready = asyncio.Event()
        master = asyncio.create_task(
            run_master(config, "127.0.0.1", port, len(workers), ready=ready)
        )
        await asyncio.wait_for(ready.wait(), 10)
        nodes = [asyncio.create_task(_fake_worker(port, *w)) for w in workers]
        result = await asyncio.wait_for(master, 30)
        await asyncio.gather(*nodes, return_exceptions=True)
        return result

    result = asyncio.run(go())
    assert result is not None
    return result


def master_config(save: Path, **kw) -> BenchmarkConfig:
    return BenchmarkConfig(
        url="http://127.0.0.1:9/", duration=1, connections=2, save_baseline=str(save), **kw
    )


def test_master_every_request_failed_keeps_the_file(tmp_path, capsys):
    path = good_file(tmp_path)
    _, code = run_master_with(master_config(path), [("result", 4, 4)])
    assert code == 1
    assert_kept(path, "every request failed", capsys.readouterr().err)


def test_master_missing_worker_keeps_the_file(tmp_path, capsys):
    path = good_file(tmp_path)
    _, code = run_master_with(master_config(path), [("result", 10, 0), ("drop",)])
    assert code == 1
    assert_kept(path, "only 1 of 2 workers returned results", capsys.readouterr().err)


def test_master_allow_partial_saves(tmp_path):
    path = good_file(tmp_path)
    _, code = run_master_with(
        master_config(path, allow_partial=True), [("result", 10, 0), ("drop",)]
    )
    assert code == 0
    assert json.loads(path.read_text())["total_requests"] == 10


def test_master_interrupted_worker_keeps_the_file(tmp_path, capsys):
    path = good_file(tmp_path)
    _, code = run_master_with(master_config(path), [("result", 10, 0), ("interrupted", 10, 0)])
    assert code == exit_codes.EXIT_INTERRUPTED
    assert_kept(path, "the run was interrupted", capsys.readouterr().err)


def test_master_unwritable_output_keeps_the_file(tmp_path, capsys):
    path = good_file(tmp_path)
    config = master_config(path, json_output=str(tmp_path))
    _, code = run_master_with(config, [("result", 10, 0)])
    assert code == 1
    assert_kept(path, "an output file could not be written", capsys.readouterr().err)


def test_master_clean_run_saves(tmp_path):
    path = good_file(tmp_path)
    _, code = run_master_with(master_config(path), [("result", 10, 0)])
    assert code == 0
    assert json.loads(path.read_text())["total_requests"] == 10


# --- guards: these runs still save ----------------------------------------------------------


def test_clean_run_saves(target, tmp_path):
    path = good_file(tmp_path)
    _, code = run_http(http_config(target.base + "/", path))
    assert code == 0
    data = json.loads(path.read_text())
    assert data["total_requests"] == 8
    assert data["interrupted"] is False


def test_breached_threshold_still_saves(target, tmp_path):
    path = good_file(tmp_path)
    _, code = run_http(http_config(target.base + "/", path, thresholds=[BREACH]))
    assert code == exit_codes.EXIT_THRESHOLD
    assert json.loads(path.read_text())["total_requests"] == 8


def test_regression_still_saves(tmp_path):
    old = tmp_path / "old.json"
    make_run(old, delay=0.0)
    save = tmp_path / "new.json"
    with Target(delay=0.05) as slow:
        _, code = run_http(
            http_config(
                slow.base + "/",
                save,
                baseline=str(old),
                fail_on=[parse_fail_on("p95 > +10%")],
            )
        )
    assert code == exit_codes.EXIT_REGRESSION
    assert json.loads(save.read_text())["total_requests"] == 8


@posix_only
def test_save_baseline_to_dev_stdout_works(target):
    proc = cli("-n", "4", "-c", "2", target.base + "/", "--save-baseline", "/dev/stdout")
    assert proc.returncode == 0, proc.stderr
    assert '"total_requests": 4' in proc.stdout


# ---------------------------------------------------------------------------
# #432: a run is never compared with itself
# ---------------------------------------------------------------------------


def test_check_baseline_paths_compares_real_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    real = good_file(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(real)
    check_baseline_paths(None, "b.json")
    check_baseline_paths("a.json", "b.json")
    for baseline, save in (("b.json", "b.json"), ("./b.json", "b.json"), (str(link), "b.json")):
        with pytest.raises(ValueError, match="name the same file"):
            check_baseline_paths(baseline, save)


@pytest.mark.parametrize("spelling", ["same", "dot-slash", "symlink"])
def test_same_file_exits_64_before_any_request(target, tmp_path, spelling):
    path = good_file(tmp_path)
    (tmp_path / "link.json").symlink_to(path)
    baseline, save = {
        "same": (str(path), str(path)),
        "dot-slash": ("./b.json", "b.json"),
        "symlink": ("link.json", "b.json"),
    }[spelling]
    proc = cli(
        "-n", "5", target.base + "/", "--baseline", baseline, "--save-baseline", save, cwd=tmp_path
    )
    assert proc.returncode == 64, proc.stderr
    assert "name the same file" in proc.stderr
    assert target.requests == 0
    assert path.read_text() == GOOD


def test_same_file_that_does_not_exist_yet_exits_64(target, tmp_path):
    path = tmp_path / "new.json"
    proc = cli("-n", "5", target.base + "/", "--baseline", str(path), "--save-baseline", str(path))
    assert proc.returncode == 64, proc.stderr
    assert target.requests == 0
    assert not path.exists()


def test_same_file_on_a_master_exits_64_before_listening(target, tmp_path):
    path = good_file(tmp_path)
    proc = cli(
        "--master",
        "--bind",
        "127.0.0.1",
        "--port",
        str(free_port()),
        "--expect-workers",
        "1",
        target.base + "/",
        "--baseline",
        str(path),
        "--save-baseline",
        str(path),
    )
    assert proc.returncode == 64, proc.stderr
    assert target.requests == 0
    assert path.read_text() == GOOD


def test_malformed_file_at_the_save_path_is_rejected_when_a_glob_matches_it(target, tmp_path):
    bad = tmp_path / "runs" / "r.json"
    bad.parent.mkdir()
    bad.write_text("garbage")
    proc = cli(
        "-n",
        "3",
        target.base + "/",
        "--baseline",
        str(tmp_path / "runs" / "*.json"),
        "--save-baseline",
        str(bad),
    )
    assert proc.returncode == 64, proc.stderr
    assert target.requests == 0
    assert bad.read_text() == "garbage"


def p95_of(path: Path) -> float:
    return float(json.loads(path.read_text())["percentiles"]["p95"])


def test_glob_matching_the_save_path_averages_the_earlier_run(tmp_path):
    """The file at the save path holds an earlier run; this run never joins the average."""
    runs = tmp_path / "runs"
    runs.mkdir()
    a, b = runs / "a.json", runs / "b.json"
    make_run(a, delay=0.0)
    make_run(b, delay=0.02)
    expected = statistics.mean([p95_of(a), p95_of(b)])

    with Target(delay=0.1) as slow:
        config = http_config(
            slow.base + "/",
            a,  # the save path is one of the glob's files
            baseline=str(runs / "*.json"),
            fail_on=[parse_fail_on("p95 > +10%")],
            compare_format="json",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _, code = run_http(config)
    assert code == exit_codes.EXIT_REGRESSION
    text = buf.getvalue()
    payload, _ = json.JSONDecoder().raw_decode(text, text.index('{\n  "schema_version"'))
    assert payload["baseline_runs"] == 2
    p95 = next(m for m in payload["metrics"] if m["metric"] == "p95")
    assert p95["baseline"] == pytest.approx(expected, abs=1e-8)
    assert p95["current"] > 0.05
    assert p95_of(a) > 0.05  # ...and then the file was replaced by this run


def test_glob_matching_the_save_path_through_the_cli(tmp_path):
    """+500% fires against the earlier files alone; with this run in the average it would not."""
    runs = tmp_path / "runs"
    runs.mkdir()
    a, b = runs / "a.json", runs / "b.json"
    make_run(a, delay=0.0)
    make_run(b, delay=0.0)
    with Target(delay=0.1) as slow:
        proc = cli(
            "-n",
            "10",
            "-c",
            "2",
            slow.base + "/",
            "--baseline",
            str(runs / "*.json"),
            "--save-baseline",
            str(a),
            "--fail-on",
            "p95 > +500%",
        )
    assert proc.returncode == exit_codes.EXIT_REGRESSION, proc.stderr
    assert "mean of 2 runs" in proc.stdout
    assert p95_of(a) > 0.05


def test_first_rolling_run_exits_1_and_still_saves(target, tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    first, second = runs / "1.json", runs / "2.json"
    glob = str(runs / "*.json")
    proc = cli("-n", "5", target.base + "/", "--baseline", glob, "--save-baseline", str(first))
    assert proc.returncode == exit_codes.EXIT_FAILED, proc.stderr
    assert "matched no files" in proc.stderr
    assert json.loads(first.read_text())["total_requests"] == 5

    proc = cli("-n", "5", target.base + "/", "--baseline", glob, "--save-baseline", str(second))
    assert proc.returncode == 0, proc.stderr
    assert "mean of" not in proc.stdout  # one earlier file
    assert second.exists()


def test_library_run_with_one_file_for_both_compares_with_the_old_content(tmp_path):
    """Library callers skip the CLI check; the baseline is still read before the save."""
    path = tmp_path / "b.json"
    make_run(path, delay=0.0)
    old_p95 = p95_of(path)
    with Target(delay=0.1) as slow:
        config = http_config(
            slow.base + "/",
            path,
            baseline=str(path),
            fail_on=[parse_fail_on("p95 > +10%")],
            _quiet=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            _, code = run_http(config)
    assert code == exit_codes.EXIT_REGRESSION
    assert old_p95 < 0.05 < p95_of(path)


def test_regression_with_an_unwritable_save_is_3(tmp_path, capsys):
    old = tmp_path / "old.json"
    make_run(old, delay=0.0)
    save = tmp_path / "no-such-dir" / "new.json"
    with Target(delay=0.1) as slow:
        config = http_config(
            slow.base + "/", save, baseline=str(old), fail_on=[parse_fail_on("p95 > +10%")]
        )
        with contextlib.redirect_stdout(io.StringIO()) as out:
            _, code = run_http(config)
    assert code == exit_codes.EXIT_REGRESSION
    assert "could not write baseline" in capsys.readouterr().err
    assert "p95" in out.getvalue()  # the comparison was shown


def test_gate_compares_before_it_writes(tmp_path):
    """The same check at the gate itself, with the file the run is about to replace."""
    path = tmp_path / "b.json"
    make_run(path, delay=0.0)
    stats = WorkerStats()
    stats.total_requests = 10
    stats.latencies = [0.5] * 10
    config = BenchmarkConfig(
        url="http://x/",
        baseline=str(path),
        save_baseline=str(path),
        fail_on=[parse_fail_on("p95 > +10%")],
    )
    with contextlib.redirect_stdout(io.StringIO()):
        code = run_baseline_gate(stats, 1.0, 1, config, None)
    assert code == exit_codes.EXIT_REGRESSION


def test_missing_baseline_still_saves(target, tmp_path):
    save = tmp_path / "new.json"
    _, code = run_http(http_config(target.base + "/", save, baseline=str(tmp_path / "gone.json")))
    assert code == exit_codes.EXIT_FAILED
    assert save.exists()
