"""With --http2, -c is the number of concurrent streams, also above one connection's limit."""

import asyncio
import json
import socket
import sys
from unittest.mock import patch

import pytest

from pywrkr.backends import create_backend
from pywrkr.config import BenchmarkConfig, WorkerStats

pytest.importorskip("h2")
httpcore = pytest.importorskip("httpcore")
hypercorn_asyncio = pytest.importorskip("hypercorn.asyncio")
import h2.config  # noqa: E402
import h2.connection  # noqa: E402
import h2.events  # noqa: E402
import h2.settings  # noqa: E402
from hypercorn.config import Config as ServerConfig  # noqa: E402

from pywrkr.h2_pool import StreamAwarePool, _SharedReads  # noqa: E402

# Long, so that on a slow machine too all requests are in before the first answer.
SERVICE_TIME = 1.0
# Only for a failing test: how long a server waits for a round of requests to be complete.
ROUND_TIMEOUT = 20
_MAX_STREAMS = h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS


async def _measure(tmp_path, connections, server_limit):
    """Run -n 2*c requests; return (requests in the server at each answer, connections).

    The server answers only when *connections* requests are in, however long that
    takes. A request that the client holds back keeps its round from being complete.
    """
    waiting = []
    rounds = []
    late = False
    clients = set()

    def answer_all():
        rounds.append(len(waiting))
        for request in waiting:
            request.set()
        waiting.clear()

    async def app(scope, receive, send):
        nonlocal late
        if scope["type"] != "http":
            return
        clients.add(scope["client"])
        answered = asyncio.Event()
        waiting.append(answered)
        if late or len(waiting) == connections:
            answer_all()
        try:
            await asyncio.wait_for(answered.wait(), ROUND_TIMEOUT)
        except TimeoutError:
            late = True  # the test has failed; do not wait for the rest
            if answered in waiting:
                answer_all()
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]}
        )
        await send({"type": "http.response.body", "body": b"ok"})

    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    config = ServerConfig()
    config.bind = [f"fd://{listener.detach()}"]
    config.accesslog = config.errorlog = None
    config.h2_max_concurrent_streams = server_limit
    stop = asyncio.Event()
    server = asyncio.create_task(hypercorn_asyncio.serve(app, config, shutdown_trigger=stop.wait))
    result = tmp_path / "result.json"
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pywrkr",
            f"http://127.0.0.1:{port}/",
            "--http2",
            "-c",
            str(connections),
            "-n",
            str(2 * connections),
            "--json",
            str(result),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(process.communicate(), 60)
        assert process.returncode == 0, err.decode()
    finally:
        stop.set()
        await server
    document = json.loads(result.read_text())
    assert document["http_versions"] == {"2": 2 * connections}
    return rounds, len(clients)


@pytest.mark.parametrize(
    ("connections", "server_limit", "sockets"),
    [
        pytest.param(10, 10, 1, id="control-at-the-server-limit"),
        pytest.param(40, 10, 4, id="above-the-server-limit"),
        pytest.param(200, 1000, 2, id="above-the-httpcore-limit-of-100"),
    ],
)
def test_concurrency_reaches_c(tmp_path, connections, server_limit, sockets):
    rounds, used = asyncio.run(_measure(tmp_path, connections, server_limit))
    assert rounds == [connections, connections]
    # As few connections as the limit allows.
    assert used == sockets


class _RawServer:
    """An h2c server that sends the given SETTINGS and answers after SERVICE_TIME."""

    def __init__(self, max_streams=None, then=None, service_time=SERVICE_TIME):
        self.max_streams = max_streams
        self.then = then  # (delay, limit) of a second SETTINGS frame
        self.service_time = service_time
        self.sockets = 0
        self.active = self.peak = 0

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/"
        return self

    async def __aexit__(self, *exc_info):
        self._server.close()

    async def _serve(self, reader, writer):
        self.sockets += 1
        conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
        limit = {} if self.max_streams is None else {_MAX_STREAMS: self.max_streams}
        conn.local_settings = h2.settings.Settings(client=False, initial_values=limit)
        conn.initiate_connection()
        writer.write(conn.data_to_send())

        async def answer(stream):
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(self.service_time)
            self.active -= 1
            conn.send_headers(stream, [(":status", "200")], end_stream=True)
            writer.write(conn.data_to_send())

        async def change_limit(delay, limit):
            if delay:
                await asyncio.sleep(delay)
            conn.update_settings({_MAX_STREAMS: limit})
            writer.write(conn.data_to_send())

        if self.then and not self.then[0]:
            await change_limit(*self.then)  # in the same packet
        async with asyncio.TaskGroup() as answers:
            if self.then and self.then[0]:
                answers.create_task(change_limit(*self.then))
            while data := await reader.read(65536):
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        answers.create_task(answer(event.stream_id))
                writer.write(conn.data_to_send())
        writer.close()


