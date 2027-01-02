"""Per-endpoint baselines for --url-file runs (#425)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from aiohttp import web

from pywrkr.compare import (
    SCHEMA_VERSION,
    ComparisonReport,
    ResultsError,
    load_results,
    parse_fail_on,
)
from pywrkr.config import BenchmarkConfig, WorkerStats, loggable_url
from pywrkr.multi_baseline import (
    check_multi_url_baseline,
    compare_multi_results,
    endpoint_key,
    load_multi_baseline,
    render_multi_report,
    save_multi_url_baseline,
)
from pywrkr.multi_url import MultiUrlResult, UrlEntry, run_multi_url
from pywrkr.reporting import OutputWriteError, build_multi_url_json, parse_threshold
from pywrkr.run_lifecycle import finish_run
from tests.helpers import cli, finish_cli, spawn_cli

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

#: A pass that does not depend on latency: nothing fails, so the error rate stays 0.
RULE = "error_rate > +1%"
#: Used with skew_p95: the saved baseline is edited, so the verdict never depends on timing.
REGRESS_RULE = "p95 > +10%"
HUGE_P95 = 1000.0
TINY_P95 = 1e-9


def skew_p95(path: Path, p95_by_path: dict[str, float]) -> None:
    """Rewrite the saved p95 of the endpoints whose URL path is a key of *p95_by_path*."""
    doc = json.loads(path.read_text())
    for endpoint in doc["endpoints"]:
        for suffix, value in p95_by_path.items():
            if endpoint["url"].endswith(suffix):
                endpoint["percentiles"]["p95"] = value
    path.write_text(json.dumps(doc))


class Target:
    """An aiohttp server on a free port with a delay per path; counts hits per path."""

    def __init__(self) -> None:
        self.hits: Counter[str] = Counter()
        self.port = 0  # bound on port 0; the real port is read back in _serve
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def total_hits(self) -> int:
        return sum(self.hits.values())

    async def _handle(self, request: web.Request) -> web.Response:
        self.hits[request.path] += 1
        await asyncio.sleep(0.002)
        if request.path.startswith("/fail"):
            return web.Response(status=500, text="no")
        return web.Response(text="ok")

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            app = web.Application()
            app.router.add_get("/{tail:.*}", self._handle)
            runner = web.AppRunner(app)
            try:
                self._loop.run_until_complete(runner.setup())
                site = web.TCPSite(runner, "127.0.0.1", 0)
                self._loop.run_until_complete(site.start())
                self.port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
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


@pytest.fixture
def target() -> Iterator[Target]:
    with Target() as t:
        yield t


def urls_file(tmp_path: Path, lines: list[str], name: str = "urls.txt") -> str:
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def run_multi(urls: str, *extra: str) -> subprocess.CompletedProcess:
    return cli("--url-file", urls, "-n", "20", "-c", "2", *extra)


@pytest.fixture
def saved(target: Target, tmp_path: Path) -> tuple[Path, list[str]]:
    """A baseline saved from three endpoints, and the URL-file lines that made it."""
    lines = [f"{target.base}/a", f"{target.base}/b", f"{target.base}/c"]
    base = tmp_path / "base.json"
    proc = run_multi(urls_file(tmp_path, lines), "--save-baseline", str(base))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return base, lines


# --- saving ---------------------------------------------------------------------------


def test_save_writes_every_endpoint_in_json_shape(target: Target, tmp_path: Path) -> None:
    lines = [f"{target.base}/a", f"POST {target.base}/b"]
    base, out = tmp_path / "base.json", tmp_path / "out.json"
    proc = run_multi(urls_file(tmp_path, lines), "--save-baseline", str(base), "--json", str(out))
    # POST to a GET-only route is a 405: the endpoint failed, so nothing is saved.
    assert proc.returncode == 1
    assert not base.exists()

    lines = [f"{target.base}/a", f"{target.base}/b"]
    proc = run_multi(urls_file(tmp_path, lines), "--save-baseline", str(base), "--json", str(out))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    saved_doc = json.loads(base.read_text())
    assert saved_doc["schema_version"] == SCHEMA_VERSION
    assert saved_doc["mode"] == "multi_url"
    assert [e["url"] for e in saved_doc["endpoints"]] == [f"{target.base}/a", f"{target.base}/b"]
    assert saved_doc == json.loads(out.read_text())
    assert f"Baseline written to: {base}" in proc.stdout
    assert load_multi_baseline(str(base))["endpoint_count"] == 2


# --- gating ---------------------------------------------------------------------------


def test_clean_rerun_passes_every_endpoint(target: Target, tmp_path: Path, saved) -> None:
    base, lines = saved
    proc = run_multi(urls_file(tmp_path, lines), "--baseline", str(base), "--fail-on", RULE)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.count("BASELINE COMPARISON: #") == 3
    assert "all 3 compared endpoints passed the gate" in proc.stdout


def test_regression_in_one_of_two_exits_3_and_names_it(target: Target, tmp_path: Path) -> None:
    lines = [f"{target.base}/a", f"{target.base}/b"]
    urls = urls_file(tmp_path, lines)
    base, out = tmp_path / "base.json", tmp_path / "out.json"
    assert run_multi(urls, "--save-baseline", str(base)).returncode == 0

    skew_p95(base, {"/a": HUGE_P95, "/b": TINY_P95})
    proc = run_multi(urls, "--baseline", str(base), "--fail-on", REGRESS_RULE, "--json", str(out))
    assert proc.returncode == 3, proc.stdout + proc.stderr
    closing_line = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("BASELINE:")]
    assert len(closing_line) == 1
    assert f"1 of 2 compared endpoints failed the gate (#2 GET {target.base}/b)" in closing_line[0]
    assert "/a)" not in closing_line[0]
    data = json.loads(out.read_text())
    assert [e["exit_code"] for e in data["endpoints"]] == [0, 3]
    assert data["exit_code"] == 3


def test_reordering_url_file_keeps_verdicts(target: Target, tmp_path: Path) -> None:
    lines = [f"{target.base}/a", f"{target.base}/b"]
    base = tmp_path / "base.json"
    assert run_multi(urls_file(tmp_path, lines), "--save-baseline", str(base)).returncode == 0

    skew_p95(base, {"/a": HUGE_P95, "/b": TINY_P95})
    reordered = urls_file(tmp_path, list(reversed(lines)), "reordered.txt")
    proc = run_multi(reordered, "--baseline", str(base), "--fail-on", REGRESS_RULE)
    assert proc.returncode == 3, proc.stdout + proc.stderr
    # /b now runs first, and it is /b that is reported.
    assert f"1 of 2 compared endpoints failed the gate (#1 GET {target.base}/b)" in proc.stdout


def _endpoint_set(target: Target) -> tuple[list[str], list[str]]:
    old = [f"{target.base}/a", f"{target.base}/b"]
    new = [f"{target.base}/a", f"{target.base}/c"]  # /b removed, /c added
    return old, new


@pytest.mark.parametrize("fmt", ["table", "markdown", "json"])
def test_added_and_removed_are_reported_exit_0(target: Target, tmp_path: Path, fmt: str) -> None:
    old, new = _endpoint_set(target)
    base = tmp_path / "base.json"
    assert run_multi(urls_file(tmp_path, old), "--save-baseline", str(base)).returncode == 0
    proc = run_multi(
        urls_file(tmp_path, new, "new.txt"),
        "--baseline",
        str(base),
        "--fail-on",
        RULE,
        "--compare-format",
        fmt,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # Easy to see in every format, and also on stderr whatever the stdout format.
    assert f"{target.base}/c" in proc.stdout and f"{target.base}/b" in proc.stdout
    if fmt != "json":
        assert "NEW" in proc.stdout and "REMOVED" in proc.stdout
    else:
        start = proc.stdout.index('{\n  "schema_version"', proc.stdout.index("MULTI-URL"))
        doc = json.JSONDecoder().raw_decode(proc.stdout[start:])[0]
        assert [e["url"] for e in doc["new_endpoints"]] == [f"{target.base}/c"]
        assert [e["url"] for e in doc["removed_endpoints"]] == [f"{target.base}/b"]
    assert "WARNING: 2 endpoint(s) not gated" in proc.stderr
    assert "--strict-config" in proc.stderr
    if fmt == "markdown":
        assert f"- **NEW** (no baseline, not gated): `GET {target.base}/c`" in proc.stdout
        assert f"- **REMOVED** (in the baseline only): `GET {target.base}/b`" in proc.stdout
    elif fmt == "table":
        assert f"  NEW (no baseline, not gated): GET {target.base}/c" in proc.stdout
        assert f"  REMOVED (in the baseline only): GET {target.base}/b" in proc.stdout


@pytest.mark.parametrize("which", ["added", "removed"])
def test_added_or_removed_with_strict_config_exits_1(
    target: Target, tmp_path: Path, which: str
) -> None:
    old = [f"{target.base}/a", f"{target.base}/b"]
    new = old + [f"{target.base}/c"] if which == "added" else old[:1]
    base = tmp_path / "base.json"
    assert run_multi(urls_file(tmp_path, old), "--save-baseline", str(base)).returncode == 0
    proc = run_multi(
        urls_file(tmp_path, new, "new.txt"),
        "--baseline",
        str(base),
        "--fail-on",
        RULE,
        "--strict-config",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "ERROR: --strict-config is set and the endpoints differ" in proc.stderr


def test_no_matching_endpoint_with_fail_on_exits_3(target: Target, tmp_path: Path, saved) -> None:
    base, _ = saved
    other = urls_file(tmp_path, [f"{target.base}/x", f"{target.base}/y"], "other.txt")
    proc = run_multi(other, "--baseline", str(base), "--fail-on", RULE)
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "no endpoint matched the baseline; the --fail-on rules were not evaluated" in proc.stdout
    assert "WARNING: no endpoint matched the baseline" in proc.stderr
    assert "unaffected" not in proc.stderr
    # Without rules nothing is evaluated and nothing fails.
    assert run_multi(other, "--baseline", str(base)).returncode == 0
    # --strict-config fails on the unmatched endpoints themselves.
    strict = run_multi(other, "--baseline", str(base), "--fail-on", RULE, "--strict-config")
    assert strict.returncode == 1


def test_config_mismatch_warns_and_strict_exits_1(target: Target, tmp_path: Path, saved) -> None:
    base, lines = saved
    urls = urls_file(tmp_path, lines)
    # -c 3 instead of the baseline's -c 2.
    warn = cli("--url-file", urls, "-n", "20", "-c", "3", "--baseline", str(base))
    assert warn.returncode == 0, warn.stdout + warn.stderr
    assert "WARNING: config differs -- connections" in warn.stdout
    strict = cli(
        "--url-file", urls, "-n", "20", "-c", "3", "--baseline", str(base), "--strict-config"
    )
    assert strict.returncode == 1, strict.stdout + strict.stderr
    assert "ERROR: --strict-config is set and the run configurations differ" in strict.stderr


def test_rotated_token_matches_and_never_leaks(target: Target, tmp_path: Path) -> None:
    secret1, secret2 = "SECRETONE12345", "SECRETTWO67890"
    first = urls_file(tmp_path, [f"{target.base}/a?token={secret1}&page=1"], "u1.txt")
    second = urls_file(tmp_path, [f"{target.base}/a?token={secret2}&page=9"], "u2.txt")
    base = tmp_path / "base.json"
    out = tmp_path / "out.json"
    p1 = run_multi(first, "--save-baseline", str(base))
    p2 = run_multi(second, "--baseline", str(base), "--fail-on", RULE, "--json", str(out))
    assert p1.returncode == 0 and p2.returncode == 0, p2.stdout + p2.stderr
    assert "BASELINE COMPARISON: #1 GET" in p2.stdout
    assert "NEW" not in p2.stdout and "REMOVED" not in p2.stdout
    for text in (p1.stdout, p1.stderr, p2.stdout, p2.stderr, base.read_text(), out.read_text()):
        assert secret1 not in text and secret2 not in text
    assert "token=<redacted>" in base.read_text()


@pytest.mark.parametrize(
    "url",
    [
        "http://user:pw@host:81/a?id=1&k=2#frag",
        "http://host/a;sid=SECRET/b;x=1",
        "http://host/a?" + "&".join(f"p{i}=v{i}" for i in range(40)),
        "http://[::1",
        "/relative?token=SECRET",
        "http://host/a?SECRET",
    ],
)
def test_endpoint_key_is_idempotent(url: str) -> None:
    key = endpoint_key("get", url)
    method, shown = key.split(" ", 1)
    assert method == "GET"
    assert endpoint_key(method, shown) == key
    assert "SECRET" not in key and "pw@" not in key and "frag" not in key


def test_endpoint_key_collapses_what_redaction_hides() -> None:
    assert endpoint_key("GET", "http://h/a?id=1") == endpoint_key("get", "http://h/a?id=2")
    assert endpoint_key("GET", "http://h/a") != endpoint_key("POST", "http://h/a")
    assert endpoint_key("GET", "http://h/a?id=1") == "GET http://h/a?id=<redacted>"
    assert endpoint_key("GET", "http://h/a") == f"GET {loggable_url('http://h/a')}"


# --- usage errors ---------------------------------------------------------------------


def _bad_json(path: Path, text: str) -> str:
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_usage_errors_exit_64_and_send_nothing(target: Target, tmp_path: Path, saved) -> None:
    base, lines = saved
    target.hits.clear()
    good = urls_file(tmp_path, lines)
    exact = urls_file(tmp_path, [lines[0], lines[0]], "exact.txt")
    redacted = urls_file(tmp_path, [lines[0] + "?id=1", lines[0] + "?id=2"], "redacted.txt")
    single = tmp_path / "single.json"
    # A single-run result (what a plain run saves) is no baseline for a --url-file run.
    assert cli(lines[0], "-n", "3", "--save-baseline", str(single)).returncode == 0
    target.hits.clear()
    dup = json.loads(base.read_text())
    dup["endpoints"].append(dict(dup["endpoints"][0], index=4))
    dup_file = _bad_json(tmp_path / "dup.json", json.dumps(dup))
    newer = json.loads(base.read_text())
    newer["endpoints"][0]["schema_version"] = SCHEMA_VERSION + 1
    newer_file = _bad_json(tmp_path / "newer.json", json.dumps(newer))

    cases = {
        "exact duplicate (save)": (exact, ["--save-baseline", str(tmp_path / "x.json")]),
        "exact duplicate (baseline)": (exact, ["--baseline", str(base)]),
        "redaction duplicate": (redacted, ["--baseline", str(base)]),
        "glob": (good, ["--baseline", str(tmp_path / "*.json")]),
        "same file": (good, ["--baseline", str(base), "--save-baseline", str(base)]),
        "single-run baseline": (good, ["--baseline", str(single)]),
        "duplicate keys in the file": (good, ["--baseline", dup_file]),
        "newer schema": (good, ["--baseline", newer_file]),
        "not json": (good, ["--baseline", _bad_json(tmp_path / "bad.json", "garbage")]),
    }
    for name, (urls, extra) in cases.items():
        before = base.read_bytes()
        proc = run_multi(urls, *extra)
        assert proc.returncode == 64, f"{name}: {proc.stdout}{proc.stderr}"
        assert target.total_hits == 0, f"{name} sent a request"
        assert base.read_bytes() == before
        assert not (tmp_path / "x.json").exists()
    exact_err = run_multi(exact, "--baseline", str(base)).stderr
    assert "entries 1 and 2 are both 'GET " in exact_err
    redacted_err = run_multi(redacted, "--baseline", str(base)).stderr
    assert "?id=<redacted>" in redacted_err and "query values are redacted" in redacted_err
    assert "single-run result" in run_multi(good, "--baseline", str(single)).stderr
    assert "is a glob" in run_multi(good, "--baseline", str(tmp_path / "*.json")).stderr


def test_duplicate_urls_still_run_without_baseline_flags(target: Target, tmp_path: Path) -> None:
    exact = urls_file(tmp_path, [f"{target.base}/a", f"{target.base}/a"])
    assert run_multi(exact).returncode == 0
    assert target.hits["/a"] == 40


def test_single_run_refuses_a_url_file_baseline_and_says_how_to_use_it(
    target: Target, tmp_path: Path, saved
) -> None:
    base, _ = saved
    proc = cli(f"{target.base}/a", "-n", "3", "--baseline", str(base))
    assert proc.returncode == 64
    assert "or use it as --baseline of a --url-file run" in proc.stderr
    with pytest.raises(ResultsError, match="--baseline of a --url-file run"):
        load_results(str(base))


def test_missing_baseline_exits_1_and_still_saves(target: Target, tmp_path: Path) -> None:
    urls = urls_file(tmp_path, [f"{target.base}/a"])
    missing, new = tmp_path / "missing.json", tmp_path / "new.json"
    proc = run_multi(urls, "--baseline", str(missing), "--save-baseline", str(new))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "Results file not found" in proc.stderr
    assert load_multi_baseline(str(new))["endpoint_count"] == 1


def test_per_endpoint_config_carries_no_baseline_options(tmp_path: Path) -> None:
    """The single-run gate must not run per endpoint (#412)."""
    seen: list[BenchmarkConfig] = []

    async def fake_benchmark(config, interrupt=None, on_complete=None):
        seen.append(config)
        stats = WorkerStats()
        stats.total_requests = 1
        return stats, 0

    config = BenchmarkConfig(
        url="http://127.0.0.1:9/",
        baseline=str(tmp_path / "nope.json"),
        save_baseline=str(tmp_path / "save.json"),
        fail_on=[parse_fail_on(RULE)],
        strict_config=True,
        duration=1.0,
        _quiet=True,
    )
    entries = [UrlEntry("http://127.0.0.1:9/a"), UrlEntry("http://127.0.0.1:9/b")]
    quiet = patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO())
    with patch("pywrkr.multi_url.run_benchmark", fake_benchmark), quiet[0], quiet[1]:
        asyncio.run(run_multi_url(entries, config))
    assert len(seen) == 2
    for per_endpoint in seen:
        assert per_endpoint.baseline is None
        assert per_endpoint.save_baseline is None
        assert per_endpoint.fail_on == []
        assert per_endpoint.strict_config is False
    # The base config is untouched.
    assert config.baseline and config.save_baseline and config.fail_on and config.strict_config


