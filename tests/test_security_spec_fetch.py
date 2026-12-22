"""The ``openapi-import`` spec fetch is hardened (#492).

Before: the fetch ignored ``PYWRKR_SSL_VERIFY`` / ``PYWRKR_CA_BUNDLE``, said
nothing about an unverified https host, followed redirects to ``http://`` and
``ftp://``, read a body of any size, and handed ``user:password@`` to
``http.client`` (a traceback that quoted the password).

TLS verification stays off by default (the maintainer decision on #491), so the
CLI prints a note instead of refusing. Credentials in the spec URL are
credentials, though: they are not sent over unverified TLS unless the lab
opt-out is set.

TEST-ONLY KEY MATERIAL: made by ``make_test_pki`` (openssl, two-day validity,
127.0.0.1 only, deleted afterwards). All servers listen on ephemeral loopback
ports.
"""

from __future__ import annotations

import base64
import http.server
import io
import json
import os
import shutil
import socket
import ssl
import subprocess  # nosec B404 - runs this interpreter with fixed arguments
import sys
import threading
from urllib.request import Request

import pytest

from pywrkr import openapi_import as oi
from pywrkr.config import SSLConfig
from pywrkr.openapi_import import SpecError, load_spec
from tests.test_tls import make_test_ca, make_test_pki

SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "t", "version": "1"},
    "paths": {"/x": {"get": {"responses": {"200": {"description": "ok"}}}}},
}
SPEC_BODY = json.dumps(SPEC).encode()
PASSWORD = "s3cr3t-example"

ENV_KEYS = (
    "PYWRKR_SSL_VERIFY",
    "PYWRKR_CA_BUNDLE",
    "PYWRKR_ALLOW_INSECURE_CREDENTIALS",
)

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is needed")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


class _Server:
    """A loopback server. ``routes`` maps a path to ``(status, headers, body)``."""

    def __init__(self, routes=None, pki=None):
        self.routes = routes or {}
        self.seen: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.seen.append(
                    {"path": self.path, "authorization": self.headers.get("Authorization")}
                )
                route = outer.routes.get(self.path)
                if callable(route):
                    route = route(self.path)
                status, headers, body = route or (404, {}, b"")
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.tls = pki is not None
        if pki is not None:
            _, cert, key = pki
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(str(cert), str(key))
            self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        scheme = "https" if self.tls else "http"
        self.base = f"{scheme}://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _ok(body=SPEC_BODY):
    return (200, {"Content-Type": "application/json"}, body)


@pytest.fixture
def servers():
    made: list[_Server] = []

    def make(routes=None, pki=None):
        srv = _Server(routes, pki)
        made.append(srv)
        return srv

    yield make
    for srv in made:
        srv.close()


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    directory = tmp_path_factory.mktemp("pki")
    result = make_test_pki(directory)
    return result, make_test_ca(directory, name="other-ca")


