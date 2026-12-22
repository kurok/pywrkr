"""The GitHub token never follows a redirect (issue #540).

``ci._github_request`` accepts only ``https://`` URLs. These tests run real
servers on ephemeral ports over plain HTTP, and swap the class urllib opens
``https://`` URLs with for one that does not negotiate TLS. Redirect handling,
which is what is under test, stays urllib's own.
"""

from __future__ import annotations

import http.client
import json
import runpy
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pywrkr import ci

REPO_ROOT = Path(__file__).resolve().parent.parent
TOKEN = "ghs_SentinelToken0123456789"  # not a real token
REDIRECTS = [301, 302, 303, 307, 308]
METHODS = ["GET", "POST", "PATCH"]


class _PlainHTTPSConnection(http.client.HTTPConnection):
    def __init__(self, host, *, context=None, check_hostname=None, **kwargs):
        super().__init__(host, **kwargs)


@pytest.fixture(autouse=True)
def plain_https(monkeypatch):
    monkeypatch.setattr(http.client, "HTTPSConnection", _PlainHTTPSConnection)
    monkeypatch.setattr(urllib.request, "_opener", None)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")


class _Server:
    """Record every request; answer with ``self.reply``."""

    def __init__(self):
        self.seen: list[tuple[str, str, str | None]] = []
        self.reply: tuple[int, dict[str, str]] = (200, {})
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                owner.seen.append((self.command, self.path, self.headers.get("Authorization")))
                status, headers = owner.reply
                if self.path == "/landed":
                    status, headers = 200, {}
                body = json.dumps({"login": "landed"}).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PATCH = _handle

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def servers():
    first, second = _Server(), _Server()
    yield first, second
    first.close()
    second.close()


def _chain_text(exc: BaseException) -> str:
    """Everything a log could show for *exc*, its causes included."""
    parts = []
    current: BaseException | None = exc
    while current is not None:
        parts += [str(current), repr(current)]
        current = current.__cause__ or current.__context__
    return "\n".join(parts)


@pytest.mark.parametrize("status", REDIRECTS)
@pytest.mark.parametrize("method", METHODS)
def test_a_redirect_to_another_host_is_not_followed(servers, method, status):
    first, second = servers
    # "localhost" and "127.0.0.1" are different hosts to the client.
    first.reply = (status, {"Location": f"https://localhost:{second.port}/landed"})
    payload = None if method == "GET" else {"body": "x"}

    with pytest.raises(urllib.error.HTTPError) as caught:
        ci._github_request(method, f"https://127.0.0.1:{first.port}/start", TOKEN, payload)

    assert second.seen == []
    assert first.seen == [(method, "/start", f"Bearer {TOKEN}")]
    with caught.value as error:
        assert error.code == status
        text = _chain_text(error)
    assert "redirect" in text
    assert TOKEN not in text
    assert "localhost" not in text and "landed" not in text


@pytest.mark.parametrize("status", REDIRECTS)
def test_a_same_host_redirect_is_not_followed_either(servers, status):
    first, _ = servers
    first.reply = (status, {"Location": "/landed"})

    with pytest.raises(urllib.error.HTTPError) as caught:
        ci._github_request("GET", f"https://127.0.0.1:{first.port}/start", TOKEN)

    with caught.value as error:
        assert error.code == status
    assert [path for _, path, _ in first.seen] == ["/start"]


def test_a_redirect_to_an_unsupported_scheme_does_not_name_the_location(servers):
    first, _ = servers
    first.reply = (302, {"Location": "file:///secret-location"})

    with pytest.raises(urllib.error.HTTPError) as caught:
        ci._github_request("GET", f"https://127.0.0.1:{first.port}/start", TOKEN)

    with caught.value as error:
        assert "secret-location" not in _chain_text(error)


@pytest.mark.parametrize("bad", ["\n", "\r\nX-Injected: 1", "\x00", "\u2019"])
def test_a_malformed_token_is_refused_without_being_shown(servers, bad):
    first, _ = servers

    with pytest.raises(ValueError) as caught:
        ci._github_request("GET", f"https://127.0.0.1:{first.port}/start", TOKEN + bad)

    assert first.seen == []
    assert TOKEN not in _chain_text(caught.value)


def test_a_plain_answer_still_works(servers):
    first, _ = servers
    answer = ci._github_request("POST", f"https://127.0.0.1:{first.port}/x", TOKEN, {"a": 1})
    assert answer == {"login": "landed"}
    assert first.seen == [("POST", "/x", f"Bearer {TOKEN}")]


def test_the_action_reports_a_redirect_and_does_not_fail(servers, monkeypatch, tmp_path, capsys):
    first, second = servers
    first.reply = (302, {"Location": f"https://localhost:{second.port}/landed"})
    summary = tmp_path / "summary.md"
    summary.write_text("report", encoding="utf-8")
    for name, value in {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "o/r",
        "PR_NUMBER": "5",
        "SUMMARY_FILE": str(summary),
        "GITHUB_API_URL": f"https://127.0.0.1:{first.port}",
        "COMMENT_AUTHOR": "",
    }.items():
        monkeypatch.setenv(name, value)

    assert runpy.run_path(str(REPO_ROOT / "action" / "pr_comment.py"))["main"]() == 0

    output = capsys.readouterr()
    assert "could not post the report: HTTP Error 302: redirect refused" in output.err
    assert TOKEN not in output.out + output.err
    assert "localhost" not in output.out + output.err
    assert second.seen == []