# --- a run that did not complete never replaces a baseline ----------------------------


@posix_only
def test_interrupted_run_keeps_old_baseline(target: Target, tmp_path: Path, saved) -> None:
    base, lines = saved
    before = base.read_bytes()
    target.hits.clear()
    urls = urls_file(tmp_path, lines)
    copy = base.with_name("base-copy.json")
    copy.write_bytes(before)  # a second existing file the run would save to
    files = ("--baseline", str(base), "--save-baseline", str(copy))
    proc = spawn_cli("--url-file", urls, "-c", "2", "-d", "2", *files)
    deadline = time.monotonic() + 20
    while not target.hits["/b"]:
        assert time.monotonic() < deadline, "no request reached /b"
        time.sleep(0.02)
    time.sleep(0.3)
    proc.send_signal(signal.SIGTERM)
    out, err = finish_cli(proc)
    assert proc.returncode == 130, err
    assert base.read_bytes() == before
    assert copy.read_bytes() == before
    assert f"Baseline not saved to {copy}: the run was interrupted" in err
    assert f"NOT RUN (interrupted): GET {target.base}/c" in out
    assert "(interrupted, partial)" in out
    assert target.hits["/c"] == 0


def test_failed_endpoint_keeps_old_baseline(target: Target, tmp_path: Path, saved) -> None:
    base, lines = saved
    before = base.read_bytes()
    urls = urls_file(tmp_path, [lines[0], f"{target.base}/fail"], "failing.txt")
    proc = run_multi(urls, "--baseline", str(base), "--save-baseline", str(base) + ".new")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "Baseline not saved to" in proc.stderr and "endpoint #2 failed" in proc.stderr
    assert not Path(str(base) + ".new").exists()
    # The same flags with a file in place: it stays byte-identical.
    existing = tmp_path / "existing.json"
    existing.write_bytes(before)
    proc = run_multi(urls, "--save-baseline", str(existing))
    assert proc.returncode == 1
    assert existing.read_bytes() == before


