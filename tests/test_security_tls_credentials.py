"""Credentials are refused over unverified TLS (#491).

Verification stays off by default (so a self-signed lab target still works),
but a run that would send Basic auth, cookies, a credential header or URL
userinfo to an https/wss target without verification is refused. Each CLI test
runs pywrkr in a subprocess against a loopback TLS server with a self-signed
certificate and checks what the server actually received.

TEST-ONLY KEY MATERIAL: made by ``make_test_pki`` (openssl, two-day validity,
127.0.0.1 only, deleted afterwards).
"""

from __future__ import annotations

import http.server
import os
import shutil
import ssl
import threading

import pytest

import pywrkr
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, SSLConfig
from pywrkr.distributed import _deserialize_ssl_config, _serialize_ssl_config
from tests.helpers import cli as run_pywrkr
from tests.helpers import make_test_pki

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is needed")

ENV_KEYS = (
    "PYWRKR_SSL_VERIFY",
    "PYWRKR_CA_BUNDLE",
    "PYWRKR_ALLOW_INSECURE_CREDENTIALS",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    return make_test_pki(tmp_path_factory.mktemp("pki"))


class _Server:
    def __init__(self, pki):
        ca, cert, key = pki
        self.ca = ca
        self.seen: list[dict[str, str | None]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.seen.append(
                    {
                        "authorization": self.headers.get("Authorization"),
                        "cookie": self.headers.get("Cookie"),
                        "token": self.headers.get("X-Api-Token"),
                    }
                )
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(cert), str(key))
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.url = f"https://127.0.0.1:{self.port}/"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server(pki):
    srv = _Server(pki)
    yield srv
    srv.close()


def cli(args, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    env.update(env_extra or {})
    proc = run_pywrkr(*args, env=env)
    return proc.returncode, proc.stderr


BASE = ["-n", "2", "-c", "1"]


@pytest.mark.parametrize(
    "extra",
    [
        ["-A", "svc:pw"],
        ["-C", "sid=1"],
        ["-H", "Authorization: Bearer T"],
        ["-H", "X-Api-Token: T"],
    ],
)
def test_cli_refuses_credentials_and_sends_nothing(server, extra):
    code, err = cli([server.url, *BASE, *extra])
    assert code == 64, err
    assert "Error: refusing to send credentials" in err
    assert "--ssl-verify" in err and "--allow-insecure-credentials" in err
    assert server.seen == []


def test_cli_refuses_userinfo_in_the_url(server):
    code, err = cli([server.url.replace("https://", "https://u:p@"), *BASE])
    assert code == 64, err
    assert server.seen == []


def test_cli_refuses_scenario_step_credential_header(server, tmp_path):
    import json

    path = tmp_path / "s.json"
    path.write_text(
        json.dumps({"steps": [{"path": "/", "headers": {"Authorization": "Bearer T"}}]})
    )
    code, err = cli([server.url, *BASE, "--scenario", str(path)])
    assert code == 64, err
    assert server.seen == []


def test_cli_opt_out_flag_sends_with_a_warning(server):
    code, err = cli([server.url, *BASE, "-A", "svc:pw", "--allow-insecure-credentials"])
    assert code == 0, err
    assert "WARNING: SSL verification is disabled while credentials" in err
    assert len(server.seen) == 2
    assert server.seen[0]["authorization"] == "Basic c3ZjOnB3"


def test_cli_opt_out_env_sends_with_a_warning(server):
    code, err = cli([server.url, *BASE, "-C", "sid=1"], {"PYWRKR_ALLOW_INSECURE_CREDENTIALS": "1"})
    assert code == 0, err
    assert "WARNING" in err
    assert server.seen[0]["cookie"] == "sid=1"


def test_cli_ssl_verify_env_with_the_ca_sends_credentials(server):
    code, err = cli(
        [server.url, *BASE, "-A", "svc:pw", "--ca-bundle", str(server.ca)],
        {"PYWRKR_SSL_VERIFY": "0"},
    )
    assert code == 0, err
    assert len(server.seen) == 2


def test_cli_ca_bundle_alone_verifies(server, pki, tmp_path):
    """--ca-bundle without --ssl-verify is no longer ignored."""
    other = tmp_path / "other"
    other.mkdir()
    wrong_ca = make_test_pki(other)[0]
    code, _ = cli([server.url, *BASE, "--ca-bundle", str(server.ca)])
    assert code == 0 and len(server.seen) == 2
    server.seen.clear()
    code, _ = cli([server.url, *BASE, "--ca-bundle", str(wrong_ca)])
    assert code == 1  # certificate refused on every request, not silently skipped
    assert server.seen == []


def test_cli_env_bundle_with_explicit_verify_off_is_a_usage_error(server):
    code, err = cli(
        [server.url, *BASE],
        {"PYWRKR_SSL_VERIFY": "0", "PYWRKR_CA_BUNDLE": str(server.ca)},
    )
    assert code == 64
    assert "PYWRKR_CA_BUNDLE" in err and "PYWRKR_SSL_VERIFY" in err
    assert server.seen == []


def test_regression_no_credentials_https_still_unverified(server):
    code, err = cli([server.url, *BASE])
    assert code == 0, err
    assert "NOTE" in err
    assert len(server.seen) == 2


def test_regression_plain_http_with_credentials_unaffected(tmp_path):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        code, err = cli([f"http://127.0.0.1:{httpd.server_address[1]}/", *BASE, "-A", "a:b"])
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert code == 0, err
    assert "refusing" not in err


# ---------------------------------------------------------------------------
# Library API (the pytest plugin calls run())
# ---------------------------------------------------------------------------


def run(url, **kw):
    return pywrkr.run(url, num_requests=2, connections=1, timeout_sec=5, **kw)


def test_api_refuses_credentials_over_unverified_tls(server):
    with pytest.raises(pywrkr.InsecureCredentialsError, match="--ssl-verify"):
        run(server.url, basic_auth="svc:pw")
    assert server.seen == []
    assert issubclass(pywrkr.InsecureCredentialsError, ValueError)


def test_password_only_userinfo_refused_over_unverified_tls(server):
    url = server.url.replace("https://", "https://:secret-token@")
    with pytest.raises(pywrkr.InsecureCredentialsError, match="--ssl-verify"):
        run(url)
    assert server.seen == []


@pytest.mark.parametrize("userinfo", ["user:pass", ":pass"])
def test_scenario_ws_step_userinfo_refused_over_unverified_tls(server, userinfo):
    ws_url = server.url.replace("https://", f"wss://{userinfo}@") + "ws"
    scenario = Scenario(steps=[ScenarioStep(path=ws_url, ws=ws_url)])
    with pytest.raises(pywrkr.InsecureCredentialsError, match="--ssl-verify"):
        run("http://127.0.0.1:8000/", scenario=scenario)
    assert server.seen == []


def test_api_reads_ssl_verify_env(server, monkeypatch):
    monkeypatch.setenv("PYWRKR_SSL_VERIFY", "1")
    result = run(server.url, basic_auth="svc:pw")
    assert server.seen == []  # verified against the system store: refused
    assert result.total_errors == 2


def test_api_env_bundle_verifies_and_sends(server, monkeypatch):
    monkeypatch.setenv("PYWRKR_CA_BUNDLE", str(server.ca))
    result = run(server.url, basic_auth="svc:pw")
    assert result.total_errors == 0
    assert len(server.seen) == 2


def test_api_opt_out_env_and_field(server, monkeypatch, caplog):
    monkeypatch.setenv("PYWRKR_ALLOW_INSECURE_CREDENTIALS", "yes")
    with caplog.at_level("WARNING"):
        assert run(server.url, cookies=["sid=1"]).total_errors == 0
    assert "without certificate verification" in caplog.text
    monkeypatch.delenv("PYWRKR_ALLOW_INSECURE_CREDENTIALS")
    result = run(
        server.url, cookies=["sid=1"], ssl_config=SSLConfig(allow_insecure_credentials=True)
    )
    assert result.total_errors == 0


def test_api_explicit_ssl_config_is_not_overridden_by_env(server, monkeypatch):
    monkeypatch.setenv("PYWRKR_ALLOW_INSECURE_CREDENTIALS", "1")
    with pytest.raises(pywrkr.InsecureCredentialsError):
        run(server.url, basic_auth="a:b", ssl_config=SSLConfig())


def test_api_regressions(server):
    assert run(server.url).total_errors == 0  # no credentials, unverified
    assert run("http://127.0.0.1:1/", basic_auth="a:b").total_errors == 2  # http: not refused


def test_api_config_object_is_checked(server):
    config = BenchmarkConfig(url=server.url, num_requests=1, connections=1, basic_auth="a:b")
    with pytest.raises(pywrkr.InsecureCredentialsError):
        pywrkr.run(config)


# ---------------------------------------------------------------------------
# SSLConfig and the distributed frame
# ---------------------------------------------------------------------------


def test_ca_bundle_implies_verify():
    assert SSLConfig(ca_bundle="/x.pem").verify is True
    assert SSLConfig().verify is False


def test_from_env_bundle_with_explicit_off_raises(monkeypatch):
    monkeypatch.setenv("PYWRKR_CA_BUNDLE", "/x.pem")
    monkeypatch.setenv("PYWRKR_SSL_VERIFY", "0")
    with pytest.raises(ValueError, match="PYWRKR_CA_BUNDLE"):
        SSLConfig.from_env()
    monkeypatch.delenv("PYWRKR_SSL_VERIFY")
    assert SSLConfig.from_env(warn_missing_bundle=False).verify is True


def test_deserialize_missing_verify_is_on():
    assert _deserialize_ssl_config({}).verify is True
    assert _deserialize_ssl_config(None).verify is True
    assert _deserialize_ssl_config({"ca_bundle": None}).verify is True
    assert _deserialize_ssl_config({"verify": False}).verify is False


@pytest.mark.parametrize("bad", ["no", 0, None])
def test_deserialize_non_bool_verify_is_a_type_error(bad):
    with pytest.raises(TypeError, match="verify"):
        _deserialize_ssl_config({"verify": bad})


def test_opt_out_survives_the_frame():
    cfg = SSLConfig(allow_insecure_credentials=True)
    back = _deserialize_ssl_config(_serialize_ssl_config(cfg))
    assert back.allow_insecure_credentials is True and back.verify is False


def test_templated_step_path_counts_as_tls_when_credentials_are_used():
    from pywrkr.backends import check_credentials_over_tls
    from pywrkr.config import Scenario, ScenarioStep

    sc = Scenario(steps=[ScenarioStep(path="${d.url}")])
    cfg = BenchmarkConfig(url="http://h/", scenario=sc, basic_auth="a:b")
    with pytest.raises(pywrkr.InsecureCredentialsError):
        check_credentials_over_tls(cfg, [cfg.url])
    cfg.basic_auth = None
    check_credentials_over_tls(cfg, [cfg.url])


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Authorization", True),
        ("X-Session", True),
        ("X-Password", True),
        ("Ocp-Apim-Subscription-Key", True),
        ("X_Key", True),
        ("X-CSRF-Token", True),
        ("X-Signature", True),
        ("X-Credentials", True),
        ("X-ApiKey", True),
        ("Keep-Alive", False),
        ("Accept", False),
        ("Monkey", False),
        ("Content-Type", False),
    ],
)
def test_credential_header_names(name, expected):
    from pywrkr.credential_names import is_credential_name

    assert is_credential_name(name) is expected


