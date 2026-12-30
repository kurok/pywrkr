"""Black-box tests of the wheel and console script in the production image."""

import asyncio
import json
import os
import socket
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

from subcommands import check_subcommands
from targets import Target, targets

from pywrkr.main import (
    _build_compare_parser,
    _build_har_import_parser,
    _build_openapi_import_parser,
    _build_parser,
    _build_summary_parser,
)

PARSERS = {
    "": _build_parser,
    "compare": _build_compare_parser,
    "summary": _build_summary_parser,
    "har-import": _build_har_import_parser,
    "openapi-import": _build_openapi_import_parser,
}
REPORT_OPTIONS = {"--json", "-e", "--csv", "--html-report"}
COMMAND_TIMEOUT = 30
DRAIN_TIMEOUT = 5


class CLI:
    """Count only complete commands with the expected outcome toward coverage."""

    def __init__(self) -> None:
        self.seen = {key: set() for key in PARSERS}

    async def __call__(self, *args: str, code: int = 0) -> tuple[str, str]:
        command = args[0] if args[0] in PARSERS else ""
        if not command:
            for option, path in zip(args, args[1:]):
                if option in REPORT_OPTIONS:
                    Path(path).unlink(missing_ok=True)

        proc = await asyncio.create_subprocess_exec(
            "pywrkr", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        communication = asyncio.create_task(proc.communicate())
        try:
            out, err = await asyncio.wait_for(asyncio.shield(communication), COMMAND_TIMEOUT)
        except TimeoutError as exc:
            raise TimeoutError(f"pywrkr {args!r} timed out after {COMMAND_TIMEOUT}s") from exc
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            if not communication.done():
                # Keep reading buffered output so the killed child can be reaped.
                try:
                    await asyncio.wait_for(communication, DRAIN_TIMEOUT)
                except TimeoutError as exc:
                    raise TimeoutError(
                        f"pywrkr {args!r} pipes did not drain within {DRAIN_TIMEOUT}s"
                    ) from exc
        stdout, stderr = out.decode(), err.decode()
        assert proc.returncode == code and "Traceback" not in stderr, (
            f"{args!r} expected {code}, got {proc.returncode}\n{stdout}\n{stderr}"
        )
        if code != 64:
            self.seen[command].update(arg for arg in args if arg.startswith("-"))
        return stdout, stderr

    def check_coverage(self) -> None:
        for command, build in PARSERS.items():
            expected = {opt for action in build()._actions for opt in action.option_strings}
            seen = self.seen[command]
            label = command or "(main)"
            assert seen == expected, (
                f"pywrkr {label} option coverage differs: "
                f"missing {sorted(expected - seen)}, unexpected {sorted(seen - expected)}"
            )
            print(f"pywrkr {label}: {len(expected)} option spellings exercised")


def result(path: str = "result.json") -> dict:
    return json.loads(Path(path).read_text())


async def check_http(cli: CLI, target: Target) -> None:
    """Verify both spellings against requests on the wire, including connection reuse."""
    for short in (True, False):

        def opt(alias: str, name: str) -> str:
            return alias if short else name

        target.requests.clear()
        out, err = await cli(
            target.http + "/record",
            opt("-c", "--connections"),
            "1",
            opt("-n", "--num-requests"),
            "2",
            opt("-t", "--threads"),
            "1",
            opt("-m", "--method"),
            "post",
            opt("-b", "--body"),
            "body text",
            opt("-H", "--header"),
            "X-Demo: value",
            opt("-C", "--cookie"),
            "test=one",
            opt("-A", "--basic-auth"),
            "a:b",
            opt("-R", "--random-param"),
            "--no-session-cookies",
            "--no-keepalive",
            opt("-k", "--keepalive"),
            opt("-l", "--verify-length"),
            opt("-v", "--verbosity"),
            "4",
            "--timeout",
            "3",
            opt("-e", "--csv"),
            "out.csv",
            opt("-w", "--html"),
            "--html-report",
            "out.html",
            "--latency-breakdown",
            "--tag",
            "suite=cli",
            "--json",
            "result.json",
        )
        assert len(target.requests) == 2
        for request, body in target.requests:
            assert request.method == "POST" and body == b"body text"
            assert request.headers["X-Demo"] == "value"
            assert request.headers["Authorization"] == "Basic YTpi"
            assert dict(request.cookies) == {"test": "one"}
        first, second = [req for req, _ in target.requests]
        assert first.query["_cb"] != second.query["_cb"]
        assert target.peers[-2] == target.peers[-1], "keep-alive opened a second TCP connection"
        assert "POST" in err and "<table" in out.lower()
        assert "<svg" in Path("out.html").read_text()
        rows = Path("out.csv").read_text().splitlines()
        assert rows[0] == "Percentage,Time (ms)" and rows[-1].startswith("100,")
        data = result()
        assert data["status_codes"] == {"200": 2} and data["content_length_errors"] == 1
        assert data["tags"]["suite"] == "cli" and data["latency_breakdown"]
        assert data["config"]["keep_alive"] and data["config"]["threads"] == 1
        assert data["config"]["timeout_sec"] == 3

        Path("post.bin").write_bytes(b"from file\x00")
        await cli(target.http, "-m", "PUT", "-n", "1", opt("-p", "--post-file"), "post.bin")
        assert target.requests[-1][1] == b"from file\x00"

    target.requests.clear()
    await cli(
        target.http + "/redirect",
        "-n",
        "1",
        "--follow-redirects",
        "--no-read-body",
        "--no-keepalive",
        "--json",
        "result.json",
    )
    assert [r.path for r, _ in target.requests] == ["/redirect", "/done"]
    assert target.peers[-2] != target.peers[-1], "--no-keepalive reused a TCP connection"
    assert not result()["config"]["read_body"] and not result()["config"]["keep_alive"]
    assert result()["status_codes"] == {"200": 1}

    target.requests.clear()
    await cli(target.http, "-n", "1", "--max-response-bytes", "1", "--json", "result.json", code=1)
    assert result()["error_types"] == {"ResponseTooLargeError": 1}
    target.requests.clear()
    await cli(target.https, "-A", "a:b", "-n", "1", code=64)
    assert not target.requests
    _, err = await cli(target.https, "--ssl-verify", "-n", "1", code=1)
    assert "certificate" in err.lower(), err
    assert not target.requests
    _, warning = await cli(target.https, "-A", "a:b", "--allow-insecure-credentials", "-n", "1")
    assert "WARNING" in warning and target.requests[-1][0].headers["Authorization"] == "Basic YTpi"
    await cli(target.https, "--ssl-verify", "--ca-bundle", "server.pem", "-n", "1")
    assert target.requests[-1][0].secure
    await cli(target.h2, "--http2", "-n", "1", "--json", "result.json")
    assert result()["http_versions"] == {"2": 1}


async def check_modes(cli: CLI, target: Target) -> None:
    http = target.http
    await cli(
        http,
        "-u",
        "2",
        "-c",
        "2",
        "-d",
        "0.5",
        "--ramp-up",
        "0.1",
        "--think-time",
        "0.04",
        "--think-jitter",
        "0",
        "--rate",
        "12",
        "--rate-ramp",
        "20",
        "--fail-on-rate",
        "1",
        "--json",
        "result.json",
    )
    data = result()
    assert data["config"]["users"] == 2 and data["ramp_target_rps"] == 20
    assert data["total_requests"] > 1 and not data["rate_verdict"]["floor_failed"]
    await cli(
        http,
        "--users",
        "1",
        "--duration",
        "0.4",
        "--think-time",
        "0",
        "--rate",
        "10",
        "--traffic-profile",
        "sine:min=0.8",
        "--live",
        "--json",
        "result.json",
    )
    assert result()["traffic_profile"] and result()["total_requests"] > 0
    await cli(
        http,
        "--autofind",
        "--start-users",
        "1",
        "--max-users",
        "2",
        "--step-duration",
        "0.25",
        "--step-multiplier",
        "2",
        "--max-error-rate",
        "0",
        "--max-p95",
        "5",
        "--think-time",
        "0.05",
        "--json",
        "result.json",
    )
    assert [step["users"] for step in result()["steps"]] == [1, 2]
    assert result()["max_sustainable_users"] == 2

    target.requests.clear()
    Path("users.csv").write_text("id\none\ntwo\n")
    Path("flow.yaml").write_text(
        f"base_url: {http}\n"
        "steps:\n  - name: read\n    path: /read/${users.id}\n    assert_status: 200\n"
    )
    await cli(
        "--scenario",
        "flow.yaml",
        "--data",
        "users=users.csv",
        "--data-strategy",
        "users=sequential",
        "-c",
        "1",
        "-n",
        "2",
        "--think-time",
        "0",
        "--threshold",
        "step:read error_rate < 1%",
        "--json",
        "result.json",
    )
    assert [r.path for r, _ in target.requests] == ["/read/one", "/read/two"]
    assert result()["step_stats"]["read"]["count"] == 2

    Path("urls.txt").write_text(f"{http}/a\nPUT {http}/b\n")
    await cli("--url-file", "urls.txt", "-n", "1", "--json", "result.json")
    assert [(r.method, r.path) for r, _ in target.requests[-2:]] == [("GET", "/a"), ("PUT", "/b")]
    assert [e["total_requests"] for e in result()["endpoints"]] == [1, 1]


async def check_gates(cli: CLI, target: Target) -> None:
    args = (target.http, "-n", "2", "-c", "1")
    await cli(*args, "--save-baseline", "base.json")
    assert result("base.json")["total_requests"] == 2
    out, _ = await cli(
        *args,
        "--baseline",
        "base.json",
        "--fail-on",
        "p95 > +30s",
        "--strict-config",
        "--compare-format",
        "markdown",
        "--th",
        "total_errors == 0",
    )
    assert "Baseline" in out and "|" in out
    await cli(*args, "--threshold", "total_requests > 2", "--json", "result.json", code=2)
    assert not result()["thresholds"][0]["passed"]
    await cli(target.http + "/fail", "-n", "1", "--json", "result.json", code=1)
    assert result()["total_errors"] == 1
    target.requests.clear()
    await cli(*args, "-d", "1", code=64)
    assert not target.requests


async def check_exports(cli: CLI, target: Target) -> None:
    target.requests.clear()
    await cli(
        target.http,
        "-d",
        "1.5",
        "-c",
        "1",
        "--rate",
        "6",
        "--otel-endpoint",
        target.http,
        "--prom-remote-write",
        target.http,
        "--tag",
        "suite=cli",
        "--export-interval",
        "1",
        "--json",
        "result.json",
    )
    assert result()["export_errors"] == []
    pushes = [(req.path, body) for req, body in target.requests if req.method == "POST"]
    prom = [body for path, body in pushes if path == "/metrics/job/pywrkr"]
    otlp = [body for path, body in pushes if path == "/v1/metrics"]
    assert len(prom) >= 2 and len(otlp) >= 2
    assert any(b'export="interval"' in body for body in prom)
    assert any(b'export="final"' in body for body in prom)
    assert all(b"pywrkr_requests_total" in body and b'suite="cli"' in body for body in prom)
    assert all(b"pywrkr." in body for body in otlp)
    await cli(
        target.http,
        "-n",
        "1",
        "--prom-remote-write",
        target.http + "/reject",
        "--json",
        "result.json",
        code=4,
    )
    assert result()["export_errors"] and result()["total_errors"] == 0


async def check_websocket(cli: CLI, target: Target) -> None:
    target.requests.clear()
    await cli(
        target.http.replace("http:", "ws:") + "/socket",
        "-c",
        "1",
        "-d",
        "1",
        "--ws-message",
        "one",
        "--ws-message",
        "two",
        "--ws-message-interval",
        "0.05",
        "--ws-expect-reply",
        "--ws-reply-timeout",
        "0.5",
        "--ws-subprotocol",
        "echo",
        "--ws-ping-interval",
        "0.2",
        "--ws-max-message-size",
        "4096",
        "--ws-close-timeout",
        "1",
        "--ws-reconnect",
        "--ws-reconnect-delay",
        "0.05",
        "--json",
        "result.json",
    )
    ws = result()["websocket"]
    assert target.messages[:2] == ["one", "two"] and len(target.messages) > 2
    assert all(req.headers["Sec-WebSocket-Protocol"] == "echo" for req, _ in target.requests)
    assert ws["connections"]["opened"] >= 2 and ws["rtt"]["count"] >= 2
    assert ws["messages"]["reply_timeouts"] == 0


async def check_distributed(cli: CLI, target: Target) -> None:
    """The authenticated master accepts only the two real worker connections."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
    auth = ("--worker-secret", "loopback-test-only")
    target.requests.clear()
    async with asyncio.TaskGroup() as group:
        master = group.create_task(
            cli(
                target.http,
                "--master",
                "--expect-workers",
                "2",
                "--bind",
                host,
                "--port",
                str(port),
                "--worker-wait-timeout",
                "10",
                "--allow-partial",
                *auth,
                "-n",
                "5",
                "-c",
                "1",
                "--json",
                "result.json",
            )
        )
        # A TCP probe would enter the master's handshake. Wait for the actual
        # LISTEN socket in this network namespace without consuming a slot.
        async with asyncio.timeout(10):
            while not master.done():
                rows = Path("/proc/net/tcp").read_text().splitlines()[1:]
                if any(
                    row.split()[1] == f"0100007F:{port:04X}" and row.split()[3] == "0A"
                    for row in rows
                ):
                    break
                await asyncio.sleep(0.05)
        for _ in range(2):
            group.create_task(cli("--worker", f"{host}:{port}", *auth))
    data = result()
    assert data["tags"]["workers_reported"] == data["tags"]["workers_expected"] == "2"
    assert data["total_requests"] == len(target.requests) == 5
    assert data["total_errors"] == 0


async def main() -> None:
    if not __debug__:
        raise RuntimeError("The Docker CLI tests require Python assertions")
    cli = CLI()
    for command in PARSERS:
        for flag in ("-h", "--help"):
            out, _ = await cli(*([command] if command else []), flag)
            assert "usage: pywrkr" in out and "--help" in out
    async with targets() as target:
        for check in (
            check_http,
            check_modes,
            check_gates,
            check_exports,
            check_websocket,
            check_distributed,
        ):
            print(check.__name__, flush=True)
            await check(cli, target)
        target.requests.clear()
        print("check_subcommands", flush=True)
        await check_subcommands(cli, target.http, target.https)
        auth = [
            req.headers.get("Authorization")
            for req, _ in target.requests
            if req.path == "/openapi.json"
        ]
        assert auth == [None, "Basic ZGVtbzpsb2NhbC1vbmx5"], auth
    cli.check_coverage()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        Path("server.pem").write_bytes(sys.stdin.buffer.read())
        asyncio.run(main())
