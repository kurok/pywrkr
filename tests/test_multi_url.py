"""Tests for multi_url.py: URL file parsing and UrlEntry dataclass."""

import os
import tempfile
import unittest

from pywrkr.multi_url import UrlEntry, load_url_file


class TestLoadUrlFile(unittest.TestCase):
    """Tests for load_url_file."""

    def _write_temp(self, content: str) -> str:
        """Write content to a temp file and return the path."""
        fd, path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd, "w") as f:
            f.write(content)
        self.addCleanup(os.unlink, path)
        return path

    def test_simple_urls(self):
        path = self._write_temp("http://example.com/a\nhttp://example.com/b\n")
        entries = load_url_file(path)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].url, "http://example.com/a")
        self.assertEqual(entries[0].method, "GET")

    def test_method_prefix(self):
        path = self._write_temp("POST http://example.com/api\nDELETE http://example.com/item\n")
        entries = load_url_file(path)
        self.assertEqual(entries[0].method, "POST")
        self.assertEqual(entries[0].url, "http://example.com/api")
        self.assertEqual(entries[1].method, "DELETE")

    def test_comments_and_blanks_ignored(self):
        path = self._write_temp("# comment\n\nhttp://example.com\n\n# another\n")
        entries = load_url_file(path)
        self.assertEqual(len(entries), 1)

    def test_all_methods(self):
        methods = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]
        lines = [f"{m} http://example.com/{m.lower()}" for m in methods]
        path = self._write_temp("\n".join(lines))
        entries = load_url_file(path)
        self.assertEqual(len(entries), len(methods))
        for entry, method in zip(entries, methods):
            self.assertEqual(entry.method, method)

    def test_case_insensitive_method(self):
        path = self._write_temp("post http://example.com/api\n")
        entries = load_url_file(path)
        self.assertEqual(entries[0].method, "POST")

    def test_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            load_url_file("/nonexistent/path/urls.txt")

    def test_empty_file(self):
        path = self._write_temp("# only comments\n\n")
        with self.assertRaises(ValueError, msg="URL file is empty"):
            load_url_file(path)

    def test_url_without_method_is_get(self):
        path = self._write_temp("http://example.com/test\n")
        entries = load_url_file(path)
        self.assertEqual(entries[0].method, "GET")


class TestUrlEntry(unittest.TestCase):
    """Tests for UrlEntry dataclass."""

    def test_default_method(self):
        entry = UrlEntry(url="http://example.com")
        self.assertEqual(entry.method, "GET")

    def test_custom_method(self):
        entry = UrlEntry(url="http://example.com", method="POST")
        self.assertEqual(entry.method, "POST")


class TestRunMultiUrlChecksBaselines(unittest.IsolatedAsyncioTestCase):
    """A baseline that cannot pair endpoints one to one is refused before any request."""

    async def _refused(self, entries, pattern, **config_fields):
        from pywrkr.config import BenchmarkConfig
        from pywrkr.multi_url import run_multi_url

        config = BenchmarkConfig(url="http://127.0.0.1:9/", **config_fields)
        with self.assertRaisesRegex(ValueError, pattern):
            await run_multi_url(entries, config)

    async def test_glob_baseline_raises_value_error(self):
        entries = [UrlEntry(url="http://127.0.0.1:9/a"), UrlEntry(url="http://127.0.0.1:9/b")]
        await self._refused(entries, "is a glob", baseline="runs/*.json")

    async def test_duplicate_keys_raise_value_error_for_both_flags(self):
        entries = [
            UrlEntry(url="http://127.0.0.1:9/a?id=1"),
            UrlEntry(url="http://127.0.0.1:9/a?id=2"),
        ]
        for field in ("save_baseline", "baseline"):
            with self.subTest(field=field):
                await self._refused(entries, "entries 1 and 2 are both", **{field: "base.json"})

    async def test_same_file_for_both_flags_raises_value_error(self):
        entries = [UrlEntry(url="http://127.0.0.1:9/a")]
        await self._refused(
            entries, "name the same file", baseline="base.json", save_baseline="base.json"
        )


