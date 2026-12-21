"""#484: the multi-region pipeline must not build HCL from build parameters.

Build parameters were interpolated into ``jenkins.auto.tfvars``, so a quote or
newline in one of them added or replaced Terraform variables that the Validate
stage never saw. Parameters are now checked by ``validate_parameters.py`` and
the variables are written as JSON.
"""

from __future__ import annotations

import importlib.util
import io
import ipaddress
import pathlib
import re
import socket
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_JENKINSFILE = _ROOT / "infra" / "multi-region" / "jenkins" / "Jenkinsfile"
_VARIABLES = _ROOT / "infra" / "multi-region" / "terraform" / "variables.tf"
_SCRIPT = _ROOT / "infra" / "multi-region" / "jenkins" / "validate_parameters.py"

_PUBLIC = "93.184.216.34"


def _load_script():
    """Load the script by path; None while it does not exist."""
    if not _SCRIPT.exists():
        return None
    spec = importlib.util.spec_from_file_location("validate_parameters", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _defaults() -> dict[str, str]:
    """The pipeline's own default values for its string parameters."""
    text = _JENKINSFILE.read_text()
    found = dict(re.findall(r"string\(name: '(\w+)', defaultValue: '([^']*)'", text))
    assert "TARGET_URL" in found, "could not read the pipeline's parameters"
    return found


def _resolves_to(*addresses: str):
    """Stub getaddrinfo so that no test touches DNS.

    An IP literal resolves to itself, as it does for real; any other name to
    *addresses*.
    """

    def fake(host, port, *args, **kwargs):
        try:
            ipaddress.ip_address(host)
            found: tuple[str, ...] = (host,)
        except ValueError:
            found = addresses
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, 0)) for addr in found]

    return patch.object(socket, "getaddrinfo", side_effect=fake)


def _run(**overrides: str) -> tuple[int, str]:
    """Run main() on the pipeline defaults plus *overrides*, with public DNS."""
    module = _load_script()
    if module is None:
        raise AssertionError(f"{_SCRIPT} does not exist")
    env = _defaults()
    env.update(overrides)
    err = io.StringIO()
    with _resolves_to(_PUBLIC), redirect_stderr(err):
        status = module.main(env)
    return status, err.getvalue()


class TestPipelineText(unittest.TestCase):
    def setUp(self):
        self.pipeline = _JENKINSFILE.read_text()

    def test_tfvars_are_serialized_as_json(self):
        self.assertIn("jenkins.auto.tfvars.json", self.pipeline)
        self.assertIn("JsonOutput.toJson(", self.pipeline)
        for call in re.findall(r"writeFile[^\n]*", self.pipeline):
            self.assertNotRegex(call, r'\.tfvars"', "a writeFile still names an HCL tfvars file")

    def test_no_parameter_is_interpolated_into_hcl(self):
        self.assertNotRegex(
            self.pipeline, r'(?m)^\s*"?[a-z_]+"?\s*=\s*"?\$\{params\.', "HCL built from params"
        )

    def test_validation_script_runs_before_terraform(self):
        call = re.search(r"sh\([^\n]*'[^'\n]*validate_parameters\.py[^'\n]*'", self.pipeline)
        self.assertIsNotNone(call, "validate_parameters.py is not run in a single-quoted sh script")
        assert call
        self.assertLess(call.start(), self.pipeline.index("aws ssm describe-parameters"))
        self.assertLess(call.start(), self.pipeline.index("terraform init"))

    def test_the_substring_gate_is_gone(self):
        self.assertNotIn("isInternal", self.pipeline)

    def test_internal_hosts_come_from_the_environment_block_not_a_parameter(self):
        self.assertNotRegex(self.pipeline, r"(string|choice)\(name: 'INTERNAL_TARGET_HOSTS'")
        environment = self.pipeline[
            self.pipeline.index("environment {") : self.pipeline.index("stages {")
        ]
        self.assertIn("INTERNAL_TARGET_HOSTS", environment)

    def test_a_leftover_hcl_tfvars_file_is_removed(self):
        self.assertRegex(self.pipeline, r"rm -f [^\n]*jenkins\.auto\.tfvars[\"']")

    def test_duration_cap_is_enforced_by_terraform(self):
        text = _VARIABLES.read_text()
        block = text[text.index('variable "test_duration"') :]
        block = block[: block.index("\n}\n")]
        self.assertIn("var.max_duration_seconds", block)


