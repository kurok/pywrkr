"""The Action's ``url`` input and pywrkr's output must not carry commands (#501).

* ``url`` was the first pywrkr argument, so ``--url-file=PATH`` was an option.
* pywrkr's output (which includes the target's ``Content-Encoding`` header)
  went to the runner with workflow-command processing on.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import (
    BenchmarkConfig,
    WorkerStats,
    merge_stats,
    normalize_content_encoding,
)
from pywrkr.distributed import _deserialize_stats, _serialize_stats
from pywrkr.reporting import build_results_dict, print_results
from pywrkr.workers import run_benchmark

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _step_script(name: str) -> str:
    action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
    for step in action["runs"]["steps"]:
        if step.get("name") == name:
            return step["run"]
    raise AssertionError(f"step {name!r} not found")


def _run_benchmark_step(
    url: str, args: str = "-d 1", fake_body: str = ""
) -> "tuple[int, str, str, list[str]]":
    """Run "Run benchmark" with a fake pywrkr; return rc, stdout, stderr, argv."""
    script = _step_script("Run benchmark")
    with tempfile.TemporaryDirectory() as d:
        tmp = pathlib.Path(d)
        argv_file = tmp / "argv"
        fake = tmp / "pywrkr"
        fake.write_text(
            "#!/bin/sh\n"
            f'for a in "$@"; do printf "%s\\n" "$a" >> "{argv_file}"; done\n'
            'while [ "$#" -gt 1 ]; do\n'
            '  if [ "$1" = "--json" ]; then printf "{}" > "$2"; break; fi\n'
            "  shift\n"
            "done\n"
            f"{fake_body}\n"
            "exit 0\n"
        )
        fake.chmod(0o755)
        env = {
            **os.environ,
            "PYWRKR_BIN": str(fake),
            "PYWRKR_PY": sys.executable,
            "ACTION_PATH": str(REPO_ROOT),
            "PYWRKR_URL": url,
            "PYWRKR_ARGS": args,
            "BASELINE": "",
            "RESULTS_FILE": str(tmp / "results.json"),
            "SAVE_BASELINE": "",
            "HTML_REPORT": "",
            "GITHUB_OUTPUT": str(tmp / "gh_out"),
        }
        proc = subprocess.run(  # noqa: S603
            ["bash", "-c", script], capture_output=True, text=True, env=env, cwd=d
        )
        argv = argv_file.read_text().splitlines() if argv_file.exists() else []
        return proc.returncode, proc.stdout, proc.stderr, argv


def _run_summary_step(fake_body: str) -> "tuple[int, str]":
    script = _step_script("Render summary")
    with tempfile.TemporaryDirectory() as d:
        tmp = pathlib.Path(d)
        fake = tmp / "pywrkr"
        fake.write_text(f"#!/bin/sh\n{fake_body}\nexit 0\n")
        fake.chmod(0o755)
        (tmp / "results.json").write_text("{}")
        env = {
            **os.environ,
            "PYWRKR_BIN": str(fake),
            "PYWRKR_PY": sys.executable,
            "GITHUB_OUTPUT": str(tmp / "gh_out"),
            "RESULTS_FILE": str(tmp / "results.json"),
            "SUMMARY_FILE": str(tmp / "summary.md"),
            "THRESHOLDS": "",
            "BASELINE": "",
            "FAIL_ON": "",
            "TITLE": "t",
        }
        proc = subprocess.run(  # noqa: S603
            ["bash", "-c", script], capture_output=True, text=True, env=env, cwd=d
        )
        return proc.returncode, proc.stdout


_STOP_RE = re.compile(r"^::stop-commands::(\S+)$", re.MULTILINE)


def _stop_token(out: str) -> str:
    match = _STOP_RE.search(out)
    assert match, f"no stop-commands line in {out!r}"
    return match.group(1)


def _assert_protected(case: unittest.TestCase, out: str, payload: str) -> None:
    token = _stop_token(out)
    lines = out.split("\n")
    start = lines.index(f"::stop-commands::{token}")
    end = lines.index(f"::{token}::")
    case.assertLess(start, end)
    inside = "\n".join(lines[start + 1 : end])
    case.assertIn(payload, inside)
    # Nothing but the payload's own line may reach the runner outside the pair.
    outside = "\n".join(lines[:start] + lines[end + 1 :])
    case.assertNotIn(payload, outside)


class TestUrlInput(unittest.TestCase):
    def test_option_like_url_is_refused(self):
        for value in (
            "--url-file=/x",
            "--scenario=/x",
            "-h",
            "summary",
            "file:///etc/hosts",
            "x\n::error::y",
        ):
            with self.subTest(value=value):
                rc, out, err, argv = _run_benchmark_step(value)
                self.assertEqual(rc, 1, err)
                self.assertEqual(argv, [], "pywrkr must not run")
                self.assertNotIn(value, out + err)

    def test_url_is_last_and_behind_a_separator(self):
        url = "http://127.0.0.1:8123/"
        rc, _out, err, argv = _run_benchmark_step(url, args="-d 1 -c 2")
        self.assertEqual(rc, 0, err)
        self.assertEqual(argv[-2:], ["--", url])
        self.assertEqual(argv[:4], ["-d", "1", "-c", "2"])
        self.assertLess(argv.index("--json"), argv.index("--"))

    def test_accepted_urls_run(self):
        for url in (
            "http://h/",
            "https://h/",
            "ws://h/",
            "wss://h/",
            "HTTP://h/",
        ):
            with self.subTest(url=url):
                rc, _out, err, argv = _run_benchmark_step(url)
                self.assertEqual(rc, 0, err)
                self.assertIn(url, argv)

    def test_empty_url_uses_args(self):
        rc, _out, err, argv = _run_benchmark_step("", args="http://h/ -d 1")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("--", argv)
        self.assertEqual(argv[:2], ["http://h/", "-d"])


class TestCommandsStopped(unittest.TestCase):
    PAYLOAD = "::error::forged"

    def test_commands_are_stopped_while_pywrkr_prints(self):
        rc, out, err, _argv = _run_benchmark_step(
            "http://h/", fake_body=f'printf "%s" "{self.PAYLOAD}"'
        )
        self.assertEqual(rc, 0, err)
        _assert_protected(self, out, self.PAYLOAD)

    def test_stop_token_differs_between_runs(self):
        tokens = {
            _stop_token(_run_benchmark_step("http://h/")[1]),
            _stop_token(_run_benchmark_step("http://h/")[1]),
        }
        self.assertEqual(len(tokens), 2)

    def test_summary_step_stops_commands(self):
        rc, out = _run_summary_step(f'printf "%s" "{self.PAYLOAD}"')
        self.assertEqual(rc, 0)
        _assert_protected(self, out, self.PAYLOAD)

    def test_summary_stop_token_differs_between_runs(self):
        tokens = {_stop_token(_run_summary_step("true")[1]) for _ in range(2)}
        self.assertEqual(len(tokens), 2)


class TestContentEncodingNormalized(unittest.IsolatedAsyncioTestCase):
    async def _stats(self, header: "str | None", n: int = 5, values=None):
        calls = iter(values or [])

        async def handler(request):
            value = next(calls) if values else header
            return web.Response(text="ok", headers={"Content-Encoding": value})

        app = web.Application()
        app.router.add_get("/", handler)
        async with TestServer(app) as server:
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{server.port}/",
                num_requests=n,
                connections=1,
                duration=None,
                _quiet=True,
            )
            stats, _ = await run_benchmark(config)
        return stats

    async def test_hostile_content_encoding_is_counted_as_other(self):
        stats = await self._stats("##[error]x")
        self.assertEqual(dict(stats.content_encodings), {"other": 5})
        out = io.StringIO()
        config = BenchmarkConfig(url="http://127.0.0.1:1/", connections=1, duration=1.0)
        print_results(stats, 1.0, 1, 0.0, config, file=out)
        self.assertIn("Body Encoding", out.getvalue())
        self.assertNotIn("##[", out.getvalue())
        self.assertNotIn("##[", json.dumps(build_results_dict(stats, 1.0, 1, config)))

    async def test_content_encoding_keys_are_bounded(self):
        names = [f"enc{i}" for i in range(100)]
        stats = await self._stats(None, n=100, values=names)
        self.assertLessEqual(len(stats.content_encodings), 33)
        self.assertEqual(sum(stats.content_encodings.values()), 100)


class TestWorkerSupplied(unittest.TestCase):
    def test_worker_supplied_encodings_are_normalized(self):
        ws = WorkerStats()
        ws.content_encodings["gzip"] = 2
        payload = _serialize_stats(ws)
        payload["content_encodings"] = {"##[error]x": 3, "GZIP": 2, "identity": 9}
        got = _deserialize_stats(payload)
        merged = merge_stats([got])
        self.assertEqual(dict(merged.content_encodings), {"other": 3, "gzip": 2})

    def test_worker_supplied_keys_are_bounded(self):
        ws = WorkerStats()
        payload = _serialize_stats(ws)
        payload["content_encodings"] = {f"e{i}": 1 for i in range(100)}
        got = _deserialize_stats(payload)
        self.assertLessEqual(len(got.content_encodings), 33)
        self.assertEqual(sum(got.content_encodings.values()), 100)

    def test_merge_bounds_keys(self):
        parts = []
        for i in range(100):
            ws = WorkerStats()
            ws.content_encodings[f"e{i}"] = 1
            parts.append(ws)
        merged = merge_stats(parts)
        self.assertLessEqual(len(merged.content_encodings), 33)
        self.assertEqual(sum(merged.content_encodings.values()), 100)


class TestNormalizeContentEncoding(unittest.TestCase):
    def test_normalize_content_encoding(self):
        cases = [
            ("GZIP", "gzip"),
            ("  br ", "br"),
            ("gzip, br", "gzip, br"),
            ("gzip,br", "gzip, br"),
            ("identity", None),
            ("", None),
            ("   ", None),
            ("a" * 32, "a" * 32),
            ("a" * 33, "other"),
            ("a, b, c, d", "a, b, c, d"),
            ("a, b, c, d, e", "other"),
            ("gzip,,br", "other"),
            ("##[error]x", "other"),
            ("x-gzip", "x-gzip"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_content_encoding(raw), expected)


if __name__ == "__main__":
    unittest.main()


URL = "http://127.0.0.1:8080/"


def test_malformed_args_stop_before_the_benchmark():
    rc, _, _, argv = _run_benchmark_step(URL, '-n 1 -H "bad quote')

    assert rc != 0
    assert argv == []


def test_quoted_args_reach_the_benchmark():
    rc, _, _, argv = _run_benchmark_step(URL, '-n 1 -H "X-Label: two words"')

    assert rc == 0
    assert argv[:4] == ["-n", "1", "-H", "X-Label: two words"]
    assert argv[-2:] == ["--", URL]