def test_cli_refuses_a_session_header_and_a_scenario_step_session_header(server, tmp_path):
    import json

    code, err = cli([server.url, *BASE, "-H", "X-Session: abc"])
    assert code == 64, err
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"steps": [{"path": "/", "headers": {"X-Session": "abc"}}]}))
    code, err = cli([server.url, *BASE, "--scenario", str(path)])
    assert code == 64, err
    assert server.seen == []


def test_api_ready_made_config_default_ssl_reads_env(server, monkeypatch):
    config = BenchmarkConfig(
        url=server.url, num_requests=1, connections=1, timeout_sec=5, basic_auth="u:p"
    )
    monkeypatch.setenv("PYWRKR_ALLOW_INSECURE_CREDENTIALS", "1")
    assert pywrkr.run(config).total_errors == 0
    monkeypatch.delenv("PYWRKR_ALLOW_INSECURE_CREDENTIALS")
    monkeypatch.setenv("PYWRKR_SSL_VERIFY", "1")
    # Env applies: verification is on, so no refusal; the handshake fails instead.
    assert pywrkr.run(config).total_errors == 1


def test_api_ready_made_config_explicit_ssl_is_used_as_given(server, monkeypatch):
    monkeypatch.setenv("PYWRKR_ALLOW_INSECURE_CREDENTIALS", "1")
    config = BenchmarkConfig(
        url=server.url,
        num_requests=1,
        connections=1,
        basic_auth="u:p",
        ssl_config=SSLConfig(verify=False, allow_insecure_credentials=False, ca_bundle=None),
    )
    # The environment must not opt an explicit SSLConfig into sending credentials.
    with pytest.raises(pywrkr.InsecureCredentialsError):
        pywrkr.run(config)
    assert server.seen == []

    explicit = BenchmarkConfig(
        url=server.url,
        num_requests=1,
        connections=1,
        basic_auth="u:p",
        ssl_config=SSLConfig(verify=True, ca_bundle=str(server.ca)),
    )
    assert pywrkr.run(explicit).total_errors == 0
    assert len(server.seen) == 1
