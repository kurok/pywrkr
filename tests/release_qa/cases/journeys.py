"""Run documented workflows against HTTP fixtures using the packaged CLI."""

import asyncio
import json
import shlex
import time
from collections import Counter
from pathlib import Path

from aiohttp import web
from core_verification import compare_csv, compare_html
from fixture_helpers import (
    batch_example,
    check_image,
    read_json,
    run_command,
    serve_http,
    wiki_snippets,
    write_json,
)

seen = Counter()
unique = set()
records = []
base = "http://localhost:8080"


async def handler(r: web.Request) -> web.Response:
    seen[r.method + " " + r.path] += 1
    await asyncio.sleep(0.038)
    if r.path == "/login":
        response = web.json_response({"ok": True})
        response.set_cookie("session", "abc123", path="/")
        return response
    if r.path == "/check":
        if r.cookies.get("session") != "abc123":
            return web.Response(status=403)
    if r.path == "/api/data":
        if r.content_type != "application/json" or await r.json() != {"name": "test"}:
            return web.Response(status=400)
    if r.path == "/headers":
        if (
            r.headers.get("X-Request-Source") != "load-test"
            or r.cookies.get("lang") != "en"
            or r.cookies.get("session") != "abc123"
        ):
            return web.Response(status=400)
    if r.path == "/cache":
        unique.add(r.query.get("_cb"))
    if r.path == "/auth/login":
        obj = await r.json()
        if obj not in [{"user": "alice", "pass": "s3cret-a"}, {"user": "bob", "pass": "s3cret-b"}]:
            return web.Response(status=403)
        seen[obj["user"]] += 1
    if r.path == "/api/orders":
        return web.Response(status=201 if r.method == "POST" else 405)
    return web.json_response({"id": 42, "email": "test@example.invalid"})


async def case(name: str, cmd: str, expected: int = 0) -> dict:
    seen.clear()
    t = time.monotonic()
    cmd += " --json " + name + ".json"
    result = await run_command(shlex.split(cmd), timeout=150, log=Path(name + ".log"))
    payload = Path(name + ".json")
    j = read_json(payload) if payload.exists() else {}
    rec = dict(
        name=name,
        cmd=cmd,
        seconds=round(time.monotonic() - t, 2),
        expected=expected,
        actual=result.returncode,
        seen=dict(seen),
        errors=j.get("total_errors"),
        rps=j.get("rps_per_second"),
    )
    records.append(rec)
    write_json("checks.json", records)
    print(rec, flush=True)
    assert result.returncode == expected and "Traceback" not in result.output, result.output[-500:]
    if expected == 0:
        assert (
            j["total_errors"] == 0
            and j["total_requests"] == sum(v for k, v in seen.items() if " " in k) > 0
        )
    else:
        assert not seen
    return j


async def main() -> None:
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    async with serve_http(app):
        Path("body.json").write_text('{"name":"test"}')
        await case(
            "post-file",
            f'pywrkr {base}/api/data -m POST -p body.json -H "Content-Type: application/json"'
            " -c 2 -n 12",
        )
        await case(
            "headers",
            f'pywrkr {base}/headers -H "X-Request-Source: load-test"'
            ' -C "session=abc123" -C "lang=en" -n 10 -c 1',
        )
        await case("cache", f"pywrkr {base}/cache -R -n 20 -c 2")
        assert len(unique) == 20 and None not in unique
        await case("invalid-timing", f"pywrkr {base}/ -n 10 -d 5", 64)
        await case(
            "profile-conflict",
            f"pywrkr {base}/ --rate 10 --rate-ramp 20 --traffic-profile sine -d 3",
            64,
        )
        Path("cookies.json").write_text(
            json.dumps(
                {
                    "steps": [
                        {"name": "login", "path": "/login"},
                        {
                            "name": "account",
                            "path": "/check",
                            "assert_status": 200,
                            "assert_json": {"$.id": 42, "$.email": "*"},
                        },
                    ]
                }
            )
        )
        await case(
            "cookies", f"pywrkr {base} --scenario cookies.json -c 3 -u 3 --think-time 0 -d 3"
        )
        assert seen["GET /check"] > 3
        page = "Scenarios-and-Test-Data"
        Path("users.csv").write_text(wiki_snippets(page, "text")[1])
        Path("login.yaml").write_text(wiki_snippets(page, "yaml")[2])
        await case("loop", f"pywrkr {base} --scenario login.yaml -c 1 -u 1 -d 2 --think-time 0")
        assert seen["alice"] >= 2 and abs(seen["alice"] - seen["bob"]) <= 1
        Path("traffic.csv").write_text("time_sec,rate\n0,10\n2,50\n4,10\n")
        for name, opts in [
            ("curve", "--traffic-profile csv:traffic.csv"),
            ("ramp", "--rate-ramp 90"),
            ("sine", "--traffic-profile sine:cycles=1,min=0.3"),
        ]:
            j = await case(
                name, f"pywrkr {base}/ --rate {10 if name == 'ramp' else 50} -c 10 -d 4 " + opts
            )
            r = j["rps_per_second"]
            if name == "curve":
                assert min(r[1:3]) > max(r[0], r[3]) + 10
            if name == "ramp":
                assert r[3] > r[0] + 40
            if name == "sine":
                assert max(r) - min(r) > 10
        urls, cmd = batch_example()
        Path("urls.txt").write_text(urls)
        j = await case("wiki-batch", cmd + " --html-report prolonged.html -e prolonged.csv")
        assert list(seen) == ["GET /", "GET /api/users", "POST /api/orders"]
        assert records[-1]["seconds"] >= 89 and len(j["endpoints"]) == 3
        for i, (endpoint, requests) in enumerate(
            zip(j["endpoints"], seen.values(), strict=True), 1
        ):
            assert endpoint["total_requests"] == requests > 1000, endpoint
            assert endpoint["total_errors"] == 0, endpoint
            compare_html(Path(f"prolonged-{i}.html"), endpoint)
            compare_csv(Path(f"prolonged-{i}.csv"), endpoint)
    print("PASS", len(records))


if __name__ == "__main__":
    check_image()
    asyncio.run(main())