@pytest.mark.parametrize("second_path", ["/b", "/fail"])
def test_threshold_exit_alone_does_not_decide_baseline_save(
    target: Target, tmp_path: Path, second_path: str
) -> None:
    """Both runs exit 2. Only the one with a fully failed endpoint skips the save."""
    urls = urls_file(tmp_path, [f"{target.base}/a", f"{target.base}{second_path}"])
    candidate = tmp_path / "candidate.json"
    proc = run_multi(urls, "--th", "total_requests > 20", "--save-baseline", str(candidate))
    assert proc.returncode == 2, proc.stdout + proc.stderr
    if second_path == "/fail":
        assert not candidate.exists()
        assert "endpoint #2 failed" in proc.stderr
    else:
        doc = load_multi_baseline(str(candidate))
        assert [e["exit_code"] for e in doc["endpoints"]] == [2, 2]
        assert doc["total_errors"] == 0


def test_a_regressed_run_is_still_saved(target: Target, tmp_path: Path, saved) -> None:
    base, lines = saved
    skew_p95(base, {"/a": HUGE_P95, "/b": TINY_P95, "/c": HUGE_P95})
    new = tmp_path / "regressed.json"
    proc = run_multi(
        urls_file(tmp_path, lines),
        "--baseline",
        str(base),
        "--fail-on",
        REGRESS_RULE,
        "--save-baseline",
        str(new),
    )
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert load_multi_baseline(str(new))["endpoint_count"] == 3


