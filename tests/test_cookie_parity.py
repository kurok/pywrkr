"""Both backends send -C cookies and the session's cookies alike (#666)."""

from __future__ import annotations

import asyncio
from http.cookies import SimpleCookie

import pytest

from pywrkr.backends import create_backend
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, WorkerStats
from pywrkr.workers import run_benchmark, run_user_simulation

pytest.importorskip("httpx")
pytest.importorskip("h2")
pytest.importorskip("hypercorn")

from tests.test_backends import _H2Server  # noqa: E402

BACKENDS = pytest.mark.parametrize("http2", [False, True], ids=["http1", "http2"])


class _CookieServer(_H2Server):
    """Answers HTTP/1.1 and HTTP/2 and records the cookies of every request."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[tuple[str, str, dict[str, str]]] = []

    async def _app(self, scope, receive, send):
        if scope["type"] != "http":
            return
        # HTTP/2 may split the cookies into several fields.
        raw = "; ".join(v.decode() for k, v in scope["headers"] if k == b"cookie")
        cookies = {name: morsel.value for name, morsel in SimpleCookie(raw).items()}
        self.seen.append((scope["path"], scope["http_version"], cookies))
        await receive()
        headers = [(b"content-length", b"0")]
        if scope["path"] in ("/first", "/go"):
            headers.append((b"set-cookie", b"color=red; Path=/"))
        if scope["path"] == "/unique":
            headers.append((b"set-cookie", f"id={len(self.seen)}; Path=/".encode()))
        if scope["path"] == "/go":
            headers.append((b"location", b"/second"))
        status = 302 if scope["path"] == "/go" else 200
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b""})

    def cookies_at(self, path: str) -> list[dict[str, str]]:
        return [cookies for seen, _, cookies in self.seen if seen == path]


def _visit(paths, http2, *, sessions=1, **options) -> _CookieServer:
    """Request *paths* in order in each of *sessions* virtual users' sessions."""

    async def go():
        server = _CookieServer()
        await server.start()
        try:
            config = BenchmarkConfig(url=server.url, http2=http2, **options)
            headers = {"Cookie": "; ".join(config.cookies)} if config.cookies else {}
            backend = create_backend(config, 4)
            try:
                opened = [backend.create_session(WorkerStats()) for _ in range(sessions)]
                for path in paths:
                    for session in opened:
                        url = server.url.rstrip("/") + path
                        response = await session.send("GET", url, headers, None, 5)
                        assert response.status == 200
                for session in opened:
                    await session.__aexit__(None, None, None)
            finally:
                await backend.aclose()
        finally:
            await server.stop()
        assert {version for _, version, _ in server.seen} == {"2" if http2 else "1.1"}
        return server

    return asyncio.run(go())


@BACKENDS
@pytest.mark.parametrize(
    ("own", "expected"),
    [
        ([], {"color": "red"}),
        (["theme=blue"], {"theme": "blue", "color": "red"}),
        (["color=blue"], {"color": "red"}),
        (["color=blue", "theme=blue", "token=a=b"], None),
    ],
    ids=["none", "distinct", "same name", "mixed"],
)
def test_session_cookies_join_the_static_ones(http2, own, expected):
    server = _visit(["/first", "/second"], http2, cookies=own)
    sent = dict(cookie.split("=", 1) for cookie in own)
    assert server.cookies_at("/first") == [sent]
    assert server.cookies_at("/second") == [expected or {**sent, "color": "red"}]


@BACKENDS
@pytest.mark.parametrize("own", [[], ["theme=blue"]], ids=["none", "static"])
@pytest.mark.parametrize("enabled", [True, False], ids=["session", "no session"])
def test_a_cookie_set_by_a_redirect(http2, own, enabled):
    options = {"cookies": own, "session_cookies": enabled, "follow_redirects": True}
    server = _visit(["/go", "/second"], http2, **options)
    expected = {**({"theme": "blue"} if own else {}), **({"color": "red"} if enabled else {})}
    # The hop after the redirect, and then a request of its own.
    assert server.cookies_at("/second") == [expected, expected]


@BACKENDS
def test_users_do_not_share_cookies(http2):
    server = _visit(["/unique", "/second"], http2, sessions=2, cookies=["theme=blue"])
    first, second = server.cookies_at("/second")
    assert (first, second) == ({"theme": "blue", "id": "1"}, {"theme": "blue", "id": "2"})


@BACKENDS
def test_a_whole_run_sends_both(http2):
    async def go():
        server = _CookieServer()
        await server.start()
        try:
            config = BenchmarkConfig(
                url=server.url,
                http2=http2,
                users=1,
                duration=0.5,
                think_time=0,
                cookies=["theme=blue"],
                scenario=Scenario(
                    steps=[ScenarioStep(path="/first"), ScenarioStep(path="/second")],
                    think_time=0.05,
                ),
                _quiet=True,
            )
            await run_user_simulation(config, install_signal_handlers=False)
        finally:
            await server.stop()
        return server.cookies_at("/second")

    seen = asyncio.run(go())
    assert seen
    assert all(cookies == {"theme": "blue", "color": "red"} for cookies in seen)


@BACKENDS
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
@pytest.mark.parametrize("enabled", [True, False], ids=["session", "no session"])
def test_a_plain_run_keeps_the_cookies_of_each_connection(http2, host, enabled):
    async def go():
        server = _CookieServer()
        await server.start()
        try:
            config = BenchmarkConfig(
                url=server.url.replace("127.0.0.1", host).rstrip("/") + "/first",
                http2=http2,
                connections=4,
                num_requests=60,
                duration=None,
                session_cookies=enabled,
                _quiet=True,
            )
            await run_benchmark(config, install_signal_handlers=False)
        finally:
            await server.stop()
        return server.cookies_at("/first")

    seen = asyncio.run(go())
    assert len(seen) == 60
    if enabled:
        assert 1 <= seen.count({}) <= 4
    else:
        assert seen.count({}) == 60
