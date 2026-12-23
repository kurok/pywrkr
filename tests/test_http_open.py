"""The Prometheus push and the spec download share the rules on where a password goes."""

import base64
import http.server
import threading
import urllib.error
import urllib.request

import pytest

from pywrkr.http_open import open_http_only, split_userinfo
from pywrkr.openapi_import import SpecError, load_spec
from pywrkr.reporting import export_to_prometheus

SPEC = b'{"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": {}}'


class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list[str | None]
    location: str | None = None

    def _answer(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).seen.append(self.headers.get("Authorization"))
        self.send_response(302 if self.location else 200)
        if self.location:
            self.send_header("Location", self.location)
        body = b"" if self.location else SPEC
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer  # noqa: N815 - http.server API

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def serve():
    """Start loopback servers; each call gives (port, Authorization values seen)."""
    servers = []

    def start(location: str | None = None) -> tuple[int, list[str | None]]:
        handler = type("H", (_Handler,), {"seen": [], "location": location})
        server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_address[1], handler.seen

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _push(url: str) -> None:
    export_to_prometheus({}, url, {})


CALLERS = pytest.mark.parametrize("call", [_push, load_spec], ids=["push", "spec"])


def _basic(text: str) -> str:
    return "Basic " + base64.b64encode(text.encode()).decode()


@pytest.mark.parametrize(
    ("url", "clean", "credentials"),
    [
        ("http://h:9/p?q=a@b", "http://h:9/p?q=a@b", None),
        ("http://u:p@h:9/p?q=1#f", "http://h:9/p?q=1#f", "u:p"),
        ("http://u@h/", "http://h/", "u:"),
        ("http://u:@h/", "http://h/", "u:"),
        ("http://:p@h/", "http://h/", ":p"),
        ("http://u:a:b%40c@h/", "http://h/", "u:a:b@c"),
        ("http://u:p@w@[::1]:9/", "http://[::1]:9/", "u:p@w"),
        ("http://@h/", "http://h/", None),
        ("http://:@h/", "http://h/", None),
    ],
)
def test_split_userinfo(url, clean, credentials):
    expected = None if credentials is None else _basic(credentials)
    assert split_userinfo(url) == (clean, expected)


@pytest.mark.parametrize("url", ["http://u:%FF@h/", "http://%FF@h/", "http://u:p@[::1:x/"])
def test_split_userinfo_refuses_what_it_cannot_read(url):
    with pytest.raises(ValueError):
        split_userinfo(url)


@pytest.mark.parametrize("url", ["file:///etc/hosts", "ftp://127.0.0.1:1/x", "data:,x"])
def test_only_http_and_https_are_opened(url):
    handler = urllib.request.HTTPRedirectHandler()
    with pytest.raises(urllib.error.URLError, match="unknown url type"):
        open_http_only(urllib.request.Request(url), 2, handler)


@CALLERS
@pytest.mark.parametrize(
    ("userinfo", "expected"), [("u:p%40@", _basic("u:p@")), ("", None), ("@", None), (":@", None)]
)
def test_both_callers_send_the_same_header(serve, call, userinfo, expected):
    port, seen = serve()
    call(f"http://{userinfo}127.0.0.1:{port}/s.json")
    assert seen == [expected]


@CALLERS
def test_neither_caller_sends_the_password_to_another_host(serve, call):
    other, other_seen = serve()
    port, seen = serve(location=f"http://127.0.0.1:{other}/s.json")
    call(f"http://u:p@127.0.0.1:{port}/s.json")
    assert seen == [_basic("u:p")]
    # The push does not follow a redirect; the spec download does, without the password.
    assert other_seen == ([] if call is _push else [None])


def test_a_bad_escape_in_a_spec_url_is_refused_without_the_password():
    with pytest.raises(SpecError, match="not valid UTF-8") as exc:
        load_spec("http://u:SEKRET%FF@127.0.0.1:9/s.json")
    assert "SEKRET" not in str(exc.value)
