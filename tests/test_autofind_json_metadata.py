"""The --autofind result file carries the same header as the other files (#460).

It had no ``schema_version``, no ``config`` block (so no keep-alive, timeout or
target host) and dropped ``--tag`` — the one artefact people compare across
environments was the one that could not be labelled with the environment.
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from pywrkr.compare import SCHEMA_VERSION
from pywrkr.config import AutofindConfig
from pywrkr.workers import StepResult, _write_autofind_json


def _step(users: int) -> StepResult:
    return StepResult(
        users=users,
        rps=100.0,
        p50=0.01,
        p95=0.02,
        p99=0.03,
        error_rate=0.0,
        total_requests=100,
        total_errors=0,
        passed=users <= 8,
    )


class TestAutofindJsonHeader(unittest.TestCase):
    def _write(self, **kwargs) -> dict:
        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d) / "af.json"
            config = AutofindConfig(
                url="http://example.test:8080/api?token=secret",
                json_output=str(out),
                **kwargs,
            )
            _write_autofind_json(config, [_step(2), _step(4)], 4, "2026-12-16T00:00:00+00:00")
            return json.loads(out.read_text())

    def test_schema_version_is_written(self):
        self.assertEqual(self._write()["schema_version"], SCHEMA_VERSION)

    def test_config_block_describes_the_load_shape(self):
        """Non-default inputs, so a hard-coded default cannot pass."""
        data = self._write(
            keepalive=False,
            timeout_sec=7,
            max_response_bytes=512,
            connections=3,
            max_p95=1.5,
            max_error_rate=2.5,
            step_duration=11.0,
            start_users=2,
            max_users=64,
            step_multiplier=3.0,
        )
        config = data["config"]
        self.assertEqual(config["mode"], "autofind")
        self.assertEqual(config["url_host"], "example.test:8080")
        self.assertIs(config["keep_alive"], False)
        self.assertEqual(config["timeout_sec"], 7)
        self.assertEqual(config["max_response_bytes"], 512)
        self.assertEqual(config["connections"], 3)
        self.assertEqual(config["max_p95"], 1.5)
        self.assertEqual(config["max_error_rate"], 2.5)
        self.assertEqual(config["step_duration"], 11.0)
        self.assertEqual(config["start_users"], 2)
        self.assertEqual(config["max_users"], 64)
        self.assertEqual(config["step_multiplier"], 3.0)
        self.assertIn("threads", config)
        self.assertIsNone(config["threads"])
        self.assertIs(config["read_body"], True)
        # Legacy top-level keys stay, with the same values.
        self.assertEqual(data["url"], config["url"])
        self.assertEqual(data["max_error_rate"], 2.5)
        self.assertEqual(data["max_p95"], 1.5)
        self.assertEqual(data["step_duration"], 11.0)

    def test_url_host_matches_the_single_run_writer(self):
        from pywrkr.config import BenchmarkConfig
        from pywrkr.reporting import _config_snapshot

        for url, expected in (
            ("http://[::1]:18471/", "[::1]:18471"),
            ("http://User:pw@Example.TEST:9/x", "Example.TEST:9"),
            ("http://example.test/", "example.test"),
            ("/just/a/path", None),
        ):
            with self.subTest(url=url):
                af = AutofindConfig(url=url, json_output="unused")
                with tempfile.TemporaryDirectory() as d:
                    af.json_output = str(pathlib.Path(d) / "af.json")
                    _write_autofind_json(af, [], None)
                    written = json.loads(pathlib.Path(af.json_output).read_text())
                self.assertEqual(written["config"]["url_host"], expected)
                self.assertEqual(
                    _config_snapshot(BenchmarkConfig(url=url), 1)["url_host"], expected
                )

    def test_url_in_config_is_redacted_like_everywhere_else(self):
        config = self._write()["config"]
        self.assertNotIn("secret", config["url"])
        self.assertIn("<redacted>", config["url"])

    def test_tags_are_written(self):
        data = self._write(tags={"env": "qa", "build": "42"})
        self.assertEqual(data["tags"], {"env": "qa", "build": "42"})

    def test_no_tags_is_still_an_empty_object(self):
        self.assertEqual(self._write()["tags"], {})

    def test_existing_keys_are_unchanged(self):
        data = self._write()
        self.assertEqual(data["max_sustainable_users"], 4)
        self.assertEqual(len(data["steps"]), 2)
        self.assertEqual(data["steps"][0]["users"], 2)
        self.assertEqual(data["started_at"], "2026-12-16T00:00:00+00:00")
        self.assertFalse(data["interrupted"])

    def test_config_and_top_level_share_their_header_keys(self):
        """Same header keys as a single-run file, so a consumer needs one path."""
        data = self._write()
        single_run_header = {"schema_version", "pywrkr_version", "started_at", "config", "tags"}
        self.assertLessEqual(single_run_header, set(data))
