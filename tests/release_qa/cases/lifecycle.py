"""Exercise persisted baselines across endpoint changes, failures, and interrupts."""

import asyncio
import hashlib
import json
import shlex
import signal
from collections import Counter
from pathlib import Path

from aiohttp import web
from fixture_helpers import (
    BASE,
    capture,
    check_image,
    child_process,
    read_json,
    serve_http,
    write_json,
)

seen = Counter()
records = []


async def serve(r: web.Request) -> web.StreamResponse:
    seen[r.path] += 1
    await asyncio.sleep(0.02)
    return web.Response(status=503 if r.path == "/offline" else 200)


async def check(
    name: str, paths: list[str], opts: str, expected: int = 0, interrupt: bool = False
) -> dict:
    seen.clear()
    Path(name + ".txt").write_text("".join(BASE + "/" + p + "\n" for p in paths))
    args = [
        "pywrkr",
        "--url-file",
        name + ".txt",
        "-n",
        "24",
        "-c",
        "2",
        "--json",
        name + ".json",
    ] + shlex.split(opts)
    async with child_process(args) as process:
        if interrupt:
            for _ in range(500):
                if seen["/b"] >= 6:
                    break
                await asyncio.sleep(0.01)
            assert seen["/b"] >= 6, (
                "The second endpoint did not receive its expected warmup requests"
            )
            process.send_signal(signal.SIGINT)
        result = await capture(process, timeout=15, log=Path(name + ".log"))
    payload = Path(name + ".json")
    j = read_json(payload) if payload.exists() else {}
    record = dict(
        case=name,
        cmd=shlex.join(args),
        expected=expected,
        actual=result.returncode,
        seen=dict(seen),
    )
    records.append(record)
    print(record, flush=True)
    write_json("checks.json", records)
    assert not any(
        x in result.output + json.dumps(j) for x in ["Traceback", "qaROTATED", "qaORIGINAL"]
    ), result.output[-400:]
    assert result.returncode == expected, result.output[-450:]
    if expected == 64:
        assert not seen
    return j


async def main() -> None:
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", serve)
    async with serve_http(app):
        orig = ["a?key=qaORIGINAL", "b", "c"]
        save = "--save-baseline preserved.json"
        opts = '--baseline preserved.json --fail-on "p95 > +500%"'
        await check("original", orig, save)
        saved = Path("preserved.json").read_bytes()
        assert b"qaORIGINAL" not in saved
        assert read_json("original.json") == read_json("preserved.json")
        rev = ["c", "b", "a?key=qaROTATED"]
        await check("reordered", rev, opts)
        assert list(seen) == ["/c", "/b", "/a"]
        await check("duplicate", ["a?key=qaORIGINAL", "a?key=qaROTATED"], opts, 64)
        await check("changed", ["b", "d"], opts)
        await check("strict", ["b", "d"], opts + " --strict-config", 1)
        await check("no-match", ["d"], opts, 3)
        await check("offline", ["a", "offline", "c"], save, 1)
        assert Path("preserved.json").read_bytes() == saved and seen["/c"] == 24
        await check("interrupted", orig, save, 130, True)
        assert Path("preserved.json").read_bytes() == saved and "/c" not in seen
        j = await check("not-run", orig, opts, 130, True)
        assert (
            j["interrupted"]
            and j["endpoint_count"] == 2
            and "/c" not in seen
            and "NOT RUN" in Path("not-run.log").read_text()
        )
        await check("compare-json", orig, opts + " --compare-format json", 130, True)
        log = Path("compare-json.log").read_text()
        comp, unused = json.JSONDecoder().raw_decode(log[log.index("{") :])
        assert (
            comp["not_run_endpoints"]
            and "/c" in str(comp["not_run_endpoints"])
            and "/c" not in seen
        )
    print("PASS", len(records), "retained baseline SHA256", hashlib.sha256(saved).hexdigest())


if __name__ == "__main__":
    check_image()
    asyncio.run(main())
