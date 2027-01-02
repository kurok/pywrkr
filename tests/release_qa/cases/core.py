"""Black-box checks for pywrkr, executed inside the release image with --network none."""

import asyncio
import gzip
import json
import os
import platform
import shlex
import signal
import sys
from collections import Counter
from contextlib import AsyncExitStack
from importlib.metadata import version
from pathlib import Path

from aiohttp import web
from core_verification import verify
from fixture_helpers import (
    BASE,
    batch_example,
    capture,
    check_image,
    child_process,
    serve_http,
    wiki_snippets,
    write_json,
)

cases = []
seen = Counter()
slow = False


async def serve(r: web.Request) -> web.StreamResponse:
    key = r.method + " " + r.path
    seen[key] += 1
    if r.path == "/ws":
        ws = web.WebSocketResponse()
        await ws.prepare(r)
        async for m in ws:
            seen["echo"] += 1
            await ws.send_str(m.data)
        return ws
    body = await r.read()
    await asyncio.sleep(0.12 if r.path == "/slow" or (slow and r.path == "/api/users") else 0.008)
    if r.path == "/auth/login":
        data = json.loads(body)
        if data not in [
            dict(user=x, **{"pass": y})
            for x, y in [("demo", "demo"), ("alice", "s3cret-a"), ("bob", "s3cret-b")]
        ]:
            return web.Response(status=400)
        seen["login " + data["user"]] += 1
        return web.json_response({"access_token": "session-" + data["user"]})
    if r.path == "/me" and r.headers.get("Authorization") != "Bearer session-demo":
        return web.Response(status=401)
    if r.path == "/api/orders":
        return web.Response(status=201 if r.method == "POST" else 405)
    if r.path == "/api/data" and (
        r.method != "POST"
        or r.content_type != "application/json"
        or json.loads(body) != {"name": "test"}
    ):
        return web.Response(status=400)
    if r.path == "/bad" or (r.path == "/flaky" and seen[key] % 4 == 0):
        return web.Response(status=503)
    if r.path == "/gzip":
        return web.Response(body=gzip.compress(b"abc" * 1024), headers={"Content-Encoding": "gzip"})
    if r.path.startswith("/metrics/"):
        Path("push.txt").write_bytes(body)
    return web.json_response({"id": 42, "email": "demo@example.invalid", "ok": True})


async def run(
    name: str,
    command: str | list[str],
    expected: int = 0,
    *,
    workers: bool = False,
    interrupt: bool = False,
) -> None:
    seen.clear()
    args = shlex.split(command) if isinstance(command, str) else command
    if args[0] == "python":
        args = [sys.executable, *args[1:]]
    else:
        args = ["pywrkr", *args]
    async with AsyncExitStack() as processes:
        master = await processes.enter_async_context(child_process(args))
        peers = []
        if workers:
            await asyncio.sleep(1)
            for _ in range(2):
                peers.append(
                    await processes.enter_async_context(
                        child_process(["pywrkr", "--worker", "127.0.0.1:9220"])
                    )
                )
        if interrupt:
            for _ in range(80):
                if sum(seen.values()) >= 20:
                    break
                await asyncio.sleep(0.05)
            if master.returncode is None:
                master.send_signal(signal.SIGINT)
        result = await capture(master, timeout=30)
        peer_results = await asyncio.gather(*(capture(peer, timeout=6) for peer in peers))
    output = result.output + "".join("\nWORKER\n" + peer.output for peer in peer_results)
    Path(f"{name}.log").write_text(output, encoding="utf-8")
    record = dict(
        case=name,
        command=shlex.join(args),
        expected=expected,
        actual=result.returncode,
        server=dict(seen),
        workers=[peer.returncode for peer in peer_results],
    )
    cases.append(record)
    write_json("cases.json", cases)
    print(record, flush=True)
    if result.returncode != expected or any(record["workers"]):
        print(output[-500:], flush=True)


