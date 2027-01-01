"""A ``ws`` step with an https URL uses the TLS settings of the run (#995)."""

from __future__ import annotations

import asyncio
import http.server
import ssl
import subprocess
import threading

import aiohttp.web
import pytest

from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, SSLConfig
from pywrkr.workers import run_benchmark


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args) -> None:
        pass


def _make_self_signed_cert(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


async def _run_scenario_against_tls_ws(
    http_url: str, ws_scheme: str, cert_path: str, key_path: str, ssl_config: SSLConfig
):
    async def _handler(request: aiohttp.web.Request) -> aiohttp.web.WebSocketResponse:
        ws = aiohttp.web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                await ws.send_str(msg.data)
        return ws

    app = aiohttp.web.Application()
    app.router.add_get("/ws", _handler)
    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(certfile=cert_path, keyfile=key_path)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_ssl)
    await site.start()
    ws_port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    try:
        ws_url = f"{ws_scheme}://127.0.0.1:{ws_port}/ws"
        scenario = Scenario(
            name="ws-tls",
            base_url=http_url,
            steps=[
                ScenarioStep(
                    name="ws-step",
                    path=ws_url,
                    ws=ws_url,
                    send="ping",
                    expect_message_contains="ping",
                )
            ],
        )
        config = BenchmarkConfig(
            url=http_url,
            connections=1,
            num_requests=1,
            timeout_sec=5.0,
            scenario=scenario,
            ssl_config=ssl_config,
            _quiet=True,
        )
        return await run_benchmark(config, install_signal_handlers=False)
    finally:
        await runner.cleanup()


@pytest.fixture
def http_url():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_https_ws_step_honors_verify_false_and_ca_bundle(http_url: str, tmp_path) -> None:
    cert, key = _make_self_signed_cert(tmp_path)
    stats_insecure, code_insecure = asyncio.run(
        _run_scenario_against_tls_ws(
            http_url, "https", str(cert), str(key), SSLConfig(verify=False)
        )
    )
    assert code_insecure == 0, f"verify=False failed: errors={stats_insecure.error_types}"
    assert stats_insecure.errors == 0

    stats_ca, code_ca = asyncio.run(
        _run_scenario_against_tls_ws(
            http_url, "https", str(cert), str(key), SSLConfig(verify=True, ca_bundle=str(cert))
        )
    )
    assert code_ca == 0, f"ca_bundle failed: errors={stats_ca.error_types}"
    assert stats_ca.errors == 0


def test_control_wss_step_honors_verify_false_and_ca_bundle(http_url: str, tmp_path) -> None:
    cert, key = _make_self_signed_cert(tmp_path)
    stats_insecure, code_insecure = asyncio.run(
        _run_scenario_against_tls_ws(
            http_url,
            "wss",
            str(cert),
            str(key),
            SSLConfig(verify=False),
        )
    )
    assert code_insecure == 0, stats_insecure.error_types
    assert stats_insecure.errors == 0

    stats_ca, code_ca = asyncio.run(
        _run_scenario_against_tls_ws(
            http_url, "wss", str(cert), str(key), SSLConfig(verify=True, ca_bundle=str(cert))
        )
    )
    assert code_ca == 0, stats_ca.error_types
    assert stats_ca.errors == 0
