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
        config = self._write()["config"]
        self.assertEqual(config["mode"], "autofind")
        self.assertEqual(config["url_host"], "example.test:8080")
        for key in (
            "connections",
            "keep_alive",
            "timeout_sec",
            "start_users",
            "max_users",
            "step_multiplier",
            "step_duration",
            "max_error_rate",
            "max_p95",
        ):
            self.assertIn(key, config)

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
        self.assertTrue(single_run_header <= set(data))
