#!/usr/bin/env python3
"""Check the multi-region pipeline's build parameters before anything uses them.

Jenkins exports every build parameter as an environment variable, so this
script reads ``os.environ`` and no parameter is ever part of script text.
It prints one line per problem to stderr, in the form ``<NAME>: <reason>``
(never the value, which may hold control characters), and exits 1 if there is
any, else 0.

The values reach Terraform as JSON (``jenkins.auto.tfvars.json``), so the
checks here are about limits and about what the Fargate tasks may be pointed
at, not about quoting. They live in a script rather than in Groovy so that
they have unit tests (tests/test_security_multi_region_params.py).

``INTERNAL_TARGET_HOSTS`` (a comma-separated list of exact host names, set in
the Jenkinsfile's ``environment`` block and never a build parameter) names the
internal hosts that may be targeted: they skip the address check and the
production confirmation. Every other host must resolve to public addresses
only (``infra/jenkins/validate_target_url.py``).
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import re
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

_VALIDATOR = pathlib.Path(__file__).resolve().parents[2] / "jenkins" / "validate_target_url.py"

_INT_MAX = 2**31 - 1  # Groovy's String.toInteger()
# The Jenkinsfile deploys two availability zones per region, and Terraform allows
# two workers in each (the "regions" variable).
_MAX_WORKERS = 4
# Fargate's task sizes: CPU units, and the memory in MiB that each can have.
_FARGATE_MEMORY = {
    "256": (512, 1024, 2048),
    "512": range(1024, 4096 + 1, 1024),
    "1024": range(2048, 8192 + 1, 1024),
    "2048": range(4096, 16384 + 1, 1024),
    "4096": range(8192, 30720 + 1, 1024),
    "8192": range(16384, 61440 + 1, 4096),
    "16384": range(32768, 122880 + 1, 8192),
}
_SCENARIO = re.compile(r"/scenarios/[A-Za-z0-9._/-]+")
_DIGITS = re.compile(r"[0-9]+")
_DEFAULT_PRODUCTION_HOST = "example.com"


def _load_validator():
    """Load validate_target_url.py by path; it is shared, not copied."""
    spec = importlib.util.spec_from_file_location("validate_target_url", _VALIDATOR)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_VALIDATOR}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _integer(value: str, low: int, high: int) -> str | None:
    """A reason when *value* is not a decimal integer in [low, high]."""
    if not _DIGITS.fullmatch(value):
        return "must be a whole number made of digits only"
    # Length first: int() on thousands of digits raises ValueError.
    if len(value) > 10 or int(value) > _INT_MAX:
        return f"must be at most {_INT_MAX}"
    if not low <= int(value) <= high:
        return f"must be between {low} and {high}"
    return None


def _has_control(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _url_text_problem(value: str) -> str | None:
    """Checked before parsing: urlsplit drops newlines and tabs without a word."""
    for ch in value:
        if ch.isspace() or unicodedata.category(ch) == "Cc":
            return "must not contain whitespace or control characters"
        if ch in '"<>\\':
            return "must not contain '\"', '<', '>' or a backslash"
    return None


def _hostname(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def _allowlist(raw: str) -> frozenset[str]:
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


def _url_problem(value: str, allowed: frozenset[str], validator) -> str | None:
    """A fixed reason (never the value, which may carry a credential) or None.

    Scheme, userinfo and host are checked for every URL. The allowlist skips
    only the address check.
    """
    reason = _url_text_problem(value)
    if reason:
        return reason
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        return "is not a valid URL"
    if parts.scheme not in ("http", "https"):
        return "must be an http:// or https:// URL"
    if "@" in parts.netloc:
        return "must not carry user info (user:password@) before the host"
    if not host:
        return "must name a host"
    if host.lower() in allowed:
        # Named by the operator in the Jenkinsfile, not by the build user.
        return None
    try:
        validator.validate(value)
    except validator.Rejected as exc:
        if "does not resolve" in str(exc):
            return "host does not resolve"
        return (
            "host resolves to a non-public address; list the host in "
            "INTERNAL_TARGET_HOSTS to allow it"
        )
    except ValueError:
        return "is not a valid URL"
    return None


def _check_url(
    name: str, value: str, allowed: frozenset[str], problems: list[str], validator
) -> bool:
    """Check one URL parameter. True when it is acceptable."""
    reason = _url_problem(value, allowed, validator)
    if reason:
        problems.append(f"{name}: {reason}")
        return False
    return True


def deny_private_targets(env: Mapping[str, str]) -> bool:
    """False only when the TARGET_URL host is on the allowlist."""
    host = _hostname(env.get("TARGET_URL", ""))
    return host is None or host not in _allowlist(env.get("INTERNAL_TARGET_HOSTS", ""))


def check(env: Mapping[str, str]) -> list[str]:
    """Every problem with the parameters in *env*, as ``<NAME>: <reason>`` lines."""
    problems: list[str] = []

    def get(name: str) -> str:
        return env.get(name, "")

    def number(name: str, low: int, high: int = _INT_MAX) -> bool:
        reason = _integer(get(name), low, high)
        if reason:
            problems.append(f"{name}: {reason}")
        return reason is None

    number("TEST_DURATION", 1, 300)
    number("WORKER_COUNT_PER_REGION", 1, _MAX_WORKERS)
    number("USERS", 0)
    number("RATE", 0)
    number("CONNECTIONS", 1)
    for role in ("MASTER", "WORKER"):
        is_size = number(f"{role}_MEMORY", 512, 122880)
        sizes = _FARGATE_MEMORY.get(get(f"{role}_CPU"))
        if sizes is None:
            problems.append(f"{role}_CPU: must be one of {', '.join(_FARGATE_MEMORY)}")
        elif is_size and int(get(f"{role}_MEMORY")) not in sizes:
            if isinstance(sizes, range):
                shown = f"{sizes[0]} to {sizes[-1]} in steps of {sizes.step}"
            else:
                shown = "512, 1024 or 2048"
            problems.append(f"{role}_MEMORY: must be {shown} for this {role}_CPU")

    thresholds = get("THRESHOLDS")
    if _has_control(thresholds):
        problems.append("THRESHOLDS: must not contain control characters")
    elif any(item.strip().startswith("-") for item in thresholds.split(",")):
        problems.append("THRESHOLDS: an item must not start with '-'")

    scenario = get("SCENARIO_FILE")
    if scenario and (not _SCENARIO.fullmatch(scenario) or ".." in scenario):
        problems.append("SCENARIO_FILE: must be empty or /scenarios/ followed by a plain path")

    confirm = get("CONFIRM_PRODUCTION_TARGET")
    if confirm not in ("yes", "no"):
        problems.append("CONFIRM_PRODUCTION_TARGET: must be 'yes' or 'no'")

    allowed = _allowlist(get("INTERNAL_TARGET_HOSTS"))
    validator = _load_validator()
    target = get("TARGET_URL")
    if _check_url("TARGET_URL", target, allowed, problems, validator):
        host = _hostname(target)
        # The host, parsed: "shop10.com" and "?x=example.com" are not exempt.
        if host not in allowed and host != _DEFAULT_PRODUCTION_HOST and confirm != "yes":
            problems.append(
                "CONFIRM_PRODUCTION_TARGET: must be 'yes' for any target other than "
                f"{_DEFAULT_PRODUCTION_HOST} or a host in INTERNAL_TARGET_HOSTS"
            )
    for name in ("OTEL_ENDPOINT", "PROM_REMOTE_WRITE"):
        if get(name):
            _check_url(name, get(name), allowed, problems, validator)
    return problems


def main(env: Mapping[str, str] | None = None, argv: Sequence[str] = ()) -> int:
    source = os.environ if env is None else env
    if "--deny-private-targets" in argv:
        # For the Jenkinsfile: the value of the pywrkr guard for this build.
        print("true" if deny_private_targets(source) else "false")
        return 0
    problems = check(source)
    for line in problems:
        print(line, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(argv=sys.argv[1:]))