def cli(args, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    env.update(env_extra or {})
    proc = subprocess.run(  # nosec B603
        [sys.executable, "-m", "pywrkr", "openapi-import", *args],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


# ---------------------------------------------------------------------------
# TLS settings of the fetch
# ---------------------------------------------------------------------------


@needs_openssl
def test_default_fetches_and_prints_a_note_once(servers, pki, tmp_path):
    srv = servers({"/s.json": _ok()}, pki[0])
    out = tmp_path / "o.json"
    code, _, err = cli([f"{srv.base}/s.json", "-o", str(out)])
    assert code == 0, err
    assert out.exists()
    assert err.count("NOTE: the spec host's TLS certificate is not verified") == 1
    assert "--ssl-verify" in err and "PYWRKR_SSL_VERIFY=1" in err and "--ca-bundle" in err


@needs_openssl
def test_no_note_for_plain_http(servers, tmp_path):
    srv = servers({"/s.json": _ok()})
    code, _, err = cli([f"{srv.base}/s.json", "-o", str(tmp_path / "o.json")])
    assert code == 0, err
    assert "NOTE" not in err


@needs_openssl
def test_ssl_verify_from_the_environment_refuses_an_untrusted_certificate(servers, pki, tmp_path):
    srv = servers({"/s.json": _ok()}, pki[0])
    out = tmp_path / "o.json"
    code, _, err = cli([f"{srv.base}/s.json", "-o", str(out)], {"PYWRKR_SSL_VERIFY": "1"})
    assert code == 1, err
    assert "--ca-bundle" in err
    assert not out.exists()
    assert "NOTE" not in err


@needs_openssl
def test_ca_bundle_from_the_environment_is_used(servers, pki, tmp_path):
    (ca, _, _), other_ca = pki[0], pki[1]
    srv = servers({"/s.json": _ok()}, pki[0])
    url = f"{srv.base}/s.json"
    code, _, err = cli([url, "-o", str(tmp_path / "a.json")], {"PYWRKR_CA_BUNDLE": str(other_ca)})
    assert code == 1, err
    assert "--ca-bundle" in err
    code, _, err = cli([url, "-o", str(tmp_path / "b.json")], {"PYWRKR_CA_BUNDLE": str(ca)})
    assert code == 0, err
    assert (tmp_path / "b.json").exists()


@needs_openssl
def test_ca_bundle_flag_implies_verify(servers, pki, tmp_path):
    srv = servers({"/s.json": _ok()}, pki[0])
    code, _, err = cli(
        [f"{srv.base}/s.json", "--ca-bundle", str(pki[1]), "-o", str(tmp_path / "o.json")]
    )
    assert code == 1, err


# ---------------------------------------------------------------------------
# Redirects
# ---------------------------------------------------------------------------


@needs_openssl
def test_redirect_from_https_to_http_is_refused(servers, pki):
    plain = servers({"/s.json": _ok()})
    secure = servers({"/r": (302, {"Location": f"{plain.base}/s.json"}, b"")}, pki[0])
    with pytest.raises(SpecError) as exc:
        load_spec(f"{secure.base}/r", ssl_config=SSLConfig(verify=False))
    assert "https to http" in str(exc.value)
    assert plain.seen == []


def test_redirect_to_ftp_is_refused(servers):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.setblocking(False)
    try:
        port = listener.getsockname()[1]
        srv = servers({"/r": (302, {"Location": f"ftp://127.0.0.1:{port}/s.json"}, b"")})
        with pytest.raises(SpecError) as exc:
            load_spec(f"{srv.base}/r")
        assert "unsupported scheme" in str(exc.value)
        with pytest.raises(BlockingIOError):
            listener.accept()
    finally:
        listener.close()


@pytest.mark.parametrize(
    ("location", "diagnostic"),
    [
        ("http://example.test/spec", "https to http"),
        ("ftp://example.test/spec", "unsupported scheme"),
    ],
)
@pytest.mark.parametrize("close_fails", [False, True])
def test_refused_redirect_closes_response(location, diagnostic, close_fails):
    class RedirectResponse(io.BytesIO):
        def read(self, *args, **kwargs):
            pytest.fail("refused redirects must not read the response body")

        def close(self):
            super().close()
            if close_fails:
                raise OSError("error closing the response socket")

    request = Request("https://example.test/redirect")
    handler = oi._make_redirect_handler()()
    response = RedirectResponse(b"unused response body")
    try:
        with pytest.raises(SpecError, match=diagnostic):
            handler.redirect_request(request, response, 302, "Found", {}, location)
        assert response.closed
    finally:
        io.BytesIO.close(response)


def test_more_than_five_redirects_are_refused(servers):
    srv = servers({})
    srv.routes = {f"/h{i}": (302, {"Location": f"{srv.base}/h{i + 1}"}, b"") for i in range(30)}
    with pytest.raises(SpecError):
        load_spec(f"{srv.base}/h0")
    assert len(srv.seen) <= 6


def test_same_scheme_redirect_still_works(servers):
    target = servers({"/s.json": _ok()})
    srv = servers({"/r": (302, {"Location": f"{target.base}/s.json"}, b"")})
    assert load_spec(f"{srv.base}/r")["info"]["title"] == "t"


def test_local_file_is_unaffected(tmp_path):
    path = tmp_path / "s.json"
    path.write_bytes(SPEC_BODY)
    assert load_spec(str(path))["info"]["title"] == "t"


# ---------------------------------------------------------------------------
# Userinfo in the spec URL
# ---------------------------------------------------------------------------


def _basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_userinfo_is_sent_as_basic_auth(servers):
    srv = servers({"/s.json": _ok()})
    url = srv.base.replace("http://", "http://alice:p%40ss@") + "/s.json"
    assert load_spec(url)["info"]["title"] == "t"
    assert srv.seen[0]["authorization"] == _basic("alice", "p@ss")


def test_userinfo_is_not_forwarded_on_redirect(servers):
    target = servers({"/s.json": _ok()})
    srv = servers({"/r": (302, {"Location": f"{target.base}/s.json"}, b"")})
    url = srv.base.replace("http://", "http://alice:p%40ss@") + "/r"
    assert load_spec(url)["info"]["title"] == "t"
    assert srv.seen[0]["authorization"] == _basic("alice", "p@ss")
    assert target.seen[0]["authorization"] is None


@needs_openssl
def test_userinfo_over_unverified_https_is_refused(servers, pki, tmp_path):
    srv = servers({"/s.json": _ok()}, pki[0])
    url = srv.base.replace("https://", f"https://alice:{PASSWORD}@") + "/s.json"
    code, _, err = cli([url, "-o", str(tmp_path / "o.json")])
    assert code == 64, err
    assert "--ssl-verify" in err and "--allow-insecure-credentials" in err
    assert PASSWORD not in err
    assert srv.seen == []


@needs_openssl
def test_userinfo_over_https_with_the_opt_out_is_sent(servers, pki, tmp_path):
    srv = servers({"/s.json": _ok()}, pki[0])
    url = srv.base.replace("https://", "https://alice:p%40ss@") + "/s.json"
    code, _, err = cli([url, "-o", str(tmp_path / "a.json"), "--allow-insecure-credentials"])
    assert code == 0, err
    code, _, err = cli(
        [url, "-o", str(tmp_path / "b.json")], {"PYWRKR_ALLOW_INSECURE_CREDENTIALS": "1"}
    )
    assert code == 0, err
    assert [s["authorization"] for s in srv.seen] == [_basic("alice", "p@ss")] * 2


@needs_openssl
def test_userinfo_over_verified_https_is_sent(servers, pki, tmp_path):
    srv = servers({"/s.json": _ok()}, pki[0])
    url = srv.base.replace("https://", "https://alice:p%40ss@") + "/s.json"
    code, _, err = cli([url, "-o", str(tmp_path / "o.json")], {"PYWRKR_CA_BUNDLE": str(pki[0][0])})
    assert code == 0, err
    assert srv.seen[0]["authorization"] == _basic("alice", "p@ss")


@pytest.mark.parametrize(
    "case", ["no-port", "not-found", "not-json", "swagger-2", "bad-escape", "bad-port"]
)
def test_password_never_appears_in_errors(servers, case):
    srv = servers(
        {
            "/nf": (404, {}, b"missing"),
            "/nj": _ok(b"\x00 not: [json"),
            "/sw": _ok(json.dumps({"swagger": "2.0", "paths": {}}).encode()),
        }
    )
    user = f"alice:{PASSWORD}@"
    url = {
        "no-port": f"http://{user}127.0.0.1/s.json",
        "not-found": f"http://{user}127.0.0.1:{srv.port}/nf",
        "not-json": f"http://{user}127.0.0.1:{srv.port}/nj",
        "swagger-2": f"http://{user}127.0.0.1:{srv.port}/sw",
        "bad-escape": f"http://alice:{PASSWORD}%zz@127.0.0.1:{srv.port}/nf",
        "bad-port": f"http://{user}127.0.0.1:99999999/s.json",
    }[case]
    with pytest.raises(SpecError) as exc:
        load_spec(url)
    assert PASSWORD not in str(exc.value)
    assert PASSWORD not in repr(exc.value)


def test_manual_qa_no_traceback_and_no_password():
    code, _, err = cli([f"http://alice:{PASSWORD}@127.0.0.1:1/s.json"])
    assert code == 1
    assert PASSWORD not in err
    assert "Traceback" not in err
    assert "could not fetch the spec" in err


def test_no_port_userinfo_gives_a_clean_error_and_no_traceback():
    # Nothing listens here; the point is the exit code and the text.
    code, _, err = cli([f"http://alice:{PASSWORD}@127.0.0.1/s.json", "--timeout", "2"])
    assert code in (1, 64)
    assert PASSWORD not in err
    assert "Traceback" not in err


# ---------------------------------------------------------------------------
# Size cap
# ---------------------------------------------------------------------------


def test_oversized_spec_is_refused(servers, monkeypatch):
    srv = servers({"/s.json": _ok()})
    monkeypatch.setattr(oi, "_MAX_SPEC_BYTES", 100, raising=False)
    with pytest.raises(SpecError) as exc:
        load_spec(f"{srv.base}/s.json")
    assert "larger than" in str(exc.value)


# ---------------------------------------------------------------------------
# Opener
# ---------------------------------------------------------------------------


def test_the_opener_has_no_ftp_file_or_data_handler():
    import urllib.request

    request = urllib.request.Request("file:///etc/hosts")
    with pytest.raises(Exception) as exc:
        oi._open_spec(request, 2.0, None)
    assert not isinstance(exc.value, FileNotFoundError)
    assert "unknown url type" in str(exc.value).lower()


# ---------------------------------------------------------------------------
# Review follow-ups
# ---------------------------------------------------------------------------


def test_truncated_body_is_refused():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve():
        conn, _ = listener.accept()
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\nabc")
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        with pytest.raises(oi.SpecFetchError) as exc:
            load_spec(f"http://127.0.0.1:{port}/s.json")
        assert "cut short" in str(exc.value)
    finally:
        listener.close()


def test_too_many_redirects_gives_a_one_line_error(servers):
    srv = servers({})
    srv.routes = {f"/h{i}": (302, {"Location": f"{srv.base}/h{i + 1}"}, b"") for i in range(30)}
    with pytest.raises(SpecError) as exc:
        load_spec(f"http://alice:{PASSWORD}@{srv.base[len('http://') :]}/h0")
    message = str(exc.value)
    assert "\n" not in message
    assert "too many redirects" in message
    assert PASSWORD not in message


def test_redirect_refusals_name_the_url(servers):
    srv = servers({"/r": (302, {"Location": "ftp://127.0.0.1:1/x"}, b"")})
    with pytest.raises(SpecError) as exc:
        load_spec(f"{srv.base}/r")
    assert str(exc.value).startswith(f"{srv.base}/r: ")


@pytest.mark.parametrize("prefix", ["@", ":@"])
def test_empty_userinfo_sends_no_authorization(servers, prefix):
    srv = servers({"/s.json": _ok()})
    url = srv.base.replace("http://", f"http://{prefix}") + "/s.json"
    assert load_spec(url)["info"]["title"] == "t"
    assert srv.seen[0]["authorization"] is None


@needs_openssl
def test_empty_userinfo_over_unverified_https_is_not_a_credential(servers, pki, tmp_path):
    srv = servers({"/s.json": _ok()}, pki[0])
    url = srv.base.replace("https://", "https://@") + "/s.json"
    code, _, err = cli([url, "-o", str(tmp_path / "o.json")])
    assert code == 0, err
    assert "WARNING" not in err


@needs_openssl
def test_opt_out_with_userinfo_prints_a_warning(servers, pki, tmp_path):
    srv = servers({"/s.json": _ok()}, pki[0])
    url = srv.base.replace("https://", "https://alice:pw@") + "/s.json"
    code, _, err = cli([url, "-o", str(tmp_path / "o.json"), "--allow-insecure-credentials"])
    assert code == 0, err
    assert "NOTE: the spec host's TLS certificate is not verified" in err
    assert "WARNING" in err and "alice" not in err and "pw@" not in err


def test_invalid_ipv6_url_is_a_clean_spec_error():
    url = f"http://alice:{PASSWORD}@[::1/x"
    with pytest.raises(SpecError) as exc:
        load_spec(url)
    assert PASSWORD not in str(exc.value)
    code, _, err = cli([url])
    assert code == 64
    assert PASSWORD not in err and "Traceback" not in err
