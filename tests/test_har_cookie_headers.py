"""--preserve-headers must keep the Cookie header (#456).

A captured session authenticates with a cookie far more often than with a bearer
token, and ``--preserve-headers`` already kept ``Authorization``. ``cookie`` was
in the hard-coded skip list, so a recording of a cookie-session flow generated a
scenario that replayed unauthenticated — silently.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from pywrkr.config import BenchmarkConfig, load_scenario
from pywrkr.har_import import HarImportConfig, convert_har, parse_har
from pywrkr.workers import run_user_simulation

BROWSER_HEADERS = [
    {"name": "Accept", "value": "application/json"},
    {"name": "Authorization", "value": "Bearer tok123"},
    {"name": "X-Custom", "value": "keepme"},
    {"name": "Cookie", "value": "sid=xyz"},
    {"name": "Referer", "value": "http://h/page"},
    {"name": "User-Agent", "value": "Mozilla/5.0"},
    {"name": "Accept-Encoding", "value": "gzip"},
    {"name": "Host", "value": "h"},
    {"name": "Content-Type", "value": "application/json"},
]


def _har(entries: list[dict]) -> str:
    return json.dumps(
        {"log": {"version": "1.2", "creator": {"name": "t", "version": "1"}, "entries": entries}}
    )


def _entry(headers=BROWSER_HEADERS) -> dict:
    return {
        "request": {
            "method": "POST",
            "url": "http://h/echo",
            "headers": headers,
            "postData": {"mimeType": "application/json", "text": "{}"},
        },
        "response": {
            "status": 200,
            "headers": [],
            "content": {"mimeType": "application/json", "text": "{}"},
        },
    }


class TestHeaderSelection(unittest.TestCase):
    def _headers(self, *, preserve: bool, skip: list[str] | None = None) -> dict:
        config = HarImportConfig(preserve_headers=preserve)
        if skip is not None:
            config.skip_headers = skip
        with tempfile.TemporaryDirectory() as d:
            har = pathlib.Path(d) / "rec.har"
            har.write_text(_har([_entry()]))
            content = convert_har(str(har), config=config, output_format="scenario")
        return json.loads(content)["steps"][0].get("headers", {})

    def test_preserve_headers_keeps_cookie(self):
        headers = self._headers(preserve=True)
        self.assertEqual(headers.get("Cookie"), "sid=xyz")

    def test_preserve_headers_still_keeps_authorization(self):
        self.assertEqual(self._headers(preserve=True).get("Authorization"), "Bearer tok123")

    def test_client_managed_headers_stay_dropped(self):
        headers = self._headers(preserve=True)
        for name in ("Host", "Accept-Encoding", "User-Agent", "Referer"):
            self.assertNotIn(name, headers)

    def test_default_mode_keeps_only_content_type(self):
        headers = self._headers(preserve=False)
        self.assertEqual(headers, {"Content-Type": "application/json"})

    def test_skip_headers_can_still_drop_the_cookie(self):
        headers = self._headers(preserve=True, skip=["cookie", "authorization"])
        self.assertNotIn("Cookie", headers)
        self.assertNotIn("Authorization", headers)
        self.assertEqual(headers.get("X-Custom"), "keepme")


class TestSkippedHeadersAreReported(unittest.TestCase):
    def test_report_names_a_dropped_header_but_never_its_value(self):
        with tempfile.TemporaryDirectory() as d:
            har = pathlib.Path(d) / "rec.har"
            har.write_text(_har([_entry()]))
            records: list[str] = []

            class _Grab(logging.Handler):
                def emit(self, record):
                    records.append(record.getMessage())

            logger = logging.getLogger("pywrkr.har_import")
            handler = _Grab()
            logger.addHandler(handler)
            previous = logger.level
            logger.setLevel(logging.INFO)
            try:
                convert_har(
                    str(har),
                    config=HarImportConfig(preserve_headers=True, skip_headers=["cookie"]),
                    output_format="scenario",
                )
            finally:
                logger.removeHandler(handler)
                logger.setLevel(previous)
        text = "\n".join(records)
        self.assertIn("cookie", text.lower())
        self.assertIn("--keep-header", text)
        self.assertNotIn("sid=xyz", text)

    def test_skipping_a_credential_header_is_a_warning(self):
        """Dropping the session should be louder than dropping User-Agent."""
        import logging as _logging

        with tempfile.TemporaryDirectory() as d:
            har = pathlib.Path(d) / "rec.har"
            har.write_text(_har([_entry()]))
            levels: list[tuple[int, str]] = []

            class _Grab(_logging.Handler):
                def emit(self, record):
                    levels.append((record.levelno, record.getMessage()))

            logger = _logging.getLogger("pywrkr.har_import")
            handler = _Grab()
            logger.addHandler(handler)
            previous = logger.level
            logger.setLevel(_logging.DEBUG)
            try:
                convert_har(
                    str(har),
                    config=HarImportConfig(preserve_headers=True, skip_headers=["cookie"]),
                    output_format="scenario",
                )
                convert_har(
                    str(har),
                    config=HarImportConfig(preserve_headers=True, skip_headers=["user-agent"]),
                    output_format="scenario",
                )
            finally:
                logger.removeHandler(handler)
                logger.setLevel(previous)
        warnings = [
            m for level, m in levels if level >= _logging.WARNING and "usually carry a session" in m
        ]
        self.assertEqual(len(warnings), 1, levels)
        self.assertIn("cookie", warnings[0].lower())

    def test_nothing_reported_when_nothing_is_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            har = pathlib.Path(d) / "rec.har"
            har.write_text(_har([_entry([{"name": "X-Only", "value": "1"}])]))
            records: list[str] = []

            class _Grab(logging.Handler):
                def emit(self, record):
                    records.append(record.getMessage())

            logger = logging.getLogger("pywrkr.har_import")
            handler = _Grab()
            logger.addHandler(handler)
            previous = logger.level
            logger.setLevel(logging.INFO)
            try:
                convert_har(
                    str(har),
                    config=HarImportConfig(preserve_headers=True),
                    output_format="scenario",
                )
            finally:
                logger.removeHandler(handler)
                logger.setLevel(previous)
        self.assertFalse(any("Skipped" in r for r in records), records)


class TestCliFlag(unittest.TestCase):
    def test_skip_headers_parses(self):
        from pywrkr.main import _build_har_import_parser

        parser = _build_har_import_parser()
        args = parser.parse_args(
            [
                "rec.har",
                "--preserve-headers",
                "--skip-headers",
                "cookie",
                "--skip-headers",
                "X-Trace",
            ]
        )
        self.assertEqual(args.skip_headers, ["cookie", "X-Trace"])


def _write_har(path: pathlib.Path, headers: list[dict], url: str = "http://h/echo") -> str:
    entry = _entry(headers)
    entry["request"]["url"] = url
    path.write_text(_har([entry]))
    return str(path)


def _cli(argv: list[str]) -> tuple[str, str]:
    """Run ``pywrkr har-import`` through main(); return (stdout, stderr).

    main() installs its own stderr handler only when the root logger has none, so
    the root handlers are emptied for the call to see what a terminal would.
    """
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    root.handlers = []
    out, err = io.StringIO(), io.StringIO()
    try:
        with (
            patch.object(sys, "argv", ["pywrkr", "har-import", *argv]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            from pywrkr.main import main

            main()
    finally:
        root.handlers = saved_handlers
        root.setLevel(saved_level)
    return out.getvalue(), err.getvalue()


class TestCredentialWarningForCookie(unittest.TestCase):
    def test_kept_cookie_is_named_in_the_warning_but_its_value_is_not(self):
        with tempfile.TemporaryDirectory() as d:
            har = _write_har(
                pathlib.Path(d) / "rec.har",
                [{"name": "Cookie", "value": "sid=SECRETSID123"}],
            )
            with self.assertLogs("pywrkr.har_import", level="WARNING") as cm:
                convert_har(
                    har, config=HarImportConfig(preserve_headers=True), output_format="scenario"
                )
        text = "\n".join(cm.output)
        self.assertIn("Cookie", text)
        self.assertIn("live credentials", text)
        self.assertNotIn("SECRETSID123", text)
        self.assertNotIn("sid=", text)


class TestRepeatedCookieFields(unittest.TestCase):
    def _cookie_headers(self, headers: list[dict]) -> dict:
        with tempfile.TemporaryDirectory() as d:
            har = _write_har(pathlib.Path(d) / "rec.har", headers)
            entries = parse_har(har)
        return {k: v for k, v in entries[0].headers.items() if k.lower() == "cookie"}

    def test_two_lowercase_cookie_fields_are_joined(self):
        got = self._cookie_headers(
            [
                {"name": "cookie", "value": "sid=SECRETSID123"},
                {"name": "cookie", "value": "csrftoken=abc"},
            ]
        )
        self.assertEqual(got, {"cookie": "sid=SECRETSID123; csrftoken=abc"})

    def test_mixed_case_pair_is_one_header_with_the_first_spelling(self):
        got = self._cookie_headers(
            [{"name": "Cookie", "value": "a=1"}, {"name": "cookie", "value": "b=2"}]
        )
        self.assertEqual(got, {"Cookie": "a=1; b=2"})

    def test_other_repeated_headers_are_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            har = _write_har(
                pathlib.Path(d) / "rec.har",
                [{"name": "X-A", "value": "1"}, {"name": "X-A", "value": "2"}],
            )
            entries = parse_har(har)
        self.assertEqual(entries[0].headers["X-A"], "2")


class TestMixedCaseSkipHeaders(unittest.TestCase):
    def test_library_skip_headers_is_case_insensitive(self):
        with tempfile.TemporaryDirectory() as d:
            har = _write_har(pathlib.Path(d) / "rec.har", BROWSER_HEADERS)
            content = convert_har(
                har,
                config=HarImportConfig(
                    preserve_headers=True, skip_headers=["Cookie", "X-CUSTOM", "Host"]
                ),
                output_format="scenario",
            )
        headers = json.loads(content)["steps"][0]["headers"]
        self.assertNotIn("Cookie", headers)
        self.assertNotIn("X-Custom", headers)
        self.assertEqual(headers.get("Authorization"), "Bearer tok123")


class TestKeepHeaderFlag(unittest.TestCase):
    def test_keep_header_parses_and_repeats(self):
        from pywrkr.main import _build_har_import_parser

        args = _build_har_import_parser().parse_args(
            ["rec.har", "--keep-header", "Referer", "--keep-header", "origin"]
        )
        self.assertEqual(args.keep_header, ["Referer", "origin"])

    def test_keep_header_keeps_referer_and_host_stays_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            har = _write_har(pathlib.Path(d) / "rec.har", BROWSER_HEADERS)
            out = str(pathlib.Path(d) / "s.json")
            _cli([har, "--preserve-headers", "--keep-header", "referer", "-o", out])
            headers = json.loads(pathlib.Path(out).read_text())["steps"][0]["headers"]
        self.assertEqual(headers.get("Referer"), "http://h/page")
        self.assertNotIn("Host", headers)
        self.assertNotIn("User-Agent", headers)

    def test_keep_header_overrides_skip_headers_too(self):
        from pywrkr.main import _har_skip_headers

        skip = _har_skip_headers(["X-Trace", "Cookie"], ["COOKIE"])
        self.assertIn("x-trace", skip)
        self.assertNotIn("cookie", skip)
        self.assertIn("host", skip)


class TestCliPreserveHeaders(unittest.TestCase):
    def test_file_and_stderr(self):
        with tempfile.TemporaryDirectory() as d:
            har = _write_har(
                pathlib.Path(d) / "rec.har",
                [
                    *BROWSER_HEADERS[:3],
                    {"name": "Cookie", "value": "sid=SECRETSID123"},
                    *BROWSER_HEADERS[4:],
                ],
            )
            out = str(pathlib.Path(d) / "s.json")
            stdout, stderr = _cli([har, "--preserve-headers", "-o", out])
            headers = json.loads(pathlib.Path(out).read_text())["steps"][0]["headers"]
        self.assertEqual(headers.get("Cookie"), "sid=SECRETSID123")
        self.assertEqual(headers.get("Authorization"), "Bearer tok123")
        for name in ("Host", "Content-Length", "User-Agent", "Referer", "Accept-Encoding"):
            self.assertNotIn(name, headers)
        self.assertIn("Wrote scenario to", stdout)
        # The dropped names are reported on stderr (WARNING), once, without values.
        self.assertEqual(stderr.count("Skipped 4 recorded request header name(s)"), 1, stderr)
        for name in ("Host", "Referer", "User-Agent", "Accept-Encoding"):
            self.assertIn(name, stderr)
        self.assertIn("--keep-header", stderr)
        # The kept Cookie raises the credential warning, naming it but not its value.
        self.assertIn("Cookie", stderr)
        self.assertNotIn("SECRETSID123", stderr)
        self.assertNotIn("Mozilla", stderr)

    def test_url_file_output_reports_no_skipped_headers(self):
        # A url-file carries no headers at all, so no list of "skipped" ones.
        with tempfile.TemporaryDirectory() as d:
            har = _write_har(pathlib.Path(d) / "rec.har", BROWSER_HEADERS)
            out = str(pathlib.Path(d) / "urls.txt")
            _, stderr = _cli([har, "--preserve-headers", "--format", "url-file", "-o", out])
        self.assertNotIn("Skipped", stderr)

    def test_without_preserve_headers_cookie_is_not_written(self):
        with tempfile.TemporaryDirectory() as d:
            har = _write_har(pathlib.Path(d) / "rec.har", BROWSER_HEADERS)
            out = str(pathlib.Path(d) / "s.json")
            _cli([har, "-o", out])
            headers = json.loads(pathlib.Path(out).read_text())["steps"][0].get("headers", {})
        self.assertNotIn("Cookie", headers)


class TestReplayAgainstCookieServer(unittest.IsolatedAsyncioTestCase):
    async def test_generated_scenario_replays_authenticated(self):
        seen: list[str | None] = []

        async def handler(request: web.Request) -> web.Response:
            seen.append(request.headers.get("Cookie"))
            if request.cookies.get("sid") != "SECRETSID123":
                return web.Response(status=401)
            return web.Response(status=200, text="{}")

        app = web.Application()
        app.router.add_post("/echo", handler)
        async with TestServer(app) as server:
            base = f"http://127.0.0.1:{server.port}"
            with tempfile.TemporaryDirectory() as d:
                har = _write_har(
                    pathlib.Path(d) / "rec.har",
                    [
                        {"name": "Content-Type", "value": "application/json"},
                        {"name": "Cookie", "value": "sid=SECRETSID123"},
                        {"name": "cookie", "value": "csrftoken=abc"},
                    ],
                    url=base + "/echo",
                )
                out = str(pathlib.Path(d) / "s.json")
                _cli([har, "--preserve-headers", "-o", out])
                scenario = load_scenario(out)
            config = BenchmarkConfig(
                url=base + "/",
                users=1,
                duration=0.5,
                connections=1,
                _quiet=True,
                scenario=scenario,
            )
            stats, _code = await run_user_simulation(config, install_signal_handlers=False)
        self.assertGreater(stats.total_requests, 0)
        self.assertEqual(set(stats.status_codes), {200}, dict(stats.status_codes))
        self.assertEqual(stats.errors, 0)
        self.assertTrue(all(c == "sid=SECRETSID123; csrftoken=abc" for c in seen), seen)

    async def test_without_preserve_headers_the_replay_is_rejected(self):
        async def handler(request: web.Request) -> web.Response:
            return web.Response(status=200 if request.cookies.get("sid") else 401)

        app = web.Application()
        app.router.add_post("/echo", handler)
        async with TestServer(app) as server:
            base = f"http://127.0.0.1:{server.port}"
            with tempfile.TemporaryDirectory() as d:
                har = _write_har(pathlib.Path(d) / "rec.har", BROWSER_HEADERS, url=base + "/echo")
                out = str(pathlib.Path(d) / "s.json")
                _cli([har, "-o", out])
                scenario = load_scenario(out)
            config = BenchmarkConfig(
                url=base + "/",
                users=1,
                duration=0.4,
                connections=1,
                _quiet=True,
                scenario=scenario,
            )
            stats, _code = await run_user_simulation(config, install_signal_handlers=False)
        self.assertEqual(set(stats.status_codes), {401})