def _result(url: str, requests: int = 10, errors: int = 0, exit_code: int = 0) -> MultiUrlResult:
    stats = WorkerStats()
    stats.total_requests = requests
    stats.errors = errors
    stats.latencies = [0.01] * requests
    stats.total_bytes = requests
    return MultiUrlResult(
        url=url, method="GET", stats=stats, duration=1.0, exit_code=exit_code, measured_duration=1.0
    )


@pytest.mark.parametrize("floor", [90, None], ids=["floor-miss", "advisory-shortfall"])
def test_combined_baseline_checks_rate_floor_despite_threshold_breach(floor, tmp_path, capsys):
    entries = [UrlEntry("http://h/a"), UrlEntry("http://h/b")]
    baseline, report = tmp_path / "baseline.json", tmp_path / "report.json"
    baseline.write_bytes(b"prior baseline")
    config = BenchmarkConfig(
        url=entries[0].url,
        duration=None,
        num_requests=10,
        rate=100,
        fail_on_rate=floor,
        thresholds=[parse_threshold("p95 < 0ms")],
        save_baseline=str(baseline),
        json_output=str(report),
    )

    async def run_fixture(config, *, interrupt, on_complete):
        stats = _result(config.url).stats
        stats.rate_span = 0.1 if config.url == entries[0].url else 1.0
        code = await finish_run(
            stats,
            1.2,
            config.connections,
            config,
            start_time=0.0,
            started_at=None,
            interrupted=interrupt.interrupted.is_set(),
        )
        on_complete(stats, 1.2, config.connections)
        return stats, code

    with patch("pywrkr.multi_url.run_benchmark", run_fixture):
        results = asyncio.run(run_multi_url(entries, config))

    assert [result.exit_code for result in results] == [2, 2]
    document = json.loads(report.read_text())
    assert document["exit_code"] == 2
    rates = [endpoint["rate_verdict"] for endpoint in document["endpoints"]]
    assert [rate["passed"] for rate in rates] == [True, False]
    assert [rate["floor_failed"] for rate in rates] == [False, floor is not None]
    if floor is None:
        assert json.loads(baseline.read_text()) == document
    else:
        assert baseline.read_bytes() == b"prior baseline"
        err = capsys.readouterr().err
        assert f"Baseline not saved to {baseline}:" in err and "endpoint #2" in err


