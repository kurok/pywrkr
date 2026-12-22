"""Loopback peers for the installed CLI. No host ports or external services."""

import asyncio
import socket
import ssl
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web
from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import RequestReceived


@dataclass
class Target:
    http: str = ""
    https: str = ""
    h2: str = ""
    requests: list[tuple[web.Request, bytes]] = field(default_factory=list)
    peers: list[tuple] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.peers.append(request.transport.get_extra_info("peername"))
        self.requests.append((request, await request.read()))
        if request.path == "/redirect":
            raise web.HTTPFound("/done")
        if request.path == "/openapi.json":
            return web.Response(
                body=Path("spec.json").read_bytes(), content_type="application/json"
            )
        if request.path == "/socket":
            ws = web.WebSocketResponse(protocols=["echo"])
            await ws.prepare(request)
            async for msg in ws:
                self.messages.append(msg.data)
                await ws.send_str(msg.data)
                # Force a reconnect once, then let the CLI end the next connection.
                if len(self.messages) == 2:
                    await ws.close()
            return ws
        if request.path == "/fail" or request.path.startswith("/reject/"):
            raise web.HTTPServiceUnavailable()
        if request.path == "/v1/metrics" or request.path.startswith("/metrics/job/"):
            return web.Response()
        response = web.Response(text="payload")
        if request.path == "/record" and len(self.requests) == 2:
            response = web.Response(text="payload-longer")
        response.set_cookie("session", "from-server")
        return response


async def _serve_h2(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Handle cleartext HTTP/2 prior knowledge with the image's h2 extra."""
    conn = H2Connection(config=H2Configuration(client_side=False))
    conn.initiate_connection()
    try:
        while data := await reader.read(65536):
            for event in conn.receive_data(data):
                if isinstance(event, RequestReceived):
                    conn.send_headers(event.stream_id, [(":status", "200")])
                    conn.send_data(event.stream_id, b"via-h2", end_stream=True)
            writer.write(conn.data_to_send())
            await writer.drain()
    finally:
        writer.close()


@asynccontextmanager
async def targets():
    target = Target()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain("server.pem")
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", target.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        for scheme, context in (("http", None), ("https", tls)):
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            await web.SockSite(runner, sock, ssl_context=context).start()
            setattr(target, scheme, f"{scheme}://127.0.0.1:{sock.getsockname()[1]}")
        async with await asyncio.start_server(_serve_h2, "127.0.0.1", 0) as h2:
            target.h2 = f"http://127.0.0.1:{h2.sockets[0].getsockname()[1]}"
            yield target
    finally:
        await runner.cleanup()
