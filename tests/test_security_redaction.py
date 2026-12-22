"""Linear-time URL redaction, userinfo stripping and bounded handshake input (#495)."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from pywrkr.config import DeclaredLengths, loggable_url, validate_target_url
from pywrkr.reporting import _redact_urls, _RedactUrlsFilter

_BOUND = 2.0


def _elapsed(*texts: str) -> float:
    start = time.perf_counter()
    for text in texts:
        _redact_urls(text)
    return time.perf_counter() - start


def test_redact_urls_is_linear():
    assert _elapsed("a" * 100_000, "-/" * 50_000) < _BOUND


def test_redact_urls_is_linear_on_other_shapes():
    shapes = (
        "a://" * 50_000,
        "x?" * 100_000,
        "https://h/" + ")" * 200_000,
        "<redacted>" * 100_000,
        "'" * 200_000,
        "/" + "a/" * 100_000 + "?x",
    )
    assert _elapsed(*shapes) < _BOUND


def test_filter_is_linear_on_huge_record():
    record = logging.LogRecord(
        "pywrkr",
        logging.WARNING,
        __file__,
        1,
        "unexpected auth message type %r",
        ("a" * 100_000,),
        None,
    )
    start = time.perf_counter()
    assert _RedactUrlsFilter().filter(record) is True
    assert time.perf_counter() - start < _BOUND


def test_redact_urls_handles_two_urls_in_one_token():
    text = "'https://a/x','https://u:p@b/y'"
    assert _redact_urls(text) == "'https://a/x','https://b/y'"


def test_redact_urls_consumes_a_nested_url_in_the_query():
    assert _redact_urls("https://h/x?next=https://z/&key=SECRET") == "https://h/x?<redacted>"


@pytest.mark.parametrize(
    ("text", "absent"),
    [
        (
            "GET https://api.example.com/v3/videos?fields=items(id,title)&key=SECRETKEY -> 200",
            ["SECRETKEY"],
        ),
        ("x https://user:pa)ss@host/x y", ["pa)ss", "ss@"]),
        ("x https://user:pa'ss@host/x y", ["pa'ss", "ss@"]),
        (
            "x https://h/upload?filename=report(1).pdf&token=SESSIONTOK y",
            ["SESSIONTOK"],
        ),
        (
            "ClientResponseError: 400, url='https://api.example/x?api_key=SECRET')",
            ["SECRET"],
        ),
    ],
)
def test_redact_urls_consumes_past_paren_and_quote(text, absent):
    out = _redact_urls(text)
    for secret in absent:
        assert secret not in out


def test_redact_urls_path_query_with_parens():
    assert _redact_urls("GET /p?x=(1)&tok=SECRET") == "GET /p?<redacted>"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("(see https://h/x)", "(see https://h/x)"),
        ("url='https://h/x?k=1'", "url='https://h/x?<redacted>'"),
        ("at https://h/x.", "at https://h/x."),
        ("[link](https://h/x)", "[link](https://h/x)"),
        ("https://en.wikipedia.org/wiki/Foo_(bar)", "https://en.wikipedia.org/wiki/Foo_(bar)"),
    ],
)
def test_redact_urls_keeps_surrounding_punctuation(text, expected):
    assert _redact_urls(text) == expected


def test_redact_urls_existing_free_text():
    text = "GET /echo?ms=SECRET1 and https://h/x?token=SECRET2&a=1 failed"
    assert _redact_urls(text) == "GET /echo?<redacted> and https://h/x?<redacted> failed"


def test_redact_urls_is_idempotent():
    once = _redact_urls("GET /echo?ms=1 and https://h/x?t=2 failed")
    assert _redact_urls(once) == once


@pytest.mark.parametrize(
    "text",
    [
        "step GET /p?ms=<redacted>&plain=<redacted> ok",
        "/p?<redacted>",
        "u https://h/x?ms=<redacted>&p=<redacted> ok",
        "https://h/a;<redacted>/b?x=<redacted>#<redacted>",
    ],
)
def test_redact_urls_keeps_already_redacted_output(text):
    assert _redact_urls(text) == text


def test_redact_urls_does_not_trust_a_marker_followed_by_text():
    assert "SECRET" not in _redact_urls("u https://h/x?ms=<redacted>SECRET")


@pytest.mark.parametrize(
    "url",
    [
        '"https://user:pw@host/x',
        "url=https://user:pw@host/x",
        "my_scheme://user:pw@host/x",
        "http:/user:pw@host/x",
        "http:///user:pw@host/x",
        "ws${tls}://user:pw@host/x",
        "${scheme}://user:pw@host/x",
        "//user:pw@host/x",
        "${user}:pw@host/x",
    ],
)
def test_loggable_url_strips_userinfo_in_fallback(url):
    out = loggable_url(url)
    assert "pw" not in out
    assert "user:" not in out
    assert "host" in out


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http:///user:pw@host/x", "http:///host/x"),
        ("//user:pw@host/x", "//host/x"),
        ("${scheme}://user:pw@host/x", "${scheme}://host/x"),
        ("http:/user:pw@host/x", "http:/host/x"),
        ("${user}:pw@host/x", "host/x"),
        ("${scheme}://h/a@b", "${scheme}://h/a@b"),
    ],
)
def test_loggable_url_fallback_exact(url, expected):
    assert loggable_url(url) == expected


@pytest.mark.parametrize(
    "url",
    ["/users/@me/x", "/files/a@b.txt", "${base}/x@y", "C:/Users/x@y"],
)
def test_loggable_url_keeps_at_in_path(url):
    assert loggable_url(url) == url


def test_c_drive_path_is_not_redacted_in_text():
    assert _redact_urls("C:/Users/x@y") == "C:/Users/x@y"


@pytest.mark.parametrize(
    "url",
    [
        '"https://svc:SECRETPW@api.example.com/health',
        "http:/svc:SECRETPW@api.example.com/health",
    ],
)
def test_scheme_and_host_errors_do_not_echo_userinfo(url):
    with pytest.raises(ValueError) as exc:
        validate_target_url(url)
    assert "SECRETPW" not in str(exc.value)


def test_peer_repr_is_bounded():
    from pywrkr.distributed import _peer_repr

    out = _peer_repr("a" * 10_000)
    assert len(out) <= 80
    assert out.endswith("...")
    assert _peer_repr("auth") == "'auth'"
    assert len(_peer_repr("a" * 10_000, limit=500)) == 500


def test_peer_repr_survives_deep_and_hostile_values():
    from pywrkr.distributed import _peer_repr

    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    assert len(_peer_repr(deep)) <= 80

    class Bad:
        def __repr__(self):
            raise RuntimeError("no")

    assert _peer_repr(Bad()) == "<unrepresentable>"


def _feed(reader: asyncio.StreamReader, length: int, body: bytes) -> None:
    reader.feed_data(length.to_bytes(4, "big") + body)
    reader.feed_eof()


def test_recv_msg_refuses_an_oversized_handshake_frame():
    from pywrkr.distributed import _MAX_HANDSHAKE_BYTES, _recv_msg

    assert _MAX_HANDSHAKE_BYTES == 4096

    async def run():
        reader = asyncio.StreamReader()
        _feed(reader, 5000, b"x" * 10)
        with pytest.raises(ConnectionError):
            await _recv_msg(reader, max_bytes=4096)

        ok = asyncio.StreamReader()
        body = b'{"type": "auth"}'
        _feed(ok, len(body), body)
        assert await _recv_msg(ok, max_bytes=4096) == {"type": "auth"}

    asyncio.run(run())


def test_worker_refuses_an_oversized_challenge_frame():
    from pywrkr.distributed import run_worker_node

    async def run() -> int:
        async def handler(reader, writer):
            writer.write((5000).to_bytes(4, "big") + b"x" * 5000)
            await writer.drain()
            await asyncio.sleep(0.5)
            writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            return await asyncio.wait_for(
                run_worker_node("127.0.0.1", port, worker_secret="s"), timeout=10
            )
        finally:
            server.close()

    assert asyncio.run(run()) == 1


def test_v4_line_is_redacted_without_filter():
    from pywrkr.backends import BackendResponse
    from pywrkr.config import BenchmarkConfig, WorkerStats
    from pywrkr.workers import _execute_request, request_logger

    class FakeSession:
        async def send(self, *args, **kwargs):
            return BackendResponse(status=200, body=b"ok", headers={}, http_version="1.1")

    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture(logging.DEBUG)
    old_level = request_logger.level
    request_logger.addHandler(handler)
    request_logger.setLevel(logging.DEBUG)
    try:
        config = BenchmarkConfig(url="http://127.0.0.1:1/p?token=hunter2", verbosity=4)
        asyncio.run(
            _execute_request(
                FakeSession(),  # type: ignore[arg-type]
                "GET",
                "http://127.0.0.1:1/p?token=hunter2",
                {},
                None,
                True,
                5.0,
                WorkerStats(),
                config,
                None,
                DeclaredLengths(),
            )
        )
    finally:
        request_logger.removeHandler(handler)
        request_logger.setLevel(old_level)
    joined = "\n".join(records)
    assert "hunter2" not in joined
    assert "/p?<redacted>" in joined


@pytest.mark.parametrize(
    "text",
    [
        "foo?https://u:SECRET@h/x",
        "what?https://u:SECRET@h/",
        "a#b,https://u:SECRET@h/x",
        "x?a,/p?t=SECRET",
        "https://h/x?tok=`SECRET`",
        "see `https://h/x?tok=SECRET`",
        "(/p?k=SECRET)",
        "(/p?tok=SECRET))",
    ],
)
def test_redact_urls_finds_urls_after_an_earlier_question_mark(text):
    out = _redact_urls(text)
    assert "SECRET" not in out
    assert _redact_urls(out) == out


def test_redact_urls_keeps_paren_before_a_path_query():
    assert _redact_urls("(/p?k=SECRET)") == "(/p?<redacted>)"
    assert _redact_urls("(/p?tok=X))") == "(/p?<redacted>))"


def test_loggable_url_ignores_a_scheme_marker_inside_the_path():
    assert loggable_url("u:SECRET@h/r/https://o/x") == "h/r/https://o/x"