class TestValidateParameters(unittest.TestCase):
    def test_validate_parameters_rejects(self):
        cases = {
            "USERS": ["10\nmax_workers_per_region = 1000", "10\n", "-1", "1e3", ""],
            "MASTER_CPU": ["1024\n worker_count = 40", "1000", "1024 }"],
            "TEST_DURATION": ["301", "0", "60.5"],
            "WORKER_COUNT_PER_REGION": ["11", "0"],
            "CONNECTIONS": ["0"],
            "THRESHOLDS": ["-x", "p95 < 500ms,--fail", "p95 < 1\nx"],
            "SCENARIO_FILE": ["/scenarios/../etc/passwd", "scenarios/a.json", "/etc/passwd"],
            "CONFIRM_PRODUCTION_TARGET": ["Yes", "true", ""],
            "WORKER_MEMORY": ["511", "122881", "2048\n }"],
            "TARGET_URL": [
                'https://example.com" /*',
                "http://169.254.170.2/",
                "http://10.0.0.1/",
                "https://example.com/\nx",
                "https://example.com/ x",
                "https://exa<mple.com/",
                "ftp://example.com/",
            ],
            "OTEL_ENDPOINT": ["http://10.0.0.1:4318", 'http://a.example.org/"'],
            "PROM_REMOTE_WRITE": ["http://169.254.169.254/", "http://a.example.org/\n"],
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    status, err = _run(**{name: value})
                    self.assertEqual(status, 1, err)
                    self.assertIn(f"{name}:", err)

    def test_production_gate_compares_the_host(self):
        for url in ("https://shop10.com/", "https://victim.test/?x=example.com"):
            with self.subTest(url=url, confirm="no"):
                status, err = _run(TARGET_URL=url, CONFIRM_PRODUCTION_TARGET="no")
                self.assertEqual(status, 1, err)
                self.assertIn("CONFIRM_PRODUCTION_TARGET", err)
            with self.subTest(url=url, confirm="yes"):
                status, err = _run(TARGET_URL=url, CONFIRM_PRODUCTION_TARGET="yes")
                self.assertEqual(status, 0, err)

    def test_validate_parameters_accepts(self):
        for overrides in (
            {},
            {"SCENARIO_FILE": "/scenarios/api-flow.json"},
            {"THRESHOLDS": "step:Step 1: GET /x:p95 < 500ms"},
            {"THRESHOLDS": ""},
            {"OTEL_ENDPOINT": "https://otel.example.org:4318"},
            {"MASTER_CPU": "16384", "TEST_DURATION": "300", "WORKER_COUNT_PER_REGION": "10"},
            {"TARGET_URL": "http://svc.internal/", "INTERNAL_TARGET_HOSTS": "svc.internal"},
        ):
            with self.subTest(overrides=overrides):
                status, err = _run(**overrides)
                self.assertEqual(status, 0, err)

    def test_an_allowlisted_internal_host_skips_the_address_check_and_confirmation(self):
        module = _load_script()
        assert module is not None
        env = _defaults()
        env.update(
            TARGET_URL="http://svc.internal:8080/x",
            OTEL_ENDPOINT="http://collector.internal:4318",
            INTERNAL_TARGET_HOSTS=" Svc.Internal , collector.internal ",
            CONFIRM_PRODUCTION_TARGET="no",
        )
        err = io.StringIO()
        with _resolves_to("10.0.0.5"), redirect_stderr(err):
            self.assertEqual(module.main(env), 0, err.getvalue())

    def test_a_private_host_that_is_not_listed_is_refused(self):
        module = _load_script()
        assert module is not None
        env = _defaults()
        env.update(TARGET_URL="http://svc.internal/", INTERNAL_TARGET_HOSTS="other.internal")
        err = io.StringIO()
        with _resolves_to("10.0.0.5"), redirect_stderr(err):
            self.assertEqual(module.main(env), 1)
        self.assertIn("TARGET_URL:", err.getvalue())

    def test_the_allowlist_matches_whole_host_names(self):
        module = _load_script()
        assert module is not None
        env = _defaults()
        env.update(TARGET_URL="http://evil.svc.internal/", INTERNAL_TARGET_HOSTS="svc.internal")
        err = io.StringIO()
        with _resolves_to("10.0.0.5"), redirect_stderr(err):
            self.assertEqual(module.main(env), 1)

    def test_every_problem_is_reported_and_values_are_not_echoed(self):
        status, err = _run(USERS="10\nsecret = 1", MASTER_CPU="1000")
        self.assertEqual(status, 1)
        self.assertIn("USERS:", err)
        self.assertIn("MASTER_CPU:", err)
        self.assertNotIn("secret", err)

    def test_a_value_that_overflows_a_groovy_int_is_refused(self):
        status, err = _run(USERS="99999999999")
        self.assertEqual(status, 1)
        self.assertIn("USERS:", err)


if __name__ == "__main__":
    unittest.main()