async def _send_together(url, count, pool_limit=None):
    """Send *count* requests at once on one backend. Return the results and the pool."""
    backend = create_backend(BenchmarkConfig(url=url, http2=True), pool_limit or count)
    try:
        async with backend.create_session(WorkerStats()) as session:
            return await asyncio.gather(
                *(session.send("GET", url, {}, None, 10) for _ in range(count)),
                return_exceptions=True,
            )
    finally:
        await backend.aclose()


@pytest.mark.parametrize(
    ("announced", "sockets"),
    [
        pytest.param(None, 1, id="no-limit-announced"),
        pytest.param(1, 30, id="one-stream-each"),
        pytest.param(7, 5, id="uneven"),
    ],
)
def test_the_announced_limit_sets_the_number_of_connections(announced, sockets):
    async def run():
        async with _RawServer(announced) as server:
            return await _send_together(server.url, 30), server

    responses, server = asyncio.run(run())
    assert [getattr(r, "status", r) for r in responses] == [200] * 30
    assert (server.peak, server.sockets) == (30, sockets)


@pytest.mark.parametrize("phase", ["connect", "settings"])
def test_a_cancelled_first_request_does_not_hold_up_the_others(phase):
    """The first request sets the connection up; if it goes, another one takes over."""

    async def run():
        reached, connect = asyncio.Event(), httpcore.AsyncHTTPConnection._connect
        calls = 0

        async def first_call_hangs(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                reached.set()
                await asyncio.Event().wait()
            return await original(*args, **kwargs)

        if phase == "connect":
            target, name, original = httpcore.AsyncHTTPConnection, "_connect", connect
        else:
            target, name = httpcore.AsyncHTTP2Connection, "_receive_response"
            original = getattr(target, name)
        # httpcore never resets a cancelled stream, so in the "settings" phase the
        # server's limit has to leave room for it.
        async with _RawServer(10 if phase == "connect" else 30) as server:
            backend = create_backend(BenchmarkConfig(url=server.url, http2=True), 20)
            with patch.object(target, name, first_call_hangs):
                async with backend.create_session(WorkerStats()) as session:
                    tasks = [
                        asyncio.create_task(session.send("GET", server.url, {}, None, 10))
                        for _ in range(20)
                    ]
                    await reached.wait()
                    tasks[0].cancel()
                    done = await asyncio.gather(*tasks, return_exceptions=True)
            await backend.aclose()
            return done

    first, *others = asyncio.run(asyncio.wait_for(run(), 20))
    assert isinstance(first, asyncio.CancelledError)
    assert [getattr(r, "status", r) for r in others] == [200] * 19


def test_every_request_to_a_closed_port_fails():
    with socket.create_server(("127.0.0.1", 0)) as listener:
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
    failures = asyncio.run(asyncio.wait_for(_send_together(url, 20), 20))
    assert {type(f).__name__ for f in failures} == {"ConnectError"}


@pytest.mark.parametrize("delay", [0, 0.05], ids=["same-packet", "with-streams-running"])
@pytest.mark.parametrize("first", [None, 100], ids=["none-then-10", "100-then-10"])
def test_a_limit_that_is_lowered_later(first, delay):
    """No request may start above the new limit, and none may be lost."""

    async def run():
        async with _RawServer(first, then=(delay, 10)) as server:
            backend = create_backend(BenchmarkConfig(url=server.url, http2=True), 40)
            try:
                async with backend.create_session(WorkerStats()) as session:

                    async def worker():
                        return [
                            (await session.send("GET", server.url, {}, None, 10)).status
                            for _ in range(4)
                        ]

                    return await asyncio.gather(*(worker() for _ in range(40)))
            finally:
                await backend.aclose()

    assert asyncio.run(asyncio.wait_for(run(), 20)) == [[200] * 4] * 40


@pytest.mark.parametrize("target", ["refused", "dropped"])
def test_failed_connections_do_not_send_every_waiting_request_back(target):
    """Each round trip through the pool costs time that grows with -c."""

    async def run():
        async def drop(reader, writer):
            await reader.read(1)
            writer.close()

        server = await asyncio.start_server(drop, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
        if target == "refused":
            server.close()
        calls = 0
        original = StreamAwarePool._assign_requests_to_connections

        def counted(self):
            nonlocal calls
            calls += 1
            return original(self)

        with patch.object(StreamAwarePool, "_assign_requests_to_connections", counted):
            results = await _send_together(url, 300)
        server.close()
        return results, calls

    results, calls = asyncio.run(asyncio.wait_for(run(), 20))
    assert all(isinstance(result, Exception) for result in results)
    # One when it is queued and one when it fails.
    assert calls <= 2 * 300 + 50


def test_without_keepalive_no_connection_closes_under_a_request():
    """A connection that has a request is not idle, also before the request starts."""

    async def run():
        async with _RawServer(20, then=(0.05, 2), service_time=0) as server:
            config = BenchmarkConfig(url=server.url, http2=True, keepalive=False)
            backend = create_backend(config, 40)
            try:
                async with backend.create_session(WorkerStats()) as session:

                    async def worker():
                        return [
                            (await session.send("GET", server.url, {}, None, 10)).status
                            for _ in range(15)
                        ]

                    return await asyncio.gather(*(worker() for _ in range(40)))
            finally:
                await backend.aclose()

    assert asyncio.run(asyncio.wait_for(run(), 20)) == [[200] * 15] * 40


async def _with_scripted_server(handle, requests):
    """Run *requests(send)* against an h2c server that calls handle(event, answer)."""

    async def serve(reader, writer):
        conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
        conn.initiate_connection()
        writer.write(conn.data_to_send())
        unconfirmed = 0

        def answer(*streams):  # in one packet
            for stream in streams:
                conn.send_headers(stream, [(":status", "200")], end_stream=True)
            writer.write(conn.data_to_send())

        while data := await reader.read(65536):
            for event in conn.receive_data(data):
                if isinstance(event, h2.events.DataReceived):
                    unconfirmed += event.flow_controlled_length
                    if unconfirmed == 65535:  # all that the client may send; say so once
                        conn.acknowledge_received_data(unconfirmed, event.stream_id)
                        unconfirmed = 0
                handle(event, answer)
            writer.write(conn.data_to_send())
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
    backend = create_backend(BenchmarkConfig(url=url, http2=True), 10)
    try:
        async with backend.create_session(WorkerStats()) as session:
            return await requests(
                lambda method="GET", body=None: asyncio.create_task(
                    session.send(method, url, {}, body, 10)
                )
            )
    finally:
        await backend.aclose()
        server.close()


def test_an_answer_does_not_wait_for_that_of_another_request():
    """The second request has no answer, and waits in front of the third."""
    answers = []
    arrived = asyncio.Event()

    def handle(event, answer):
        if isinstance(event, h2.events.RequestReceived):
            answers.append((event.stream_id, answer))
            arrived.set()

    async def requests(send):
        tasks = []
        for _ in range(3):
            tasks.append(send())
            await arrived.wait()
            arrived.clear()
        (first, answer), (second, _), (third, _) = answers
        answer(first, third)
        done, _ = await asyncio.wait({tasks[0], tasks[2]}, timeout=5)
        answer(second)
        await asyncio.gather(*tasks)
        return len(done)

    assert asyncio.run(asyncio.wait_for(_with_scripted_server(handle, requests), 20)) == 2


def test_a_large_body_does_not_wait_for_the_answer_of_another_request():
    """The other request reads that the server has room for more of the body."""
    arrived = asyncio.Event()
    streams = []

    def handle(event, answer):
        if isinstance(event, h2.events.RequestReceived):
            streams.append((event.stream_id, answer))
            arrived.set()
        elif isinstance(event, h2.events.StreamEnded) and event.stream_id != streams[0][0]:
            answer(event.stream_id)

    async def requests(send):
        slow = send()
        await arrived.wait()
        upload = send("POST", b"x" * 100_000)
        done, _ = await asyncio.wait({upload}, timeout=5)
        stream, answer = streams[0]
        answer(stream)
        await asyncio.gather(slow, upload)
        return len(done)

    assert asyncio.run(asyncio.wait_for(_with_scripted_server(handle, requests), 20)) == 1


def test_a_cancelled_request_hands_over_its_turn_to_read():
    """The others still get their answers."""
    answers = []
    arrived = asyncio.Event()

    def handle(event, answer):
        if isinstance(event, h2.events.RequestReceived):
            answers.append((event.stream_id, answer))
            arrived.set()

    async def requests(send):
        tasks = []
        for _ in range(4):
            tasks.append(send())
            await arrived.wait()
            arrived.clear()
        # The first reads, and is done. The second is to read next, but goes before it does.
        wake = _SharedReads._wake_others

        def wake_and_cancel(self, *args, **kwargs):
            wake(self, *args, **kwargs)
            tasks[1].cancel()

        with patch.object(_SharedReads, "_wake_others", wake_and_cancel):
            stream, answer = answers[0]
            answer(stream)
            await asyncio.wait(tasks[:2])
        assert [task.cancelled() for task in tasks[:2]] == [False, True]
        for stream, answer in answers[2:]:
            answer(stream)
        return [r.status for r in await asyncio.gather(*tasks[2:])]

    assert asyncio.run(asyncio.wait_for(_with_scripted_server(handle, requests), 20)) == [200, 200]
