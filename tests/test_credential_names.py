"""One credential name gets one answer everywhere (#708)."""

import json
import logging

import pytest

import pywrkr
from pywrkr.backends import check_credentials_over_tls
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep
from pywrkr.har_import import HarImportConfig, convert_har

CREDENTIALS = [
    "Authorization",
    "Authentication",
    "Proxy-Authorization",
    "Cookie",
    "X-Auth",
    "X-Auth-Token",
    "X-Auth-User",
    "OAuth",
    "X-JWT",
    "Cf-Access-Jwt-Assertion",
    "X-Goog-Iap-Jwt-Assertion",
    "OK-ACCESS-PASSPHRASE",
    "X-Pass",
    "X-Pwd",
    "X-Sid",
    "X-OTP",
    "X-Bearer",
    "X-Sig",
    "X-Access-Key-Id",
    "X-Session",
    "X-Authentication",
    "X-CSRF",
    "X-XSRF",
    "X-Credentials",
    "Ocp-Apim-Subscription-Key",
    "X-Author-Token",
]
ORDINARY = [
    "Accept",
    "Content-Type",
    "Keep-Alive",
    "Idempotency-Key",
    "X-Partition-Key",
    "X-Cache-Key",
    "X-Author",
    "X-Author-Id",
    "X-Authority",
    "X-Request-Id",
    "X-Correlation-Id",
    "Monkey",
]
NAMES = [(name, True) for name in CREDENTIALS] + [(name, False) for name in ORDINARY]


def _refused(config: BenchmarkConfig) -> bool:
    try:
        check_credentials_over_tls(config, [config.url])
    except pywrkr.InsecureCredentialsError:
        return True
    return False


@pytest.mark.parametrize(("name", "expected"), NAMES)
def test_the_tls_check(name, expected):
    url = "https://127.0.0.1/"
    step = ScenarioStep(path="/", headers={name: "v"})
    assert _refused(BenchmarkConfig(url=url, headers={name: "v"})) is expected
    assert _refused(BenchmarkConfig(url=url, scenario=Scenario(steps=[step]))) is expected


@pytest.mark.parametrize(("name", "expected"), NAMES)
def test_the_import_warning(name, expected, tmp_path, caplog):
    request = {
        "method": "GET",
        "url": "https://x.test/",
        "headers": [{"name": name, "value": "S3CRET"}],
    }
    har = tmp_path / "r.har"
    har.write_text(json.dumps({"log": {"entries": [{"request": request, "response": {}}]}}))
    with caplog.at_level(logging.WARNING):
        convert_har(str(har), config=HarImportConfig(preserve_headers=True, skip_headers=[]))
    assert (f"contains headers {name}," in caplog.text) is expected
    assert "S3CRET" not in caplog.text
