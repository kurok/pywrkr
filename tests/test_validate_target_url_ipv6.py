"""Regression tests for malformed IPv6 URLs in the Jenkins TARGET_URL guard."""

from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys

import pytest

SCRIPT = (
    pathlib.Path(__file__).resolve().parents[1] / "infra" / "jenkins" / "validate_target_url.py"
)
_spec = importlib.util.spec_from_file_location("validate_target_url", SCRIPT)
assert _spec and _spec.loader
validate_target_url = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(validate_target_url)


def test_malformed_ipv6_urls_raise_rejected() -> None:
    for url in ("http://[::1:bad/", "http://[::1/", "http://::1]/"):
        with pytest.raises(validate_target_url.Rejected, match="is not a valid URL"):
            validate_target_url.validate(url)


def test_malformed_ipv6_url_is_rejected_cleanly_without_traceback() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "http://[::1:bad/"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 1, f"rc={proc.returncode}, stderr={proc.stderr!r}"
    assert "Traceback" not in proc.stderr, f"unexpected traceback:\n{proc.stderr}"
    assert "TARGET_URL rejected:" in proc.stderr


def test_control_bad_scheme_is_rejected_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "ftp://example.com/"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 1
    assert "Traceback" not in proc.stderr
    assert "TARGET_URL rejected:" in proc.stderr