def test_unwritable_baseline_exits_1(tmp_path: Path) -> None:
    results = [_result("http://h/a")]
    config = BenchmarkConfig(url="http://h/", save_baseline=str(tmp_path), duration=1.0)
    err = io.StringIO()
    with patch("sys.stdout", io.StringIO()), patch("sys.stderr", err):
        save_multi_url_baseline(results, config, interrupted=False, skip_reason=None)
    assert results[0].exit_code == 1
    assert "could not write baseline" in err.getvalue()


def test_non_finite_number_leaves_existing_baseline_identical(tmp_path: Path) -> None:
    path = tmp_path / "base.json"
    path.write_text('{"keep": "me"}')
    before = path.read_bytes()
    results = [_result("http://h/a")]
    config = BenchmarkConfig(url="http://h/", save_baseline=str(path), duration=1.0)
    err = io.StringIO()
    broken = patch("pywrkr.multi_baseline.build_multi_url_json", return_value={"x": float("nan")})
    with broken, patch("sys.stdout", io.StringIO()), patch("sys.stderr", err):
        save_multi_url_baseline(results, config, interrupted=False, skip_reason=None)
    assert path.read_bytes() == before
    assert results[0].exit_code == 1
    assert "could not write baseline" in err.getvalue()


def _gate_save(path: str, results=None) -> tuple[list[MultiUrlResult], str]:
    results = results or [_result("http://h/a")]
    config = BenchmarkConfig(url="http://h/", save_baseline=path, duration=1.0)
    out = io.StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", io.StringIO()):
        save_multi_url_baseline(results, config, interrupted=False, skip_reason=None)
    return results, out.getvalue()