async def main() -> None:
    global slow
    print(platform.platform(), platform.python_version(), version("pywrkr"), os.getuid())
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", serve)
    async with serve_http(app):
        urls, _ = batch_example()
        Path("urls.txt").write_text(urls.replace("http://localhost:8080", BASE))
        Path("bad-urls.txt").write_text(BASE + "/\n" + BASE + "/bad\n" + BASE + "/api/users\n")
        Path("invalid.txt").write_text(BASE + "/\n" + BASE + "/bad # comment\n")
        page = "Scenarios-and-Test-Data"
        Path("flow.yaml").write_text(wiki_snippets(page, "yaml")[0])
        Path("data.yaml").write_text(
            wiki_snippets(page, "yaml")[2].replace("strategy: loop", "strategy: sequential")
        )
        Path("users.csv").write_text(wiki_snippets(page, "text")[1])
        Path("typo.yaml").write_text(
            Path("flow.yaml").read_text().replace("assert_status", "assert_staus")
        )
        await run("help", "--help")
        batch = "--url-file urls.txt -c 3 -n 36"
        await run(
            "batch",
            batch + " --json batch.json --html-report endpoint.html -e endpoint.csv"
            ' --save-baseline before.json --th "error_rate == 0%"',
        )
        slow = True
        await run(
            "regression",
            batch + ' --baseline before.json --fail-on "p95 > +50ms" --json after.json',
            3,
        )
        await run(
            "threshold",
            batch + ' --th "p95 < 80ms" --json threshold.json --html-report slo.html'
            " --save-baseline threshold-base.json",
            2,
        )
        slow = False
        await run(
            "mixed",
            "--url-file bad-urls.txt -c 2 -n 12 --json mixed.json --html-report mixed.html"
            " --save-baseline reject.json",
            1,
        )
        await run("bad-line", "--url-file invalid.txt -c 1 -n 2", 64)
        await run("collision", batch + " --html-report clash.html --json clash-2.html", 64)
        await run("missing-dir", batch + " --json absent/report.json", 64)
        await run(
            "write-error",
            batch
            + " --json /qa/cannot.json --html-report retained.html --save-baseline unwritten.json",
            1,
        )
        await run("first", BASE + "/")
        await run("exact", BASE + "/ -n 1000 -c 50 --json exact.json")
        await run(
            "post",
            [
                BASE + "/api/data",
                "-m",
                "POST",
                "-b",
                '{"name": "test"}',
                "-H",
                "Content-Type: application/json",
                "-n",
                "12",
                "-c",
                "2",
            ],
        )
        await run(
            "formats",
            BASE + "/gzip?token=QA_SENTINEL -c 4 -d 5 --rate 60 --fail-on-rate 95"
            " --latency-breakdown -w --html-report formats.html --json formats.json -e formats.csv"
            ' --th "error_rate < 1%"',
        )
        await run(
            "partial",
            BASE + '/flaky -c 3 -n 80 --rate 25 --th "error_rate < 1%"'
            " --json partial.json --html-report partial.html",
            2,
        )
        await run(
            "refused",
            "http://127.0.0.1:18089/ -n 10 -c 2 --json refused.json --html-report refused.html",
            1,
        )
        await run(
            "interrupt",
            BASE + "/ -c 2 -d 15 --html-report interrupted.html --json interrupted.json",
            130,
            interrupt=True,
        )
        await run(
            "scenario",
            BASE + ' --scenario flow.yaml -u 3 -c 3 -d 4 --threshold "step:get-profile p95 < 200ms"'
            " --html-report flow.html --json flow.json",
        )
        await run(
            "data", BASE + " --scenario data.yaml -u 1 -c 1 -d 4 --think-time 0 --json data.json"
        )
        await run("typo", BASE + " --scenario typo.yaml -u 1 -d 1", 64)
        await run("users", BASE + "/ -u 5 -c 5 --ramp-up 1 --think-time 0.1 -d 3 --json users.json")
        await run(
            "rate-miss", BASE + "/slow -c 1 --rate 100 -d 2 --fail-on-rate 95 --json slow.json", 1
        )
        await run(
            "profile",
            BASE + "/ -c 4 --rate 60 -d 3 --traffic-profile step:levels=10,30,60"
            " --json profile.json --html-report profile.html",
        )
        await run(
            "ws",
            "ws://127.0.0.1:8080/ws -c 5 -d 3 --ws-message ping --ws-message-interval 0.5"
            " --ws-expect-reply --json ws.json --html-report ws.html",
        )
        await run(
            "distributed",
            BASE + "/ --master --expect-workers 2 --bind 127.0.0.1 -c 10 -n 1000"
            " --json distributed.json --html-report distributed.html",
            workers=True,
        )
        await run(
            "search",
            BASE
            + "/ --autofind --start-users 1 --max-users 2 --step-duration 2 --json capacity.json",
        )
        await run("push", BASE + "/ -c 2 -n 12 --prom-remote-write " + BASE)
        await run(
            "export-error",
            BASE
            + "/ -c 2 -n 12 --prom-remote-write http://127.0.0.1:18089 --html-report export.html",
            4,
        )
        await run(
            "python",
            [
                "python",
                "-c",
                "import pywrkr\n"
                f'result = pywrkr.run("{BASE}/health", connections=2, '
                'num_requests=24, thresholds=["p95 < 300ms"])\n'
                "print(result.requests_per_sec, result.percentiles.p95, "
                "result.error_rate, result.exit_code)\n"
                "assert result.error_rate == result.exit_code == 0",
            ],
        )
        write_json(
            "openapi.json",
            {
                "openapi": "3.0.3",
                "info": {"title": "Shop", "version": "1"},
                "paths": {
                    p: {m: {"operationId": n, "responses": {"200": {"description": "ok"}}}}
                    for p, m, n in [
                        ("/api/users", "get", "users"),
                        ("/api/orders", "post", "orders"),
                    ]
                },
            },
        )
        await run("openapi", "openapi-import openapi.json -o api-flow.json")
        await run("api-run", BASE + " --scenario api-flow.json --think-time 0 -u 1 -c 1 -d 1")
        write_json(
            "recording.har",
            {
                "log": {
                    "version": "1.2",
                    "entries": [
                        {
                            "startedDateTime": f"2026-12-01T00:00:0{i}.000Z",
                            "time": 20,
                            "request": {"method": "GET", "url": BASE + path, "headers": []},
                            "response": {
                                "status": 200,
                                "content": {"mimeType": "application/json"},
                            },
                        }
                        for i, path in enumerate(["/", "/api/users"])
                    ],
                }
            },
        )
        await run("har", "har-import recording.har -o recorded.json")
        await run("har-run", "--scenario recorded.json -u 1 -c 1 -d 3")
        await run("har-list", "har-import recording.har --format url-file -o from-har.txt")
        await run("replay", "--url-file from-har.txt -c 2 -n 10 --json replay.json")
        await run("control", BASE + "/api/users -n 30 -c 2 --json control.json")
        slow = True
        await run("candidate", BASE + "/api/users -n 30 -c 2 --json candidate.json")
        await run("compare", 'compare control.json candidate.json --fail-on "p95 > +10%"', 3)
    verify(Path.cwd())


if __name__ == "__main__":
    check_image()
    asyncio.run(main())