class TestRunMultiUrlChecksCaBundle(unittest.IsolatedAsyncioTestCase):
    async def test_bad_ca_bundle_raises_before_the_first_endpoint(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from pywrkr.backends import CABundleError
        from pywrkr.config import BenchmarkConfig, SSLConfig
        from pywrkr.multi_url import run_multi_url

        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        entries = [
            UrlEntry(url=f"http://127.0.0.1:{httpd.server_address[1]}/a"),
            UrlEntry(url="https://127.0.0.1:1/b"),
        ]
        config = BenchmarkConfig(
            url=entries[0].url,
            num_requests=2,
            ssl_config=SSLConfig(verify=True, ca_bundle="/nope.pem"),
        )
        with self.assertRaisesRegex(CABundleError, "ca_bundle /nope.pem: no such file"):
            await run_multi_url(entries, config)
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()


class TestRunMultiUrlReportsCrashes(unittest.IsolatedAsyncioTestCase):
    """The crashed endpoint's JSON entry carries the count; the others carry 0 (#433)."""

    async def test_only_the_crashed_endpoint_has_a_count(self):
        import json
        from unittest.mock import patch

        from aiohttp import web

        from pywrkr import workers
        from pywrkr.config import BenchmarkConfig
        from pywrkr.multi_url import run_multi_url

        real = workers._execute_request
        calls = {"n": 0}

        async def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return await real(*args, **kwargs)

        async def handle_ok(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/a", handle_ok)
        app.router.add_get("/b", handle_ok)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "m.json")
            config = BenchmarkConfig(
                url=f"http://127.0.0.1:{port}/a",
                connections=2,
                num_requests=20,
                json_output=out,
                _quiet=True,
            )
            entries = [
                UrlEntry(url=f"http://127.0.0.1:{port}/a"),
                UrlEntry(url=f"http://127.0.0.1:{port}/b"),
            ]
            with patch("pywrkr.workers._execute_request", flaky):
                with self.assertLogs("pywrkr", level="ERROR"):
                    results = await run_multi_url(entries, config)
            with open(out) as f:
                data = json.load(f)
        self.assertEqual(results[0].exit_code, 1)
        self.assertEqual(results[1].exit_code, 0)
        counts = [e["crashed_workers"] for e in data["endpoints"]]
        self.assertEqual(counts, [1, 0])


class TestRunMultiUrlInterruption(unittest.IsolatedAsyncioTestCase):
    async def test_sigint_during_finish_run_exits_130_and_skips_remaining_endpoint(self):
        import json
        from unittest.mock import patch

        from pywrkr.config import BenchmarkConfig, Interrupt, WorkerStats
        from pywrkr.exit_codes import EXIT_INTERRUPTED
        from pywrkr.multi_url import run_multi_url

        entries = [UrlEntry(url="http://example.com/a"), UrlEntry(url="http://example.com/b")]
        interrupt = Interrupt()
        calls = []

        async def fake_runner(config, *, interrupt, on_complete):
            calls.append(config.url)
            on_complete(WorkerStats(), 1.0, 1)
            interrupt.interrupted.set()
            return WorkerStats(), 0

        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "combined.json")
            config = BenchmarkConfig(url=entries[0].url, json_output=output, _quiet=True)
            with patch("pywrkr.multi_url.Interrupt", return_value=interrupt):
                with patch("pywrkr.multi_url.run_benchmark", fake_runner):
                    results = await run_multi_url(entries, config)

            with open(output) as report:
                data = json.load(report)

        self.assertEqual(calls, [entries[0].url])
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].interrupted)
        self.assertEqual(results[0].exit_code, EXIT_INTERRUPTED)
        self.assertTrue(data["interrupted"])
        self.assertEqual(data["exit_code"], EXIT_INTERRUPTED)

    async def test_sigint_during_finish_run_overrides_lower_priority_failure(self):
        from unittest.mock import patch

        from pywrkr.config import BenchmarkConfig, Interrupt, WorkerStats
        from pywrkr.exit_codes import EXIT_INTERRUPTED
        from pywrkr.multi_url import run_multi_url

        entries = [UrlEntry(url="http://example.com/a"), UrlEntry(url="http://example.com/b")]
        interrupt = Interrupt()
        calls = []

        async def fake_runner(config, *, interrupt, on_complete):
            calls.append(config.url)
            on_complete(WorkerStats(), 1.0, 1)
            interrupt.interrupted.set()
            return WorkerStats(), 1

        config = BenchmarkConfig(url=entries[0].url, _quiet=True)
        with patch("pywrkr.multi_url.Interrupt", return_value=interrupt):
            with patch("pywrkr.multi_url.run_benchmark", fake_runner):
                results = await run_multi_url(entries, config)

        self.assertEqual(calls, [entries[0].url])
        self.assertEqual(results[0].exit_code, EXIT_INTERRUPTED)