@posix_only
def test_save_follows_a_symlink_and_keeps_it_a_link(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text("old")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    results, _ = _gate_save(str(link))
    assert results[0].exit_code == 0
    assert link.is_symlink() and os.readlink(link) == str(real)
    assert load_multi_baseline(str(real))["endpoint_count"] == 1


@posix_only
@pytest.mark.parametrize("device", ["/dev/null", "/dev/stdout"])
def test_save_to_a_device_works(device: str) -> None:
    results, _ = _gate_save(device)
    assert results[0].exit_code == 0


@posix_only
def test_save_to_a_device_works_through_the_cli(target: Target, tmp_path: Path) -> None:
    urls = urls_file(tmp_path, [f"{target.base}/a"])
    assert run_multi(urls, "--save-baseline", "/dev/null").returncode == 0
    assert run_multi(urls, "--save-baseline", "/dev/stdout").returncode == 0


def test_saved_file_mode_follows_umask_like_other_outputs(tmp_path: Path) -> None:
    path = tmp_path / "base.json"
    results = [_result("http://h/a")]
    config = BenchmarkConfig(url="http://h/", save_baseline=str(path), duration=1.0)
    with patch("sys.stdout", io.StringIO()):
        save_multi_url_baseline(results, config, interrupted=False, skip_reason=None)
    umask = os.umask(0)
    os.umask(umask)
    assert path.stat().st_mode & 0o777 == 0o666 & ~umask


# --- rendering and comparison -----------------------------------------------------------


def _docs(tmp_path: Path) -> tuple[dict, dict, list[str]]:
    base_results = [_result("http://h/a"), _result("http://h/b"), _result("http://h/d")]
    cur_results = [_result("http://h/a"), _result("http://h/b"), _result("http://h/c")]
    config = BenchmarkConfig(url="http://h/", duration=1.0)
    base = build_multi_url_json(base_results, config=config)
    cur = build_multi_url_json(cur_results, config=config)
    keys = [endpoint_key("GET", f"http://h/{p}") for p in "abc"]
    return base, cur, keys


def test_compare_multi_results_classifies_endpoints(tmp_path: Path) -> None:
    base, cur, keys = _docs(tmp_path)
    keys.append(endpoint_key("GET", "http://h/e"))  # a fourth entry that did not run
    comparison = compare_multi_results(base, cur, keys, [parse_fail_on(RULE)], ["b.json"])
    assert [c.index for c in comparison.endpoints] == [1, 2]
    assert comparison.new == [(3, "GET http://h/c")]
    assert comparison.removed == ["GET http://h/d"]
    assert comparison.not_run == [(4, "GET http://h/e")]
    assert comparison.exit_code == 0
    assert all(isinstance(c.report, ComparisonReport) for c in comparison.endpoints)


def test_render_formats(tmp_path: Path) -> None:
    base, cur, keys = _docs(tmp_path)
    comparison = compare_multi_results(base, cur, keys, [parse_fail_on(RULE)], ["b.json"])

    out = io.StringIO()
    render_multi_report(comparison, "json", out)
    doc = json.loads(out.getvalue())
    assert doc["mode"] == "multi_url"
    assert doc["schema_version"] == SCHEMA_VERSION
    assert doc["regressed"] is False and doc["exit_code"] == 0
    assert doc["baseline_sources"] == ["b.json"]
    assert [(e["index"], e["method"], e["url"]) for e in doc["endpoints"]] == [
        (1, "GET", "http://h/a"),
        (2, "GET", "http://h/b"),
    ]
    assert doc["endpoints"][0]["rules"][0]["status"] == "pass"
    assert doc["new_endpoints"] == [{"index": 3, "method": "GET", "url": "http://h/c"}]
    assert doc["removed_endpoints"] == [{"method": "GET", "url": "http://h/d"}]
    assert doc["not_run_endpoints"] == []

    out = io.StringIO()
    render_multi_report(comparison, "markdown", out)
    text = out.getvalue()
    assert "### pywrkr baseline comparison: `#1 GET http://h/a`" in text
    assert "- **NEW** (no baseline, not gated): `GET http://h/c`" in text
    assert "- **REMOVED** (in the baseline only): `GET http://h/d`" in text
    assert "- **BASELINE:** all 2 compared endpoints passed the gate" in text

    out = io.StringIO()
    render_multi_report(comparison, "table", out)
    text = out.getvalue()
    assert "BASELINE COMPARISON: #2 GET http://h/b" in text
    assert "  NEW (no baseline, not gated): GET http://h/c" in text
    assert "  BASELINE: all 2 compared endpoints passed the gate" in text


def test_label_is_optional_and_output_unchanged() -> None:
    from pywrkr.compare import render_report

    report = ComparisonReport()
    for fmt in ("table", "markdown", "json"):
        plain = io.StringIO()
        render_report(report, fmt, plain)
        assert "http" not in plain.getvalue()
    table = io.StringIO()
    render_report(report, "table", table)
    assert "  BASELINE COMPARISON\n" in table.getvalue()
    md = io.StringIO()
    render_report(report, "markdown", md)
    assert md.getvalue().startswith("### pywrkr baseline comparison\n")
    labelled = ComparisonReport(label="#1 GET http://h/a")
    out = io.StringIO()
    render_report(labelled, "json", out)
    assert "label" not in json.loads(out.getvalue())


def test_check_multi_url_baseline_is_a_noop_without_flags() -> None:
    entries = [UrlEntry("http://h/a"), UrlEntry("http://h/a")]
    check_multi_url_baseline(entries, None, None)
    with pytest.raises(ValueError, match="entries 1 and 2"):
        check_multi_url_baseline(entries, None, "out.json")


def test_load_multi_baseline_rejects_malformed_endpoints(tmp_path: Path) -> None:
    path = tmp_path / "b.json"
    path.write_text(json.dumps({"mode": "multi_url", "endpoints": [{"url": "http://h/"}]}))
    with pytest.raises(ResultsError, match="endpoint #1"):
        load_multi_baseline(str(path))
    path.write_text(json.dumps({"mode": "multi_url", "endpoints": []}))
    with pytest.raises(ResultsError, match="at least one endpoint"):
        load_multi_baseline(str(path))


def test_same_file_message_does_not_claim_the_run_is_compared_with_itself() -> None:
    with pytest.raises(ValueError, match="would overwrite the baseline it is compared with"):
        check_multi_url_baseline([UrlEntry("http://h/a")], "b.json", "b.json")


@pytest.mark.parametrize(
    "mutation, message",
    [
        (lambda e: e.update(method="GE\x1b[31mT"), "unknown HTTP method"),
        (lambda e: e.update(method=""), "unknown HTTP method"),
        (lambda e: e.update(step_stats=[1]), "malformed"),
        (lambda e: e.update(step_stats={"a": 1}), "malformed"),
        (lambda e: e.update(baseline_runs="three"), "malformed"),
        (lambda e: e.update(baseline_runs=True), "malformed"),
        (lambda e: e.update(baseline_runs=float("nan")), "malformed"),
        (lambda e: e.update(baseline_runs=0), "malformed"),
    ],
    ids=[
        "escape-in-method",
        "empty-method",
        "step-stats-list",
        "step-stats-block-not-object",
        "runs-string",
        "runs-bool",
        "runs-nan",
        "runs-zero",
    ],
)
def test_load_multi_baseline_rejects_hand_edited_values(tmp_path: Path, mutation, message) -> None:
    config = BenchmarkConfig(url="http://h/", duration=1.0)
    doc = build_multi_url_json([_result("http://h/a")], config=config)
    mutation(doc["endpoints"][0])
    path = tmp_path / "b.json"
    path.write_text(json.dumps(doc))
    with pytest.raises(ResultsError, match=message) as exc:
        load_multi_baseline(str(path))
    assert "\x1b" not in str(exc.value)


def test_load_multi_baseline_accepts_lowercase_method(tmp_path: Path) -> None:
    config = BenchmarkConfig(url="http://h/", duration=1.0)
    doc = build_multi_url_json([_result("http://h/a")], config=config)
    doc["endpoints"][0]["method"] = "get"
    path = tmp_path / "b.json"
    path.write_text(json.dumps(doc))
    assert load_multi_baseline(str(path))["endpoint_count"] == 1


def test_strict_config_lines_do_not_say_not_gated() -> None:
    config = BenchmarkConfig(url="http://h/", duration=1.0)
    base = build_multi_url_json([_result("http://h/a"), _result("http://h/d")], config=config)
    cur = build_multi_url_json([_result("http://h/a"), _result("http://h/c")], config=config)
    keys = [endpoint_key("GET", f"http://h/{p}") for p in "ac"]
    comparison = compare_multi_results(base, cur, keys, [], ["b.json"], strict=True)
    out = io.StringIO()
    render_multi_report(comparison, "table", out)
    text = out.getvalue()
    assert "not gated" not in text
    assert "NEW (no baseline, fails --strict-config): GET http://h/c" in text
    assert "REMOVED (in the baseline only, fails --strict-config): GET http://h/d" in text


# RULE (error_rate) is used because no latency noise can change its verdict: nothing fails.
def test_nan_in_one_endpoint_fails_only_that_endpoint(target: Target, tmp_path: Path) -> None:
    lines = [f"{target.base}/a", f"{target.base}/b"]
    urls = urls_file(tmp_path, lines)
    base = tmp_path / "base.json"
    assert run_multi(urls, "--save-baseline", str(base)).returncode == 0

    doc = json.loads(base.read_text())
    doc["endpoints"][0]["total_errors"] = "@@"
    base.write_text(json.dumps(doc).replace('"@@"', "NaN"))
    out = tmp_path / "out.json"
    proc = run_multi(urls, "--baseline", str(base), "--fail-on", RULE, "--json", str(out))
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "[UNKNOWN] error_rate" in proc.stdout
    assert [e["exit_code"] for e in json.loads(out.read_text())["endpoints"]] == [3, 0]


class TestBaselineWriteOrder:
    def test_json_write_failure_preserves_existing_baseline(self, target, tmp_path):
        urls = urls_file(tmp_path, [f"{target.base}/a", f"{target.base}/b"])
        baseline = tmp_path / "baseline.json"
        baseline.write_bytes(b"prior baseline")
        report_dir = tmp_path / "report-dir"
        report_dir.mkdir()

        proc = cli(
            "--url-file",
            urls,
            "-n",
            "1",
            "--save-baseline",
            str(baseline),
            "--json",
            str(report_dir),
        )

        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert target.hits == {"/a": 1, "/b": 1}
        assert "JSON results" in proc.stderr
        assert baseline.read_bytes() == b"prior baseline"
        assert "Baseline written to:" not in proc.stdout
        assert f"Baseline not saved to {baseline}:" in proc.stderr

    def test_html_write_failure_preserves_baseline_after_threshold_breach(
        self, target, tmp_path, capsys
    ):
        entries = [UrlEntry(f"{target.base}/a"), UrlEntry(f"{target.base}/b")]
        baseline = tmp_path / "baseline.json"
        baseline.write_bytes(b"prior baseline")
        report_dir = tmp_path / "report-dir"
        report_dir.mkdir()
        config = BenchmarkConfig(
            url=entries[0].url,
            num_requests=20,
            connections=2,
            thresholds=[parse_threshold("p95 < 0ms")],
            save_baseline=str(baseline),
            html_report=str(report_dir),
        )

        results = asyncio.run(run_multi_url(entries, config))

        assert [result.exit_code for result in results] == [2, 2]
        assert baseline.read_bytes() == b"prior baseline"
        err = capsys.readouterr().err
        assert "cannot write HTML report" in err
        assert f"Baseline not saved to {baseline}:" in err

    def test_baseline_write_failure_updates_json_exit_codes(self, target, tmp_path, capsys):
        entries = [UrlEntry(f"{target.base}/a"), UrlEntry(f"{target.base}/b")]
        baseline_dir = tmp_path / "baseline"
        baseline_dir.mkdir()
        report = tmp_path / "report.json"
        config = BenchmarkConfig(
            url=entries[0].url,
            num_requests=20,
            connections=2,
            save_baseline=str(baseline_dir),
            json_output=str(report),
        )

        results = asyncio.run(run_multi_url(entries, config))

        assert [result.exit_code for result in results] == [0, 1]
        assert "could not write baseline" in capsys.readouterr().err
        result = json.loads(report.read_text())
        assert result["exit_code"] == 1
        assert [endpoint["exit_code"] for endpoint in result["endpoints"]] == [0, 1]

    @posix_only
    def test_baseline_write_failure_does_not_duplicate_streamed_json(self, target, tmp_path):
        urls = urls_file(tmp_path, [f"{target.base}/a", f"{target.base}/b"])
        baseline_dir = tmp_path / "baseline"
        baseline_dir.mkdir()

        proc = run_multi(urls, "--save-baseline", str(baseline_dir), "--json", "/dev/stdout")

        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert proc.stdout.count('"mode": "multi_url"') == 1

    @pytest.mark.parametrize("report_failure", [False, True], ids=["written", "unwritable"])
    def test_comparison_verdict_survives_report_writes(self, tmp_path, saved, report_failure):
        baseline, lines = saved
        skew_p95(baseline, {"/a": HUGE_P95, "/b": TINY_P95, "/c": HUGE_P95})
        new = tmp_path / "new-baseline.json"
        report = tmp_path / "report.json"
        if report_failure:
            report.mkdir()
            new.write_bytes(b"prior baseline")
        config = BenchmarkConfig(
            url=lines[0],
            num_requests=20,
            connections=2,
            baseline=str(baseline),
            fail_on=[parse_fail_on(REGRESS_RULE)],
            save_baseline=str(new),
            json_output=str(report),
        )

        entries = [UrlEntry(url) for url in lines]
        if report_failure:
            with pytest.raises(OutputWriteError, match="JSON results") as exc:
                asyncio.run(run_multi_url(entries, config))
            assert [result.exit_code for result in exc.value.result] == [0, 3, 0]
            assert new.read_bytes() == b"prior baseline"
            return

        results = asyncio.run(run_multi_url(entries, config))

        assert [result.exit_code for result in results] == [0, 3, 0]
        result = json.loads(report.read_text())
        assert [endpoint["exit_code"] for endpoint in result["endpoints"]] == [0, 3, 0]
        assert result["exit_code"] == 3
        assert json.loads(new.read_text()) == result

    @posix_only
    def test_failed_save_writes_redirected_stdout_only_once(self, target, tmp_path, capfd):
        # capfd redirects descriptor 1 to a regular file. On macOS /dev/stdout
        # then looks like a separate regular file despite sharing its offset.
        url = f"{target.base}/a"
        config = BenchmarkConfig(
            url=url,
            num_requests=1,
            connections=1,
            save_baseline=str(tmp_path),
            json_output="/dev/stdout",
        )
        with patch("pywrkr.multi_url.write_json_output") as write:
            results = asyncio.run(run_multi_url([UrlEntry(url)], config))

        assert results[0].exit_code == 1
        assert "could not write baseline" in capfd.readouterr().err
        write.assert_called_once()
