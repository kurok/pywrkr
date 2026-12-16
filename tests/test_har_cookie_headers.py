"""--preserve-headers must keep the Cookie header (#456).

A captured session authenticates with a cookie far more often than with a bearer
token, and ``--preserve-headers`` already kept ``Authorization``. ``cookie`` was
in the hard-coded skip list, so a recording of a cookie-session flow generated a
scenario that replayed unauthenticated — silently.
"""

from __future__ import annotations

import json
import logging
import pathlib
import tempfile
import unittest

from pywrkr.har_import import HarImportConfig, convert_har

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
        {"log": {"version": "1.2", "creator": {"name": "t", "version": "1"},
                 "entries": entries}}
    )


def _entry(headers=BROWSER_HEADERS) -> dict:
    return {
        "request": {"method": "POST", "url": "http://h/echo", "headers": headers,
                    "postData": {"mimeType": "application/json", "text": "{}"}},
        "response": {"status": 200, "headers": [],
                     "content": {"mimeType": "application/json", "text": "{}"}},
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
        self.assertIn("--skip-headers", text)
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
        warnings = [m for level, m in levels if level >= _logging.WARNING
                    and "usually carry a session" in m]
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
                convert_har(str(har), config=HarImportConfig(preserve_headers=True),
                            output_format="scenario")
            finally:
                logger.removeHandler(handler)
                logger.setLevel(previous)
        self.assertFalse(any("Skipped" in r for r in records), records)


class TestCliFlag(unittest.TestCase):
    def test_skip_headers_parses(self):
        from pywrkr.main import _build_har_import_parser

        parser = _build_har_import_parser()
        args = parser.parse_args(["rec.har", "--preserve-headers",
                                  "--skip-headers", "cookie", "--skip-headers", "X-Trace"])
        self.assertEqual(args.skip_headers, ["cookie", "X-Trace"])
