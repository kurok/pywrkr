"""Exercise the published image's distributed, WebSocket, and HTTP/2 modes."""

import asyncio
import json
import shlex
from contextlib import AsyncExitStack
from pathlib import Path

from aiohttp import web
from fixture_helpers import BASE, HOST, capture, check_image, child_process, read_json, serve_http
from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import DataReceived, StreamEnded

http_seen = 0
ws_seen = 0
h2_seen = 0


async def http_handler(req: web.Request) -> web.Response:
    global http_seen
    http_seen += 1
    return web.json_response({"ok": True})


async def ws_handler(req: web.Request) -> web.WebSocketResponse:
    global ws_seen
    ws = web.WebSocketResponse()
    await ws.prepare(req)
    async for msg in ws:
        if msg.type == web.WSMsgType.TEXT:
            ws_seen += 1
            await ws.send_str(msg.data)
    return ws


async def h2_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    global h2_seen
    conn = H2Connection(config=H2Configuration(client_side=False, header_encoding="utf-8"))
    conn.initiate_connection()
    writer.write(conn.data_to_send())
    await writer.drain()
    try:
        while data := await reader.read(65535):
            for event in conn.receive_data(data):
                if isinstance(event, DataReceived):
                    conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                if isinstance(event, StreamEnded):
                    h2_seen += 1
                    conn.send_headers(
                        event.stream_id, [(":status", "200"), ("content-type", "application/json")]
                    )
                    conn.send_data(event.stream_id, b'{"ok":true}', end_stream=True)
            pending = conn.data_to_send()
            if pending:
                writer.write(pending)
                await writer.drain()
    except ConnectionError:
        # The load generator can disconnect while the server drains the last response.
        return
    finally:
        writer.close()


async def run_case(label: str, args: list[str], expected: int = 0, workers: int = 0) -> dict:
    global http_seen, ws_seen, h2_seen
    http_seen = ws_seen = h2_seen = 0
    cmd = ["pywrkr", *args]
    async with AsyncExitStack() as processes:
        master = await processes.enter_async_context(child_process(cmd))
        peers = []
        if workers:
            await asyncio.sleep(0.25)
            for _ in range(workers):
                peers.append(
                    await processes.enter_async_context(
                        child_process(["pywrkr", "--worker", f"{HOST}:9220"])
                    )
                )
        result = await capture(master, timeout=12, log=Path(f"{label}.log"))
        peer_results = await asyncio.gather(*(capture(peer, timeout=5) for peer in peers))
    peer_out = [{"code": peer.returncode, "output": peer.output} for peer in peer_results]
    info = {
        "case": label,
        "command": shlex.join(cmd),
        "expected_exit": expected,
        "exit": result.returncode,
        "http_requests": http_seen,
        "ws_messages": ws_seen,
        "h2_requests": h2_seen,
        "workers": peer_out,
        "output": result.output,
    }
    with Path("evidence.jsonl").open("a") as f:
        f.write(json.dumps(info) + "\n")
    assert result.returncode == expected, info
    assert all(w["code"] == 0 for w in peer_out), info
    print(
        label,
        "PASS",
        "exit=",
        result.returncode,
        "http=",
        http_seen,
        "ws=",
        ws_seen,
        "h2=",
        h2_seen,
        "workers=",
        [w["code"] for w in peer_out],
        flush=True,
    )
    return info


async def main() -> None:
    Path("evidence.jsonl").write_text("")
    app = web.Application()
    app.router.add_get("/ws", ws_handler)
    app.router.add_route("*", "/{path:.*}", http_handler)
    async with serve_http(app), await asyncio.start_server(h2_client, HOST, 8081):
        d = await run_case(
            "distributed",
            [
                BASE + "/fixture",
                "--master",
                "--expect-workers",
                "2",
                "--bind",
                "127.0.0.1",
                "--worker-wait-timeout",
                "3",
                "-c",
                "2",
                "-n",
                "12",
                "--json",
                "distributed.json",
            ],
            workers=2,
        )
        j = read_json("distributed.json")
        assert j.get("total_requests") == 12, j
        assert j.get("tags", {}).get("workers_reported") == "2", j
        assert d["http_requests"] == 12, d
        w = await run_case(
            "websocket",
            [
                "ws://127.0.0.1:8080/ws",
                "-c",
                "2",
                "-d",
                "1",
                "--ws-message",
                "qa-ping",
                "--ws-message-interval",
                "0.2",
                "--ws-expect-reply",
                "--json",
                "websocket.json",
            ],
        )
        wj = read_json("websocket.json")
        assert (
            w["ws_messages"] >= 4
            and wj.get("websocket", {}).get("messages", {}).get("received", 0) >= 4
        ), wj
        h = await run_case(
            "http2-h2c",
            [
                "http://127.0.0.1:8081/fixture",
                "--http2",
                "-c",
                "2",
                "-n",
                "6",
                "--json",
                "http2.json",
            ],
        )
        hj = read_json("http2.json")
        assert h["h2_requests"] == 6, h
        assert hj.get("http_versions", {}).get("2") == 6, hj


if __name__ == "__main__":
    check_image()
    asyncio.run(main())
